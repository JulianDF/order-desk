"""What the API returns. Every value the front end shows is computed here, with the rules, so
the front end never evaluates a rule itself. Money is text with fixed decimals."""

from collections import defaultdict
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from order_desk import rules
from order_desk.domain import Line
from order_desk.service import messaging
from order_desk.service.actions import link_refusal
from order_desk.service.context import (
    LOCKED_STATUSES,
    Ctx,
    can_approve_reason,
    checks,
    get_row,
    issues,
    load,
    order_skus,
    unit_prices,
)
from order_desk.service.deps import Blocked, Deps
from order_desk.service.handoff import total_differs
from order_desk.store import repo
from order_desk.store.mapping import to_order
from order_desk.store.tables import (
    ConnectionRow,
    EventRow,
    MessageRow,
    PriceRow,
    ProductRow,
    RequestRow,
)

ACTIVITY_LIMIT = 200
CATALOG_LIMIT = 200


def money(value: Decimal | None) -> str | None:
    return None if value is None else str(rules.round_half_up(Decimal(value), Decimal("0.01")))


def unit_price(value: Decimal | None) -> str | None:
    """At least 3 decimals, more when the ERP gives more."""
    if value is None:
        return None
    value = Decimal(value)
    exponent = value.as_tuple().exponent
    places = max(3, -exponent if isinstance(exponent, int) else 3)
    return f"{value:.{places}f}"


def iso(value) -> str | None:
    return None if value is None else value.isoformat()


def initials(name: str) -> str:
    return "".join(w[0] for w in name.split()[:2]).upper()


def badge(row: RequestRow, check_list: list[str], draft_name: str) -> dict[str, str]:
    """The status pill of a request, plus a pending draft."""
    if row.reconcile:
        return {"text": "Check ERP order", "tone": "red"}
    if row.status == "submitted":
        return {"text": row.erp_order_number or "Submitted", "tone": "green"}
    fixed = {
        "linked": ("Linked duplicate", "neutral"),
        "waiting": ("Awaiting reply", "amber"),
        "held": ("On hold", "neutral"),
        "error": ("Handoff interrupted", "red"),
    }
    if row.status in fixed:
        text, tone = fixed[row.status]
        return {"text": text, "tone": tone}
    if row.drafting == "pending" and not row.lines:
        return {"text": f"{draft_name} pending", "tone": "neutral"}
    if check_list:
        if row.duplicate_of and not row.duplicate_resolved:
            return {"text": "Possible duplicate", "tone": "amber"}
        n = len(check_list)
        return {"text": f"{n} {'check' if n == 1 else 'checks'}", "tone": "amber"}
    return {"text": "Ready to review", "tone": "green"}


def _customer(ctx: Ctx) -> dict[str, str] | None:
    c = ctx.customer
    if c is None:
        return None
    return {
        "id": c.id,
        "name": c.name,
        "contact": c.contact,
        "initials": initials(c.contact or c.name),
        "delivery": c.delivery,
    }


