"""Clerk actions on a request. Each one is checked here, on the server, with the rules package,
and each writes an event to the request's history."""

from collections.abc import Callable
from math import isfinite

from sqlalchemy import select
from sqlalchemy.orm import Session

from order_desk import rules
from order_desk.actor import SYSTEM, acting_as
from order_desk.domain import Line
from order_desk.service import drafting, erp_sync, handoff, messaging
from order_desk.service.context import (
    LOCKED_STATUSES,
    Ctx,
    can_approve_reason,
    check_version,
    ensure_editable,
    get_row,
    line_or_404,
    load,
    reload_catalog,
)
from order_desk.service.deps import Blocked, Deps, Invalid, UpstreamFailed
from order_desk.service.drafting import free_line_id
from order_desk.store import repo
from order_desk.store.mapping import write_order
from order_desk.store.tables import MessageRow, RequestRow

MAX_TEXT = 4000
MAX_OWNER = 100
MAX_ANSWER_NOTE = 300

Change = Callable[[Session, Ctx], str]  # mutates ctx, returns the event label


def _edit(deps: Deps, request_id: str, change: Change, expected_version: int | None = None) -> Ctx:
    """Lock the request, refuse a save from an outdated view (`expected_version`) or a
    read-only request, apply the change, save and log it. The version rises on its own when
    the changes are flushed (store/versioning.py). Nothing here calls the ERP or a channel;
    a use case that needs to does so after this returns."""
    with deps.session() as session:
        row = get_row(session, request_id, lock=True)
        check_version(session, row, expected_version)
        ensure_editable(row, deps.clock())
        ctx = load(session, deps, row)
        label = change(session, ctx)
        write_order(row, ctx.order, ctx.now)
        repo.add_event(session, ctx.now, label, request_id)
        session.commit()
        return ctx


def _with_choice(line: Line, choice: str) -> None:
    line.clerk_choices = tuple(dict.fromkeys((*line.clerk_choices, choice)))


def _read_missing_price(deps: Deps, request_id: str, ctx: Ctx, sku: str) -> None:
    """After the clerk chose a product, read its stock and the customer's price when the
    cache has no price for it yet."""
    if ctx.customer and sku not in ctx.prices:
        erp_sync.refresh_request(deps, request_id)


def _require_product(session: Session, sku: str):
    found = repo.products(session, [sku])
    if sku not in found:
        raise Invalid(f"Unknown product {sku}")
    return found[sku]


def _position(ctx: Ctx, line: Line) -> int:
    return ctx.order.lines.index(line) + 1


# -- customer --------------------------------------------------------------------------


def pick_customer(
    deps: Deps, request_id: str, customer_id: str, expected_version: int | None = None
) -> None:
    def change(session: Session, ctx: Ctx) -> str:
        customer = repo.customer(session, customer_id)
        if customer is None:
            raise Invalid(f"Unknown customer {customer_id}")
        ctx.order.customer_id = customer.id
        ctx.customer = customer
        ctx.row.suggested_customer_id = None
        rules.invalidate(ctx.order)
        # Prices belong to the customer, so the old snapshot no longer holds.
        ctx.order.stock_checked_at = None
        return f"Customer account confirmed as {customer.name}"

    _edit(deps, request_id, change, expected_version)
    erp_sync.refresh_request(
        deps, request_id, label="Stock and prices read from the ERP for this customer"
    )


# -- lines -----------------------------------------------------------------------------


def pick_product(
    deps: Deps, request_id: str, line_id: str, sku: str, expected_version: int | None = None
) -> None:
    def change(session: Session, ctx: Ctx) -> str:
        line = line_or_404(ctx, line_id)
        _require_product(session, sku)
        line.sku = sku
        line.sku_confirmed = True
        _with_choice(line, "product")
        rules.invalidate(ctx.order, line)
        for other in ctx.order.lines:
            if other.for_line == line.id:
                other.reviewed = False
        reload_catalog(session, ctx)
        return f"Product {sku} selected for line {_position(ctx, line)}"

    ctx = _edit(deps, request_id, change, expected_version)
    _read_missing_price(deps, request_id, ctx, sku)


def confirm_unit(
    deps: Deps, request_id: str, line_id: str, expected_version: int | None = None
) -> None:
    def change(session: Session, ctx: Ctx) -> str:
        line = line_or_404(ctx, line_id)
        line.unit_confirmed = True
        rules.invalidate(ctx.order, line)
        return f"Selling unit confirmed as {line.unit}"

    _edit(deps, request_id, change, expected_version)


