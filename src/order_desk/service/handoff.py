"""ERP handoff, exactly as "Created once" in docs/design.md.

The reference is fixed before the first attempt and is unique in the database. Every attempt
asks the ERP for an order with that reference before creating one, because after a timeout it
is unknown whether the create took effect. After a create call that went unanswered, a retry
only looks the order up until `Deps.handoff_retry_wait` has passed. Stock and the customer's
prices are read again and the rules run again right before the create, and what is sent
must equal what the clerk approved. The order number is sent to the customer only after it
is stored.

The attempt is claimed with one atomic UPDATE (a compare-and-set on the claim and the
order number), so of any number of concurrent handoffs exactly one talks to the ERP. No
database transaction stays open during the ERP calls, and recording the outcome writes only
the fields the handoff owns, so what intake or the clerk changed meanwhile is kept.
"""

import logging
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from functools import partial
from typing import Any

import httpx
from sqlalchemy import func, or_, select, update

from order_desk import rules
from order_desk.connectors.base import ConnectorError, ErpRejected, ErpUnavailable
from order_desk.domain import ErpOrder, ErpOrderLine, ErpOrderRequest
from order_desk.service import drafting, erp_sync, intake, messaging
from order_desk.service.context import (
    HANDOFF_CLAIM_TIMEOUT,
    Ctx,
    claim_live,
    get_row,
    handoff_block,
    load,
)
from order_desk.service.deps import Blocked, Deps, UpstreamFailed
from order_desk.store import repo
from order_desk.store.tables import MessageRow, RequestRow

log = logging.getLogger(__name__)

CENT = Decimal("0.01")
REFERENCE_MAX_LENGTH = 25  # Priority's ORDERS.REFERENCE, the shortest field among the ERPs
ERP_PAUSED = "ERP is paused. Reconnect it in Connections, then retry."
RUNNING = "A handoff of this request is already running."
INTERRUPTED = (
    "ERP connection interrupted. Retry the handoff: it checks the ERP for this order before "
    "creating one."
)
REAPPROVE = "Review the order and approve it again."


def new_reference(request_id: str) -> str:
    """The request id and a random suffix, so a reset database never reuses a reference
    that an ERP already holds."""
    reference = f"{request_id}-{secrets.token_hex(3)}"
    if len(reference) > REFERENCE_MAX_LENGTH:
        raise Blocked(
            f"The order desk reference {reference} is longer than {REFERENCE_MAX_LENGTH} "
            "characters. Use a shorter REQUEST_ID_PREFIX."
        )
    return reference


def erp_request(ctx: Ctx, reference: str) -> ErpOrderRequest:
    lines = []
    for line in ctx.order.lines:
        product = ctx.catalog[line.sku]
        lines.append(
            ErpOrderLine(
                sku=line.sku,
                qty=int(line.qty),
                unit=line.unit,
                base_qty=int(rules.base_units(product, line)),
                unit_price=ctx.prices[line.sku],
                amount=rules.line_amount(product, line, ctx.prices),
            )
        )
    return ErpOrderRequest(
        reference=reference,
        customer_id=ctx.order.customer_id,
        lines=lines,
        total=rules.order_total(ctx.order, ctx.catalog, ctx.prices),
        note=f"Order desk request {ctx.order.id}",
    )


def approved_terms(ctx: Ctx) -> dict[str, Any]:
    """What the clerk approves: every line as it would be sent, and the total."""
    request = erp_request(ctx, "")
    return {
        "customer_id": request.customer_id,
        "lines": [
            {
                "line_id": line.id,
                "sku": sent.sku,
                "qty": sent.qty,
                "unit": sent.unit,
                "base_qty": sent.base_qty,
                "unit_price": str(sent.unit_price),
                "amount": str(sent.amount),
            }
            for line, sent in zip(ctx.order.lines, request.lines, strict=True)
        ],
        "total": str(request.total),
    }


def differs_from_approval(approved: dict[str, Any] | None, ctx: Ctx) -> str | None:
    """Why the order as it would be sent now is not what the clerk approved, or None."""
    if not approved:
        return "The approval does not record what was approved"
    now = approved_terms(ctx)
    if approved.get("customer_id") != now["customer_id"]:
        return "The customer changed since approval"
    if len(approved["lines"]) != len(now["lines"]):
        return "The order lines changed since approval"
    for i, (was, is_) in enumerate(zip(approved["lines"], now["lines"], strict=True), start=1):
        if (was["line_id"], was["sku"], was["qty"], was["unit"]) != (
            is_["line_id"],
            is_["sku"],
            is_["qty"],
            is_["unit"],
        ):
            return f"Line {i} changed since approval"
        if Decimal(was["unit_price"]) != Decimal(is_["unit_price"]):
            return (
                f"Line {i}: the price of {is_['sku']} changed since approval, "
                f"from {was['unit_price']} to {is_['unit_price']} per piece"
            )
        if was["base_qty"] != is_["base_qty"]:
            return (
                f"Line {i}: the {is_['unit']} of {is_['sku']} now holds a different number of "
                f"pieces ({was['base_qty']} approved, {is_['base_qty']} now)"
            )
        if Decimal(was["amount"]) != Decimal(is_["amount"]):
            return f"Line {i}: the amount changed since approval"
    if Decimal(approved["total"]) != Decimal(now["total"]):
        return "The total changed since approval"
    return None