def _line(ctx: Ctx, deps: Deps, line: Line, position: int, snap: dict | None) -> dict[str, Any]:
    locked = ctx.order.status in LOCKED_STATUSES
    product = ctx.catalog.get(line.sku or "")
    prices = unit_prices(ctx)
    found = rules.line_issues(ctx.order, line, ctx.catalog, max_qty=deps.max_qty)
    base = rules.base_units(product, line)
    demand = rules.demand_for_sku(ctx.order, product) if product else 0
    short = bool(product and demand > product.stock)
    if snap is not None:
        price, amount = Decimal(snap["unit_price"]), Decimal(snap["amount"])
    else:
        price = prices.get(line.sku or "") if product else None
        amount = rules.line_amount(product, line, prices) if price is not None else None
    subs = []
    if short and not locked:
        for sub in rules.offered_substitutes(product, line, ctx.catalog, ctx.order):
            sub_price = prices.get(sub.sku)
            subs.append(
                {
                    "sku": sub.sku,
                    "name": sub.name,
                    "stock": sub.stock,
                    "units": dict(sub.units),
                    "unit_price": unit_price(sub_price),
                    "amount": money(rules.line_amount(sub, line, prices))
                    if sub_price is not None
                    else None,
                }
            )
    actions: list[str] = []
    if not locked:
        actions += ["pick_product", "set_quantity", "set_unit", "remove"]
        if not line.unit_confirmed:
            actions.append("confirm_unit")
        if not line.qty_confirmed:
            actions.append("confirm_quantity")
        if not found and not line.reviewed:
            actions.append("review")
        if subs:
            actions.append("substitute")
        if line.for_line:
            actions.append("unlink")
    candidates = [
        {"sku": s, "name": ctx.catalog[s].name, "units": dict(ctx.catalog[s].units)}
        for s in line.candidates
        if s in ctx.catalog
    ]
    return {
        "id": line.id,
        "position": position,
        "sku": line.sku,
        "product": None
        if product is None
        else {"sku": product.sku, "name": product.name, "category": product.category},
        "qty": line.qty,
        "unit": line.unit,
        "units": [
            {"name": k, "base_units": v} for k, v in (product.units if product else {}).items()
        ],
        "sku_confirmed": line.sku_confirmed,
        "unit_confirmed": line.unit_confirmed,
        "qty_confirmed": line.qty_confirmed,
        "reviewed": line.reviewed,
        "source": line.source,
        "reason": line.reason,
        # The reason is written by the AI draft (with the order desk's own checks added):
        # show it as such, never as an instruction.
        "reason_is_ai": bool(line.reason),
        # "Review all" leaves this line for the clerk to review on its own.
        "individual_review": rules.needs_individual_review(line),
        "candidates": candidates,
        "for_line": line.for_line,
        "substituted_from": line.substituted_from,
        "base_qty": base,
        "unit_price": unit_price(price),
        "amount": money(amount),
        "stock": product.stock if product else None,
        "short": short,
        "issues": found,
        "substitutes": subs,
        "actions": actions,
    }


def _messages(session: Session, deps: Deps, request_id: str) -> list[dict[str, Any]]:
    rows = session.scalars(
        select(MessageRow)
        .where(MessageRow.request_id == request_id)
        .order_by(MessageRow.at, MessageRow.pk)
    )
    return [
        {
            "id": m.pk,
            "channel": m.channel,
            "channel_label": deps.channel_labels.get(m.channel, m.channel),
            "direction": m.direction,
            "kind": m.kind,
            "status": m.status,
            "error": m.error,
            "address": m.address,
            "subject": m.subject,
            "text": m.text,
            "at": iso(m.at),
            "source_request_id": m.source_request_id,
        }
        for m in rows
    ]


def _first_text(session: Session, request_id: str) -> str:
    return (
        session.scalars(
            select(MessageRow.text)
            .where(MessageRow.request_id == request_id, MessageRow.direction == "in")
            .order_by(MessageRow.at, MessageRow.pk)
        ).first()
        or ""
    )


def _duplicate_side(session: Session, row: RequestRow) -> dict[str, Any]:
    """One side of the duplicate panel: who wrote it and which account it belongs to."""
    customer = repo.customer(session, row.customer_id)
    return {
        "id": row.id,
        "channel": row.channel,
        "text": _first_text(session, row.id),
        "sender": row.sender,
        "sender_name": row.sender_name,
        "customer": {"id": customer.id, "name": customer.name} if customer else None,
    }


def _duplicate(session: Session, deps: Deps, row: RequestRow) -> dict[str, Any] | None:
    if not row.duplicate_of:
        return None
    original = repo.get_request(session, row.duplicate_of)
    if original is None:
        refusal: str | None = f"{row.duplicate_of} no longer exists. Keep this request separate."
    else:
        refusal = link_refusal(row, original)
    return {
        "of": row.duplicate_of,
        "resolved": row.duplicate_resolved,
        "this": _duplicate_side(session, row),
        "original": None if original is None else _duplicate_side(session, original),
        "same_sender": original is not None and original.sender_key == row.sender_key,
        "same_customer": bool(
            original is not None and row.customer_id and row.customer_id == original.customer_id
        ),
        "can_link": refusal is None and not row.duplicate_resolved,
        "link_blocked": None if row.duplicate_resolved else refusal,
    }