def confirm_quantity(
    deps: Deps, request_id: str, line_id: str, expected_version: int | None = None
) -> None:
    def change(session: Session, ctx: Ctx) -> str:
        line = line_or_404(ctx, line_id)
        line.qty_confirmed = True
        rules.invalidate(ctx.order, line)
        return f"Quantity on line {_position(ctx, line)} confirmed"

    _edit(deps, request_id, change, expected_version)


def _check_qty(qty: int | float | None) -> int | float | None:
    if qty is None:
        return None
    if isinstance(qty, bool) or not isinstance(qty, (int, float)) or not isfinite(qty):
        raise Invalid("Quantity must be a number or null")
    return int(qty) if float(qty).is_integer() else qty


def _check_unit(unit: str) -> str:
    unit = (unit or "").strip()
    if not unit or len(unit) > 40:
        raise Invalid("Unit must be a name of 1 to 40 characters")
    return unit


def set_quantity(
    deps: Deps,
    request_id: str,
    line_id: str,
    qty: int | float | None,
    expected_version: int | None = None,
) -> None:
    """The clerk typing a quantity confirms it, as choosing a unit confirms the unit. The
    rules still check that it is a whole number in range."""
    qty = _check_qty(qty)

    def change(session: Session, ctx: Ctx) -> str:
        line = line_or_404(ctx, line_id)
        line.qty = qty
        line.qty_confirmed = True
        rules.invalidate(ctx.order, line)
        shown = "no quantity" if qty is None else f"{qty:g}"
        return f"Quantity on line {_position(ctx, line)} changed to {shown}"

    _edit(deps, request_id, change, expected_version)


def set_unit(
    deps: Deps, request_id: str, line_id: str, unit: str, expected_version: int | None = None
) -> None:
    unit = _check_unit(unit)

    def change(session: Session, ctx: Ctx) -> str:
        line = line_or_404(ctx, line_id)
        line.unit = unit
        line.unit_confirmed = True
        rules.invalidate(ctx.order, line)
        return f"Selling unit on line {_position(ctx, line)} changed to {unit}"

    _edit(deps, request_id, change, expected_version)


def add_line(
    deps: Deps,
    request_id: str,
    sku: str,
    qty: int | float | None,
    unit: str,
    expected_version: int | None = None,
) -> None:
    """A line the clerk adds is what the clerk decided, so it starts confirmed but unreviewed."""
    qty = _check_qty(qty)
    unit = _check_unit(unit)

    def change(session: Session, ctx: Ctx) -> str:
        _require_product(session, sku)
        line = Line(
            id=free_line_id(ctx.order),
            sku=sku,
            qty=qty,
            unit=unit,
            reviewed=False,
            clerk_choices=("added",),
        )
        ctx.order.lines.append(line)
        rules.invalidate(ctx.order, line)
        reload_catalog(session, ctx)
        return f"Line {len(ctx.order.lines)} added by the clerk: {sku}"

    ctx = _edit(deps, request_id, change, expected_version)
    _read_missing_price(deps, request_id, ctx, sku)


def remove_line(
    deps: Deps, request_id: str, line_id: str, expected_version: int | None = None
) -> None:
    def change(session: Session, ctx: Ctx) -> str:
        line = line_or_404(ctx, line_id)
        position = _position(ctx, line)
        ctx.order.lines.remove(line)
        for other in ctx.order.lines:
            if other.for_line == line.id:
                other.for_line = None
                other.reviewed = False
        rules.invalidate(ctx.order)
        return f"Line {position} removed ({line.sku or 'no product'})"

    _edit(deps, request_id, change, expected_version)


def unlink_line(
    deps: Deps, request_id: str, line_id: str, expected_version: int | None = None
) -> None:
    """Take an accessory line off the line it was drafted for, so it is ordered on its own
    and no longer has to fit that product. A re-draft keeps it unlinked."""

    def change(session: Session, ctx: Ctx) -> str:
        line = line_or_404(ctx, line_id)
        if not line.for_line:
            raise Blocked("This line is not an accessory of another line.")
        parent = next((x for x in ctx.order.lines if x.id == line.for_line), None)
        line.for_line = None
        _with_choice(line, "unlinked")
        rules.invalidate(ctx.order, line)
        of = f" from line {_position(ctx, parent)}" if parent else ""
        return f"Line {_position(ctx, line)} unlinked{of}; it is ordered on its own"

    _edit(deps, request_id, change, expected_version)