def _snapshot(ctx: Ctx, request: ErpOrderRequest) -> list[dict]:
    return [
        {
            "line_id": line.id,
            "sku": sent.sku,
            "name": ctx.catalog[sent.sku].name,
            "qty": sent.qty,
            "unit": sent.unit,
            "base_qty": sent.base_qty,
            "unit_price": str(sent.unit_price),
            "amount": str(sent.amount),
            "substituted_from": line.substituted_from,
        }
        for line, sent in zip(ctx.order.lines, request.lines, strict=True)
    ]


@dataclass
class Claim:
    ctx: Ctx
    reference: str
    last_message_pk: int  # messages after this one arrived during the attempt
    create_unanswered_at: datetime | None
    approved_snapshot: dict[str, Any] | None


def _claim(deps: Deps, request_id: str) -> Claim | None:
    """Check the gates, fix the reference and record the attempt. None when the request
    already has an ERP order number (nothing more happens, even while the ERP is paused)."""
    with deps.session() as session:
        row = get_row(session, request_id, lock=True)
        if row.erp_order_number:
            return None
        ctx = load(session, deps, row)
        reason = handoff_block(ctx, deps)
        if reason:
            raise Blocked(reason)
        if repo.is_paused(session, "erp"):
            raise Blocked(ERP_PAUSED)
        if claim_live(row, ctx.now):
            raise Blocked(RUNNING)
        # Compare-and-set: only one caller can move the claim, whatever the database does
        # with the row lock above. The reference is fixed in the same statement.
        claimed = session.execute(
            update(RequestRow)
            .where(
                RequestRow.id == request_id,
                RequestRow.erp_order_number.is_(None),
                or_(
                    RequestRow.handoff_claimed_at.is_(None),
                    RequestRow.handoff_claimed_at < ctx.now - HANDOFF_CLAIM_TIMEOUT,
                ),
            )
            .values(
                handoff_claimed_at=ctx.now,
                handoff_attempts=RequestRow.handoff_attempts + 1,
                reference=func.coalesce(RequestRow.reference, new_reference(row.id)),
            )
            .execution_options(synchronize_session=False)
        )
        if claimed.rowcount != 1:
            session.rollback()
            raise Blocked(RUNNING)
        session.refresh(row)
        last = session.scalar(
            select(func.max(MessageRow.pk)).where(MessageRow.request_id == request_id)
        )
        repo.add_event(session, ctx.now, f"ERP handoff attempt {row.handoff_attempts}", row.id)
        session.commit()
        return Claim(ctx, row.reference, last or 0, row.create_unanswered_at, row.approved_snapshot)


def _release(
    deps: Deps,
    claim: Claim,
    label: str,
    *,
    reading: erp_sync.Reading | None = None,
    withdraw: bool = False,
    **fields,
) -> None:
    """Record the outcome of an attempt that created nothing and release the claim. Only
    the handoff's own fields are written; with `withdraw`, the approval and every line
    review are cleared too. A draft postponed during the attempt runs now."""
    with deps.session() as session:
        row = get_row(session, claim.ctx.order.id, lock=True)
        now = deps.clock()
        if reading is not None:
            erp_sync.store_reading(session, deps, reading)
            row.stock_checked_at = now
        for name, value in fields.items():
            setattr(row, name, value)
        if withdraw:
            row.approved = False
            for line in row.lines:
                line.reviewed = False
            if row.status == "error":
                row.status = "open"
        row.handoff_claimed_at = None
        row.updated_at = now
        repo.add_event(session, now, label, row.id)
        redraft = row.drafting == "pending" and bool(row.lines)
        session.commit()
    if redraft:
        deps.runner(partial(drafting.draft_in_background, deps, claim.ctx.order.id))


def _create_not_sent(exc: BaseException) -> bool:
    """Whether the ERP connection failed before the create request could be sent."""
    seen = exc
    while seen is not None:
        if isinstance(seen, (httpx.ConnectError, httpx.ConnectTimeout)):
            return True
        seen = seen.__cause__ or seen.__context__
    return False


def _retry_wait(deps: Deps) -> timedelta:
    return timedelta(0) if deps.demo_mode else deps.handoff_retry_wait