def _actions(
    session: Session,
    deps: Deps,
    ctx: Ctx,
    check_list,
    issue_list,
    duplicate: dict[str, Any] | None = None,
) -> list[str]:
    row, order = ctx.row, ctx.order
    if row.reconcile:
        # The ERP may hold an order that is not exactly the one approved, or several: only
        # the clerk's answer after checking the ERP moves the request on.
        return ["resolve_reconciliation"]
    if order.status in LOCKED_STATUSES:
        found = ["export"] if order.status == "submitted" else []
        if row.erp_order_number and row.confirmation != "sent":
            found.append("retry_confirmation")
        return found
    if row.create_unanswered_at is not None:
        # The last create call went unanswered and the ERP may hold the order. The request
        # is read-only; a retry looks the order up first and is allowed even when the
        # approval was withdrawn since (handoff._claim skips the gates in this case).
        return ["handoff"]
    found = ["pick_customer", "add_line", "redraft", "assign_owner", "edit_notes", "refresh_stock"]
    found.append("reopen" if order.status == "held" else "hold")
    if messaging.can_reply(session, deps, row):
        found.append("send_reply")
        if row.suggested_clarification and order.status != "waiting":
            found.append("send_clarification")
    if order.awaiting_reply or order.status == "waiting":
        found.append("mark_answered")
    if order.duplicate_of and not order.duplicate_resolved:
        if duplicate is not None and duplicate["can_link"]:
            found.append("link_duplicate")
        found.append("keep_separate")
    bulk = [x for x in order.lines if not x.reviewed and not rules.needs_individual_review(x)]
    if not check_list and bulk:
        found.append("review_all")
    if order.approved:
        found.append("unapprove")
    elif can_approve_reason(ctx, deps) is None:
        found.append("approve")
    if order.approved and not issue_list and order.status != "held":
        found.append("handoff")
    return found


def _suggested_customer(session: Session, row: RequestRow) -> dict[str, str] | None:
    """The account the website form's details match, offered for the clerk to confirm."""
    if row.customer_id or not row.suggested_customer_id:
        return None
    c = repo.customer(session, row.suggested_customer_id)
    if c is None:
        return None
    return {
        "id": c.id,
        "name": c.name,
        "contact": c.contact,
        "initials": initials(c.contact or c.name),
        "delivery": c.delivery,
    }


def request_detail(deps: Deps, request_id: str) -> dict[str, Any]:
    detail = _request_detail(deps, request_id)
    # Asked after the session is closed: the demo opens a session of its own.
    if deps.extra_actions and detail["status"] not in LOCKED_STATUSES:
        detail["actions"] += deps.extra_actions(request_id)
    return detail


def _erp_total_differs(row) -> bool:
    return row.submitted_total is not None and total_differs(row.submitted_total, row.erp_total)


def _request_detail(deps: Deps, request_id: str) -> dict[str, Any]:
    with deps.read_session() as session:
        row = get_row(session, request_id)
        ctx = load(session, deps, row)
        issue_list = issues(ctx, deps)
        check_list = checks(ctx, deps)
        snaps = {s["line_id"]: s for s in row.snapshot or []} if row.status == "submitted" else {}
        lines = [
            _line(ctx, deps, line, i, snaps.get(line.id) if snaps else None)
            for i, line in enumerate(ctx.order.lines, start=1)
        ]
        if row.status == "submitted":
            total = row.submitted_total
        else:
            total = rules.order_total(ctx.order, ctx.catalog, unit_prices(ctx))
        events = session.scalars(
            select(EventRow).where(EventRow.request_id == row.id).order_by(EventRow.at, EventRow.pk)
        )
        duplicate = _duplicate(session, deps, row)
        return {
            "id": row.id,
            "version": row.version,
            "channel": row.channel,
            "channel_label": deps.channel_labels.get(row.channel, row.channel),
            "sender": row.sender,
            "sender_name": row.sender_name,
            "subject": row.subject,
            "preview": row.preview,
            "received_at": iso(row.received_at),
            "status": row.status,
            "badge": badge(row, check_list, deps.draft_name),
            "customer": _customer(ctx),
            "suggested_customer": _suggested_customer(session, row),
            "owner": row.owner,
            "notes": row.notes,
            "drafting": row.drafting,
            "suggested_clarification": row.suggested_clarification,
            "clarification_is_ai": bool(row.suggested_clarification),
            "awaiting_reply": row.awaiting_reply,
            "approved": row.approved,
            "duplicate": duplicate,
            "stock_checked_at": iso(row.stock_checked_at),
            "stock_stale": rules.is_stock_stale(ctx.order, ctx.now, deps.stock_max_age),
            "prices_basis": "customer" if ctx.customer else "list",
            "reference": row.reference,
            "erp_order_number": row.erp_order_number,
            "submitted_at": iso(row.submitted_at),
            "submitted_total": money(row.submitted_total),
            "erp_total": money(row.erp_total),
            "erp_total_differs": _erp_total_differs(row),
            "confirmation": row.confirmation,
            "confirmation_uncertain": bool(row.erp_order_number)
            and row.confirmation != "sent"
            and messaging.confirmation_outcome_unknown(session, row),
            "reconcile": row.reconcile or None,
            "create_unresolved": row.create_unanswered_at is not None,
            "messages": _messages(session, deps, row.id),
            "lines": lines,
            "total": money(total),
            "issues": issue_list,
            "checks": check_list,
            "events": [{"at": iso(e.at), "label": e.label, "actor": e.actor} for e in events],
            "actions": _actions(session, deps, ctx, check_list, issue_list, duplicate),
            "handoff_label": "Retry handoff"
            if row.status == "error" or row.create_unanswered_at is not None
            else "Create ERP order",
        }


