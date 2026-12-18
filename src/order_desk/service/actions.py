"""Clerk actions on a request. Each one is checked here, on the server, with the rules package,
and each writes an event to the request's history."""

from collections.abc import Callable
from math import isfinite

from sqlalchemy.orm import Session

from order_desk import rules
from order_desk.domain import Line
from order_desk.service import drafting, erp_sync, handoff, messaging
from order_desk.service.context import (
    LOCKED_STATUSES,
    Ctx,
    can_approve_reason,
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

Change = Callable[[Session, Ctx], str]  # mutates ctx, returns the event label


def _edit(deps: Deps, request_id: str, change: Change) -> Ctx:
    """Lock the request, refuse if read-only, apply the change, save and log it. Nothing
    here calls the ERP or a channel; a use case that needs to does so after this returns."""
    with deps.session() as session:
        row = get_row(session, request_id, lock=True)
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


def pick_customer(deps: Deps, request_id: str, customer_id: str) -> None:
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

    _edit(deps, request_id, change)
    erp_sync.refresh_request(
        deps, request_id, label="Stock and prices read from the ERP for this customer"
    )


# -- lines -----------------------------------------------------------------------------


def pick_product(deps: Deps, request_id: str, line_id: str, sku: str) -> None:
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

    ctx = _edit(deps, request_id, change)
    _read_missing_price(deps, request_id, ctx, sku)


def confirm_unit(deps: Deps, request_id: str, line_id: str) -> None:
    def change(session: Session, ctx: Ctx) -> str:
        line = line_or_404(ctx, line_id)
        line.unit_confirmed = True
        rules.invalidate(ctx.order, line)
        return f"Selling unit confirmed as {line.unit}"

    _edit(deps, request_id, change)


def confirm_quantity(deps: Deps, request_id: str, line_id: str) -> None:
    def change(session: Session, ctx: Ctx) -> str:
        line = line_or_404(ctx, line_id)
        line.qty_confirmed = True
        rules.invalidate(ctx.order, line)
        return f"Quantity on line {_position(ctx, line)} confirmed"

    _edit(deps, request_id, change)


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


def set_quantity(deps: Deps, request_id: str, line_id: str, qty: int | float | None) -> None:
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

    _edit(deps, request_id, change)


def set_unit(deps: Deps, request_id: str, line_id: str, unit: str) -> None:
    unit = _check_unit(unit)

    def change(session: Session, ctx: Ctx) -> str:
        line = line_or_404(ctx, line_id)
        line.unit = unit
        line.unit_confirmed = True
        rules.invalidate(ctx.order, line)
        return f"Selling unit on line {_position(ctx, line)} changed to {unit}"

    _edit(deps, request_id, change)


def add_line(deps: Deps, request_id: str, sku: str, qty: int | float | None, unit: str) -> None:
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

    ctx = _edit(deps, request_id, change)
    _read_missing_price(deps, request_id, ctx, sku)


def remove_line(deps: Deps, request_id: str, line_id: str) -> None:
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

    _edit(deps, request_id, change)


def unlink_line(deps: Deps, request_id: str, line_id: str) -> None:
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

    _edit(deps, request_id, change)


def review_line(deps: Deps, request_id: str, line_id: str) -> None:
    def change(session: Session, ctx: Ctx) -> str:
        line = line_or_404(ctx, line_id)
        found = rules.line_issues(ctx.order, line, ctx.catalog, max_qty=deps.max_qty)
        if found:
            raise Blocked(f"Line {_position(ctx, line)}: {found[0]}")
        rules.review_line(ctx.order, line, ctx.catalog, max_qty=deps.max_qty)
        return f"Line {_position(ctx, line)} checked against source and catalog"

    _edit(deps, request_id, change)


def review_all(deps: Deps, request_id: str) -> None:
    """Reviews every line that has no issue; lines with issues are left as they are."""

    def change(session: Session, ctx: Ctx) -> str:
        done = [
            x
            for x in ctx.order.lines
            if not x.reviewed and rules.review_line(ctx.order, x, ctx.catalog, max_qty=deps.max_qty)
        ]
        return f"All clear order lines reviewed ({len(done)} lines)"

    _edit(deps, request_id, change)


def accept_substitute(deps: Deps, request_id: str, line_id: str, sku: str, agreed: bool) -> None:
    """Only a substitute the rules offer for this line, and only once the clerk records that
    the customer agreed to the changed product and price."""
    if not agreed:
        raise Invalid("Record that the customer agreed before using a substitute")

    def change(session: Session, ctx: Ctx) -> str:
        line = line_or_404(ctx, line_id)
        product = ctx.catalog.get(line.sku or "")
        offered = rules.offered_substitutes(product, line, ctx.catalog) if product else []
        if sku not in {x.sku for x in offered}:
            raise Blocked("This is not an approved substitute with enough stock for this line.")
        before = line.sku
        line.substituted_from = before
        line.sku = sku
        line.sku_confirmed = True
        rules.invalidate(ctx.order, line)
        reload_catalog(session, ctx)
        return f"Customer agreement recorded for {sku}; replaces {before}"

    ctx = _edit(deps, request_id, change)
    _read_missing_price(deps, request_id, ctx, sku)


# -- order -----------------------------------------------------------------------------


def approve(deps: Deps, request_id: str) -> None:
    def change(session: Session, ctx: Ctx) -> str:
        reason = can_approve_reason(ctx, deps)
        if reason:
            raise Blocked(reason)
        ctx.order.approved = True
        # Pin what the clerk approved. Handoff sends exactly this, or withdraws approval.
        ctx.row.approved_snapshot = handoff.approved_terms(ctx)
        return "Order approved for ERP handoff"

    _edit(deps, request_id, change)


def unapprove(deps: Deps, request_id: str) -> None:
    def change(session: Session, ctx: Ctx) -> str:
        ctx.order.approved = False
        return "Approval withdrawn"

    _edit(deps, request_id, change)


def hold(deps: Deps, request_id: str) -> None:
    def change(session: Session, ctx: Ctx) -> str:
        if ctx.order.status == "held":
            raise Blocked("This request is already on hold.")
        ctx.order.status = "held"
        ctx.order.approved = False
        return "Request put on hold"

    _edit(deps, request_id, change)


def reopen(deps: Deps, request_id: str) -> None:
    """Back to `waiting` when a reply is still awaited, otherwise `open` (docs/design.md)."""

    def change(session: Session, ctx: Ctx) -> str:
        if ctx.order.status != "held":
            raise Blocked("Only a request on hold can be reopened.")
        ctx.order.status = "waiting" if ctx.order.awaiting_reply else "open"
        ctx.order.approved = False
        return "Request reopened for review"

    _edit(deps, request_id, change)


def refresh_stock(deps: Deps, request_id: str) -> None:
    problem = erp_sync.refresh_request(
        deps, request_id, label="ERP stock and customer prices refreshed", invalidate=True
    )
    if problem == erp_sync.ERP_PAUSED:
        raise Blocked(problem)
    if problem:
        raise UpstreamFailed(problem)


def link_duplicate(deps: Deps, request_id: str) -> None:
    """Keep this conversation on the original request and never create a second order."""
    with deps.session() as session:
        row = get_row(session, request_id, lock=True)
        now = deps.clock()
        ensure_editable(row, now)
        if not row.duplicate_of or row.duplicate_resolved:
            raise Blocked("This request is not flagged as a possible duplicate.")
        original = get_row(session, row.duplicate_of, lock=True)
        if row.customer_id and original.customer_id and row.customer_id != original.customer_id:
            raise Blocked(
                f"{original.id} belongs to another customer account. Keep this request "
                "separate, or correct its customer first."
            )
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


def keep_separate(deps: Deps, request_id: str) -> None:
    def change(session: Session, ctx: Ctx) -> str:
        if not ctx.order.duplicate_of or ctx.order.duplicate_resolved:
            raise Blocked("This request is not flagged as a possible duplicate.")
        ctx.order.duplicate_resolved = True
        rules.invalidate(ctx.order)
        return "Clerk confirmed this is a separate order; duplicate warning cleared"

    _edit(deps, request_id, change)


def assign_owner(deps: Deps, request_id: str, owner: str) -> None:
    owner = (owner or "").strip()
    if len(owner) > MAX_OWNER:
        raise Invalid(f"Owner must be at most {MAX_OWNER} characters")

    def change(session: Session, ctx: Ctx) -> str:
        ctx.row.owner = owner
        return f"Assigned to {owner}" if owner else "Owner cleared"

    _edit(deps, request_id, change)


def edit_notes(deps: Deps, request_id: str, notes: str) -> None:
    if len(notes or "") > MAX_TEXT:
        raise Invalid(f"Notes must be at most {MAX_TEXT} characters")

    def change(session: Session, ctx: Ctx) -> str:
        ctx.row.notes = notes or ""
        return "Internal note updated"

    _edit(deps, request_id, change)


# -- messages to the customer ----------------------------------------------------------


def _send_and_wait(deps: Deps, request_id: str, text: str, kind: str, label: str) -> None:
    text = (text or "").strip()
    if not text:
        raise Invalid("Write a message first.")
    if len(text) > MAX_TEXT:
        raise Invalid(f"A message must be at most {MAX_TEXT} characters")
    with deps.session() as session:
        row = get_row(session, request_id)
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
            _mark_waiting(row, now)
        repo.add_event(session, now, label, request_id)
        session.commit()


def _mark_waiting(row: RequestRow, now) -> None:
    row.awaiting_reply = True
    row.status = "waiting"
    row.approved = False
    row.updated_at = now


def send_clarification(deps: Deps, request_id: str, text: str | None = None) -> None:
    """Send the drafted question (or the clerk's edited version of it)."""
    if text is None:
        with deps.session() as session:
            text = get_row(session, request_id).suggested_clarification
    _send_and_wait(
        deps, request_id, text, "clarification", "Clarification sent; waiting for the customer"
    )


def send_reply(deps: Deps, request_id: str, text: str) -> None:
    _send_and_wait(deps, request_id, text, "reply", "Reply sent; waiting for a response")


def retry_confirmation(deps: Deps, request_id: str) -> None:
    with deps.session() as session:
        row = get_row(session, request_id)
        if not row.erp_order_number or row.confirmation == "sent":
            raise Blocked("There is no failed confirmation to retry.")
    messaging.send_confirmation(deps, request_id)


def redraft(deps: Deps, request_id: str) -> None:
    """Run the AI draft again from the whole thread, while the clerk waits."""
    with deps.session() as session:
        row = get_row(session, request_id, lock=True)
        ensure_editable(row, deps.clock())
        repo.add_event(session, deps.clock(), "AI draft requested by the clerk", request_id)
        session.commit()
    drafting.draft(deps, request_id)