def review_line(
    deps: Deps, request_id: str, line_id: str, expected_version: int | None = None
) -> None:
    def change(session: Session, ctx: Ctx) -> str:
        line = line_or_404(ctx, line_id)
        found = rules.line_issues(ctx.order, line, ctx.catalog, max_qty=deps.max_qty)
        if found:
            raise Blocked(f"Line {_position(ctx, line)}: {found[0]}")
        rules.review_line(ctx.order, line, ctx.catalog, max_qty=deps.max_qty)
        return f"Line {_position(ctx, line)} checked against source and catalog"

    _edit(deps, request_id, change, expected_version)


def review_all(deps: Deps, request_id: str, expected_version: int | None = None) -> int:
    """Reviews every line that has no issue and that the model drafted without any doubt.
    Lines with issues are left as they are. A line where the model listed candidates, gave
    a reason or left a field unconfirmed (`rules.needs_individual_review`) is skipped: the
    clerk reviews it on its own. Returns how many lines were skipped that way."""
    skipped = 0

    def change(session: Session, ctx: Ctx) -> str:
        nonlocal skipped
        done = 0
        for x in ctx.order.lines:
            if x.reviewed:
                continue
            if rules.needs_individual_review(x):
                skipped += 1
                continue
            done += rules.review_line(ctx.order, x, ctx.catalog, max_qty=deps.max_qty)
        label = f"All clear order lines reviewed ({done} lines)"
        if skipped:
            flagged = "flagged" if deps.demo_mode else "AI-flagged"
            label += f"; {skipped} {flagged} {'line needs' if skipped == 1 else 'lines need'}"
            label += " review one by one"
        return label

    _edit(deps, request_id, change, expected_version)
    return skipped


def accept_substitute(
    deps: Deps,
    request_id: str,
    line_id: str,
    sku: str,
    agreed: bool,
    expected_version: int | None = None,
) -> None:
    """Only a substitute the rules offer for this line, and only once the clerk records that
    the customer agreed to the changed product and price."""
    if not agreed:
        raise Invalid("Record that the customer agreed before using a substitute")

    def change(session: Session, ctx: Ctx) -> str:
        line = line_or_404(ctx, line_id)
        product = ctx.catalog.get(line.sku or "")
        offered = (
            rules.offered_substitutes(product, line, ctx.catalog, ctx.order) if product else []
        )
        if sku not in {x.sku for x in offered}:
            raise Blocked("This is not an approved substitute with enough stock for this line.")
        before = line.sku
        line.substituted_from = before
        line.sku = sku
        line.sku_confirmed = True
        rules.invalidate(ctx.order, line)
        reload_catalog(session, ctx)
        return f"Customer agreement recorded for {sku}; replaces {before}"

    ctx = _edit(deps, request_id, change, expected_version)
    _read_missing_price(deps, request_id, ctx, sku)


# -- order -----------------------------------------------------------------------------


def approve(deps: Deps, request_id: str, expected_version: int | None = None) -> None:
    def change(session: Session, ctx: Ctx) -> str:
        reason = can_approve_reason(ctx, deps)
        if reason:
            raise Blocked(reason)
        ctx.order.approved = True
        # Pin what the clerk approved. Handoff sends exactly this, or withdraws approval.
        ctx.row.approved_snapshot = handoff.approved_terms(ctx)
        return "Order approved for ERP handoff"

    _edit(deps, request_id, change, expected_version)


def unapprove(deps: Deps, request_id: str, expected_version: int | None = None) -> None:
    def change(session: Session, ctx: Ctx) -> str:
        ctx.order.approved = False
        return "Approval withdrawn"

    _edit(deps, request_id, change, expected_version)


def hold(deps: Deps, request_id: str, expected_version: int | None = None) -> None:
    def change(session: Session, ctx: Ctx) -> str:
        if ctx.order.status == "held":
            raise Blocked("This request is already on hold.")
        ctx.order.status = "held"
        ctx.order.approved = False
        return "Request put on hold"

    _edit(deps, request_id, change, expected_version)


def reopen(deps: Deps, request_id: str, expected_version: int | None = None) -> None:
    """Back to `waiting` when a reply is still awaited, otherwise `open` (docs/design.md)."""

    def change(session: Session, ctx: Ctx) -> str:
        if ctx.order.status != "held":
            raise Blocked("Only a request on hold can be reopened.")
        question = ctx.order.awaiting_reply and _last_sent_kind(session, ctx.row.id) == (
            "clarification"
        )
        ctx.order.status = "waiting" if question else "open"
        ctx.order.approved = False
        return "Request reopened for review"

    _edit(deps, request_id, change, expected_version)