QUEUE_FILTERS = ("open", "checks", "waiting", "held", "submitted", "linked", "all")


def _first_texts(session: Session) -> dict[str, str]:
    """The first inbound message of every request, in one query."""
    ranked = (
        select(
            MessageRow.request_id,
            MessageRow.text,
            func.row_number()
            .over(partition_by=MessageRow.request_id, order_by=(MessageRow.at, MessageRow.pk))
            .label("n"),
        )
        .where(MessageRow.direction == "in")
        .subquery()
    )
    rows = session.execute(select(ranked.c.request_id, ranked.c.text).where(ranked.c.n == 1))
    return {request_id: text for request_id, text in rows}


def _queue_contexts(session: Session, deps: Deps, rows: list[RequestRow]) -> list[Ctx]:
    """What `load` gives for each request, read with one query per kind of data instead of
    several per request. Every request shares one catalog mapping, which holds at least the
    products `load` would read for it, so the rules give the same answers."""
    orders = [to_order(r) for r in rows]
    skus: set[str] = set()
    for order in orders:
        skus |= order_skus(order)
    catalog = repo.catalog_with_links(session, skus)
    customers = {c.id: c for c in repo.all_customers(session)}
    known = {o.customer_id for o in orders if o.customer_id in customers}
    prices: dict[str, dict[str, Decimal]] = defaultdict(dict)
    if known and catalog:
        for p in session.scalars(
            select(PriceRow).where(PriceRow.customer_id.in_(known), PriceRow.sku.in_(set(catalog)))
        ):
            prices[p.customer_id][p.sku] = p.unit_price
    now = deps.clock()
    out = []
    for row, order in zip(rows, orders, strict=True):
        customer = customers.get(order.customer_id or "")
        found = dict(prices.get(customer.id, {})) if customer else {}
        out.append(Ctx(row, order, catalog, customer, found, now))
    return out


def queue(deps: Deps, channel: str = "all", status: str = "open", q: str = "") -> dict[str, Any]:
    """Queue rows (newest first) and the overview counts, which ignore the filters."""
    term = q.strip().lower()
    items, counts = [], {"open": 0, "clear_for_review": 0, "awaiting_reply": 0, "submitted": 0}
    with deps.read_session() as session:
        rows = list(session.scalars(select(RequestRow).order_by(RequestRow.received_at.desc())))
        first_texts = _first_texts(session)
        for ctx in _queue_contexts(session, deps, rows):
            row = ctx.row
            is_open = row.status not in LOCKED_STATUSES
            check_list = checks(ctx, deps)
            counts["open"] += is_open
            counts["clear_for_review"] += is_open and not check_list
            counts["awaiting_reply"] += row.status == "waiting"
            counts["submitted"] += row.status == "submitted"
            if channel != "all" and row.channel != channel:
                continue
            if status == "open" and not is_open:
                continue
            if status == "checks" and not (is_open and check_list):
                continue
            if status in ("waiting", "held", "submitted", "linked") and row.status != status:
                continue
            first = first_texts.get(row.id, "")
            name = ctx.customer.name if ctx.customer else ""
            haystack = " ".join([row.id, row.subject, row.preview, first, name]).lower()
            if term and term not in haystack:
                continue
            items.append(
                {
                    "id": row.id,
                    "version": row.version,
                    "channel": row.channel,
                    "channel_label": deps.channel_labels.get(row.channel, row.channel),
                    "customer": {"id": ctx.customer.id, "name": name} if ctx.customer else None,
                    "sender": row.sender,
                    "sender_name": row.sender_name,
                    "subject": row.subject,
                    "preview": first or row.preview,
                    "received_at": iso(row.received_at),
                    "status": row.status,
                    "badge": badge(row, check_list, deps.draft_name),
                    "checks_count": len(check_list),
                    "erp_order_number": row.erp_order_number,
                    "submitted_total": money(row.submitted_total),
                    "owner": row.owner,
                    "drafting": row.drafting,
                }
            )
        paused = any(c["paused"] or c["problem"] for c in _connections(session, deps))
    return {"items": items, "counts": {**counts, "connections_ok": not paused}}