def handoff(deps: Deps, request_id: str) -> None:
    """Create the ERP order once, then send the customer its number."""
    claim = _claim(deps, request_id)
    if claim is None:
        return
    ctx, reference = claim.ctx, claim.reference
    create_sent = False
    reading = None
    try:
        order = deps.erp.find_order(reference)
        if order is not None:
            label = f"ERP already has order {order.number} for {reference}; adopted it"
        else:
            ready_at = (
                claim.create_unanswered_at + _retry_wait(deps)
                if claim.create_unanswered_at
                else None
            )
            if ready_at and deps.clock() < ready_at:
                wait = int((ready_at - deps.clock()).total_seconds()) + 1
                message = (
                    f"The ERP did not answer the last attempt to create this order and does "
                    f"not show order {reference} yet. To avoid a second order, it can be "
                    f"created again from {ready_at:%H:%M:%S} UTC, in {wait} seconds. A retry "
                    "before then only checks the ERP."
                )
                _release(deps, claim, f"No ERP order for {reference} yet; creating it waits")
                raise Blocked(message)
            skus = sorted({x.sku for x in ctx.order.lines if x.sku})
            reading = erp_sync.read_erp(deps, ctx.order.customer_id, skus)
            for sku, available in reading.stock.items():
                if sku in ctx.catalog:
                    ctx.catalog[sku].stock = available
            ctx.prices = {**ctx.prices, **reading.prices}
            for sku in set(skus) - set(reading.prices):
                ctx.prices.pop(sku, None)
            ctx.order.stock_checked_at = deps.clock()
            reason = handoff_block(ctx, deps)
            if reason:
                _release(
                    deps,
                    claim,
                    f"Stock or prices changed before handoff; approval withdrawn. {reason}",
                    reading=reading,
                    withdraw=True,
                )
                raise Blocked(reason)
            changed = differs_from_approval(claim.approved_snapshot, ctx)
            if changed:
                _release(
                    deps,
                    claim,
                    f"{changed}; approval withdrawn, nothing was sent to the ERP",
                    reading=reading,
                    withdraw=True,
                )
                raise Blocked(f"{changed}. {REAPPROVE}")
            request = erp_request(ctx, reference)
            create_sent = True
            order = deps.erp.create_order(request)
            label = f"{order.number} created in the ERP"
    except ErpUnavailable as exc:
        unanswered = create_sent and not _create_not_sent(exc)
        erp_sync.record_erp_problem(deps, exc)
        _release(
            deps,
            claim,
            f"ERP connection interrupted during handoff: {exc}",
            status="error",
            **({"create_unanswered_at": deps.clock()} if unanswered else {}),
        )
        raise UpstreamFailed(INTERRUPTED) from exc
    except ErpRejected as exc:
        erp_sync.record_erp_problem(deps, exc)
        _release(deps, claim, f"ERP rejected the order: {exc}")
        raise UpstreamFailed(f"The ERP rejected the order: {exc}") from exc
    if _record_success(deps, claim, order, label):
        return  # the ERP total differs: the clerk checks the order, then sends the confirmation
    try:
        messaging.send_confirmation(deps, request_id)
    except Exception:
        # The order exists and is stored; the confirmation can be retried on its own.
        log.exception("confirmation of %s failed", request_id)


def total_differs(approved: Decimal, erp_total: Decimal | None) -> bool:
    """Whether the ERP's own total is not the approved one. No reported total never differs."""
    return erp_total is not None and (
        rules.round_half_up(Decimal(erp_total), CENT)
        != rules.round_half_up(Decimal(approved), CENT)
    )


def _record_success(deps: Deps, claim: Claim, order: ErpOrder, label: str) -> bool:
    """Store the created (or adopted) order. Returns True when the ERP's total differs from the
    approved total, in which case the customer confirmation is held back."""
    ctx = claim.ctx
    request = erp_request(ctx, claim.reference)
    # The ERP owns stock: read it again rather than subtracting here.
    try:
        stock = deps.erp.get_stock([x.sku for x in request.lines])
    except ConnectorError:
        stock = None
        label += ". Stock could not be read again afterwards"
    follow_up = None
    with deps.session() as session:
        row = get_row(session, ctx.order.id, lock=True)
        now = deps.clock()
        if stock:
            repo.update_stock(session, stock, now)
        row.erp_order_number = order.number
        row.status = "submitted"
        row.submitted_at = now
        row.submitted_total = Decimal(request.total)
        row.erp_total = order.total
        differs = total_differs(request.total, order.total)
        row.snapshot = _snapshot(ctx, request)
        row.handoff_claimed_at = None
        row.create_unanswered_at = None
        row.updated_at = now
        if row.drafting == "pending":
            row.drafting = "drafted"
        repo.add_event(session, now, label, row.id)
        if differs:
            repo.add_event(
                session,
                now,
                f"The ERP recorded a total of {rules.round_half_up(order.total, CENT)} but "
                f"the approved total was {rules.round_half_up(request.total, CENT)}. The "
                "confirmation was not sent: check the order in the ERP, then send it from "
                "this request",
                row.id,
            )
        erp_sync.note_erp_ok(session)
        late = list(
            session.scalars(
                select(MessageRow)
                .where(
                    MessageRow.request_id == row.id,
                    MessageRow.direction == "in",
                    MessageRow.pk > claim.last_message_pk,
                )
                .order_by(MessageRow.pk)
            )
        )
        if late:
            follow_up = intake.open_follow_up(session, deps, row, late)
        session.commit()
    if follow_up:
        deps.runner(partial(drafting.draft_in_background, deps, follow_up))
    return differs