def refresh_stock(deps: Deps, request_id: str, expected_version: int | None = None) -> None:
    problem = erp_sync.refresh_request(
        deps,
        request_id,
        label="ERP stock and customer prices refreshed",
        invalidate=True,
        expected_version=expected_version,
    )
    if problem == erp_sync.ERP_PAUSED:
        raise Blocked(problem)
    if problem:
        raise UpstreamFailed(problem)


def link_refusal(row: RequestRow, original: RequestRow) -> str | None:
    """Why this request may not be linked to `original`, or None.

    Linking copies this request's messages into the original, and a re-draft of the original
    reads them as the thread. So both requests must belong to the same identified customer
    account: a sender nobody has identified, or a website form's suggested account, could
    otherwise change another customer's order."""
    if not row.customer_id:
        return (
            f"Identify the customer of this request first. Linking copies its messages into "
            f"{original.id}, so the sender must be confirmed as the same customer account."
        )
    if not original.customer_id:
        return f"Identify the customer of {original.id} first, then link this request to it."
    if row.customer_id != original.customer_id:
        return (
            f"{original.id} belongs to another customer account. Keep this request "
            "separate, or correct its customer first."
        )
    return None


def link_duplicate(deps: Deps, request_id: str, expected_version: int | None = None) -> None:
    """Keep this conversation on the original request and never create a second order."""
    with deps.session() as session:
        row = get_row(session, request_id, lock=True)
        now = deps.clock()
        check_version(session, row, expected_version)
        ensure_editable(row, now)
        if not row.duplicate_of or row.duplicate_resolved:
            raise Blocked("This request is not flagged as a possible duplicate.")
        original = get_row(session, row.duplicate_of, lock=True)
        refusal = link_refusal(row, original)
        if refusal:
            raise Blocked(refusal)
        for m in list(session.query(MessageRow).filter(MessageRow.request_id == row.id)):
            session.add(
                MessageRow(
                    request_id=original.id,
                    channel=m.channel,
                    external_id=None,
                    direction=m.direction,
                    kind=m.kind,
                    status=m.status,
                    error=m.error,
                    address=m.address,
                    subject=m.subject,
                    text=m.text,
                    at=m.at,
                    source_request_id=m.source_request_id,
                )
            )
        row.status = "linked"
        row.duplicate_resolved = True
        row.approved = False
        row.updated_at = now
        label = deps.channel_labels.get(row.channel, row.channel).lower()
        repo.add_event(
            session,
            now,
            f"{row.id} reviewed and linked as duplicate; {label} retained",
            original.id,
        )
        repo.add_event(session, now, f"Linked to {original.id}; no second ERP order", row.id)
        session.commit()


def keep_separate(deps: Deps, request_id: str, expected_version: int | None = None) -> None:
    def change(session: Session, ctx: Ctx) -> str:
        if not ctx.order.duplicate_of or ctx.order.duplicate_resolved:
            raise Blocked("This request is not flagged as a possible duplicate.")
        ctx.order.duplicate_resolved = True
        rules.invalidate(ctx.order)
        return "Clerk confirmed this is a separate order; duplicate warning cleared"

    _edit(deps, request_id, change, expected_version)


def assign_owner(
    deps: Deps, request_id: str, owner: str, expected_version: int | None = None
) -> None:
    owner = (owner or "").strip()
    if len(owner) > MAX_OWNER:
        raise Invalid(f"Owner must be at most {MAX_OWNER} characters")

    def change(session: Session, ctx: Ctx) -> str:
        ctx.row.owner = owner
        return f"Assigned to {owner}" if owner else "Owner cleared"

    _edit(deps, request_id, change, expected_version)


def edit_notes(
    deps: Deps, request_id: str, notes: str, expected_version: int | None = None
) -> None:
    if len(notes or "") > MAX_TEXT:
        raise Invalid(f"Notes must be at most {MAX_TEXT} characters")

    def change(session: Session, ctx: Ctx) -> str:
        ctx.row.notes = notes or ""
        return "Internal note updated"

    _edit(deps, request_id, change, expected_version)


# -- messages to the customer ----------------------------------------------------------