def _connections(session: Session, deps: Deps) -> list[dict[str, Any]]:
    out = []
    labels = {**deps.channel_labels, "erp": "ERP"}
    for name in repo.CONNECTION_NAMES:
        configured = name == "erp" or name in deps.channels
        state = session.get(ConnectionRow, name)
        out.append(
            {
                "name": name,
                "label": labels[name],
                "kind": "erp" if name == "erp" else "channel",
                "provider": deps.erp_name
                if name == "erp"
                else ("simulated" if deps.demo_mode else name),
                "configured": configured,
                "paused": bool(state and state.paused),
                "problem": state.last_error if state else "",
                "problem_at": iso(state.last_error_at) if state else None,
                "available": configured and not (state and state.paused),
            }
        )
    return out


def connections(deps: Deps) -> list[dict[str, Any]]:
    with deps.read_session() as session:
        return _connections(session, deps)


def catalog(deps: Deps, q: str = "", category: str = "", limit: int = CATALOG_LIMIT) -> dict:
    term = q.strip().lower()
    with deps.read_session() as session:
        rows = repo.all_products(session)
        categories = sorted({r.category for r in rows if r.category})
        matching = [
            r
            for r in rows
            if (not category or r.category == category)
            and (not term or term in f"{r.sku} {r.name}".lower())
        ]
        read_at = session.scalar(select(func.max(ProductRow.read_at)))
        return {
            "categories": categories,
            "total": len(matching),
            "read_at": iso(read_at),
            "products": [
                {
                    "sku": r.sku,
                    "name": r.name,
                    "category": r.category,
                    "units": dict(r.units),
                    "stock": r.stock,
                    "list_price": unit_price(r.list_price),
                    "fits": list(r.fits),
                    "substitutes": list(r.substitutes),
                    "stock_read_at": iso(r.stock_read_at),
                }
                for r in matching[: max(limit, 0)]
            ],
        }


def customers(deps: Deps) -> list[dict[str, str]]:
    with deps.read_session() as session:
        return [
            {
                "id": c.id,
                "name": c.name,
                "contact": c.contact,
                "initials": initials(c.contact or c.name),
                "delivery": c.delivery,
            }
            for c in repo.all_customers(session)
        ]


def activity(deps: Deps, limit: int = ACTIVITY_LIMIT) -> list[dict[str, Any]]:
    """Newest first. Request events are labelled with the request id."""
    with deps.read_session() as session:
        rows = session.scalars(
            select(EventRow).order_by(EventRow.at.desc(), EventRow.pk.desc()).limit(limit)
        )
        return [
            {
                "at": iso(e.at),
                "request_id": e.request_id,
                "label": f"{e.request_id} · {e.label}" if e.request_id else e.label,
                "actor": e.actor,
            }
            for e in rows
        ]


def export(deps: Deps, request_id: str) -> dict[str, Any]:
    detail = request_detail(deps, request_id)
    if detail["status"] != "submitted":
        raise Blocked("Only a submitted order can be exported.")
    with deps.read_session() as session:
        row = get_row(session, request_id)
        return {
            "source": row.id,
            "reference": row.reference,
            "erp_order_number": row.erp_order_number,
            "customer": detail["customer"],
            "submitted_at": detail["submitted_at"],
            "currency": deps.currency,
            "total_before_tax": money(row.submitted_total),
            "erp_total": money(row.erp_total),
            "erp_total_differs": _erp_total_differs(row),
            "lines": row.snapshot or [],
            "history": detail["events"],
        }