def _send_and_wait(
    deps: Deps,
    request_id: str,
    text: str,
    kind: str,
    label: str,
    expected_version: int | None = None,
) -> None:
    text = (text or "").strip()
    if not text:
        raise Invalid("Write a message first.")
    if len(text) > MAX_TEXT:
        raise Invalid(f"A message must be at most {MAX_TEXT} characters")
    with deps.session() as session:
        row = get_row(session, request_id)
        check_version(session, row, expected_version)
        ensure_editable(row, deps.clock())
        target = messaging.reply_target(session, deps, row)
    # Sent outside any database transaction; the outcome is recorded afterwards.
    external_id, error = messaging.deliver(target, text)
    with deps.session() as session:
        row = get_row(session, request_id, lock=True)
        messaging.record(session, deps, row, target, text, kind, external_id, error)
        now = deps.clock()
        if error:
            repo.add_event(session, now, f"Message could not be sent: {error}", request_id)
            session.commit()
            raise UpstreamFailed(f"The message could not be sent: {error}")
        if row.status not in LOCKED_STATUSES:
            _expect_answer(row, now, question=kind == "clarification")
        repo.add_event(session, now, label, request_id)
        session.commit()


def _expect_answer(row: RequestRow, now, *, question: bool) -> None:
    """After a message to the customer, their next message on the thread continues this
    request (`awaiting_reply`). Only a clarification question also blocks approval until
    they answer (status `waiting`); a plain reply, such as a thank-you, does not."""
    row.awaiting_reply = True
    if question:
        if row.status != "held":
            row.status = "waiting"
        row.approved = False
    row.updated_at = now


def _last_sent_kind(session: Session, request_id: str) -> str | None:
    return session.scalars(
        select(MessageRow.kind)
        .where(
            MessageRow.request_id == request_id,
            MessageRow.direction == "out",
            MessageRow.status == "sent",
            MessageRow.kind.in_(("clarification", "reply")),
        )
        .order_by(MessageRow.at.desc(), MessageRow.pk.desc())
    ).first()


def send_clarification(
    deps: Deps, request_id: str, text: str | None = None, expected_version: int | None = None
) -> None:
    """Send the drafted question (or the clerk's edited version of it)."""
    if text is None:
        with deps.session() as session:
            text = get_row(session, request_id).suggested_clarification
    _send_and_wait(
        deps,
        request_id,
        text,
        "clarification",
        "Clarification sent; waiting for the customer",
        expected_version,
    )


def send_reply(deps: Deps, request_id: str, text: str, expected_version: int | None = None) -> None:
    """A plain message to the customer. Their answer continues this request, but the reply
    does not block approval; a question that must be answered first is a clarification."""
    _send_and_wait(deps, request_id, text, "reply", "Reply sent to the customer", expected_version)


def mark_answered(
    deps: Deps, request_id: str, note: str, expected_version: int | None = None
) -> None:
    """The clerk records that the customer answered another way (a phone call, in person),
    with a short note of the answer. Ends the wait for a reply on the thread."""
    note = " ".join((note or "").split())
    if not note:
        raise Invalid("Write a short note of how the customer answered.")
    if len(note) > MAX_ANSWER_NOTE:
        raise Invalid(f"The note must be at most {MAX_ANSWER_NOTE} characters")

    def change(session: Session, ctx: Ctx) -> str:
        if not ctx.order.awaiting_reply and ctx.order.status != "waiting":
            raise Blocked("This request is not waiting for the customer.")
        ctx.order.awaiting_reply = False
        if ctx.order.status == "waiting":
            ctx.order.status = "open"
        ctx.order.approved = False
        return f"Clerk recorded that the customer answered outside the thread: {note}"

    _edit(deps, request_id, change, expected_version)


def resolve_reconciliation(
    deps: Deps, request_id: str, erp_order_number: str | None, expected_version: int | None = None
) -> None:
    """The clerk's answer after checking the ERP: the number of the order kept there for
    this request, or None when no valid order exists and the request is to be reopened."""
    handoff.resolve_reconciliation(deps, request_id, erp_order_number, expected_version)


def retry_confirmation(deps: Deps, request_id: str, expected_version: int | None = None) -> None:
    with deps.session() as session:
        row = get_row(session, request_id)
        check_version(session, row, expected_version)
        if not row.erp_order_number or row.confirmation == "sent":
            raise Blocked("There is no failed confirmation to retry.")
    messaging.send_confirmation(deps, request_id)


def redraft(deps: Deps, request_id: str, expected_version: int | None = None) -> None:
    """Run the AI draft again from the whole thread, while the clerk waits."""
    with deps.session() as session:
        row = get_row(session, request_id, lock=True)
        check_version(session, row, expected_version)
        ensure_editable(row, deps.clock())
        repo.add_event(
            session, deps.clock(), f"{deps.draft_name} requested by the clerk", request_id
        )
        session.commit()
    with acting_as(SYSTEM):  # the clerk asked; the draft itself is the system's work
        drafting.draft(deps, request_id)
