"""ERP handoff, exactly as "Created once" in docs/design.md.

The reference is fixed before the first attempt and is unique in the database. Every attempt
asks the ERP for an order with that reference before creating one, because after a timeout it
is unknown whether the create took effect. What a create call sends is stored just before it
is sent, and until its outcome is known the request is read-only: an order found later by
reference is adopted only if it matches what was sent (its lines where the ERP reports them,
and its total), otherwise the request waits for a person to reconcile it. After a create call
that went unanswered, a retry only looks the order up until `Deps.handoff_retry_wait` has
passed. Stock and the customer's prices are read again and the rules run again right before
the create, and what is sent must equal what the clerk approved. The order number is sent
to the customer only after it is stored.

The attempt is claimed with one atomic UPDATE (a compare-and-set on the claim and the order
number) that also writes a random claim token, so of any number of concurrent handoffs
exactly one talks to the ERP. The claim is a lease: every write of the outcome requires the
token, and a handoff stops before the create call once HANDOFF_DEADLINE of the lease is used,
so a handoff that outlives its claim cannot overwrite the one that took over. No database
transaction stays open during the ERP calls, and recording the outcome writes only the
fields the handoff owns, so what intake or the clerk changed meanwhile is kept.
"""

import logging
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from functools import partial
from typing import Any, NoReturn

import httpx
from sqlalchemy import func, or_, select, update
from sqlalchemy.orm import Session

from order_desk import rules
from order_desk.connectors.base import ConnectorError, ErpAmbiguous, ErpRejected, ErpUnavailable
from order_desk.domain import ErpOrder, ErpOrderLine, ErpOrderRequest
from order_desk.service import drafting, erp_sync, intake, messaging
from order_desk.service.context import (
    HANDOFF_CLAIM_TIMEOUT,
    HANDOFF_DEADLINE,
    LOCKED_STATUSES,
    RECONCILE_EDIT,
    Ctx,
    check_version,
    claim_held,
    create_unresolved,
    get_row,
    handoff_block,
    load,
)
from order_desk.service.deps import Blocked, Deps, Invalid, UpstreamFailed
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
TOO_SLOW = (
    "Reading the ERP took too long, so the order was not sent. Retry the handoff when the ERP "
    "answers normally again."
)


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


def _sent(ctx: Ctx, request: ErpOrderRequest, last_message_pk: int) -> dict[str, Any]:
    """What a create call sends, as stored before it is sent (`RequestRow.sent_order`)."""
    return {
        "customer_id": request.customer_id,
        "lines": _snapshot(ctx, request),
        "total": str(request.total),
        "last_message_pk": last_message_pk,
    }


def _sent_from_approval(claim: "Claim") -> dict[str, Any] | None:
    """What was approved, in the form of `_sent`, for a request whose create call was made
    before `sent_order` was recorded. Never the current lines: they may have changed."""
    approved = claim.approved_snapshot
    if not approved:
        return None
    ctx = claim.ctx
    current = {line.id: line for line in ctx.order.lines}
    lines = []
    for was in approved["lines"]:
        product = ctx.catalog.get(was["sku"])
        line = current.get(was["line_id"])
        lines.append(
            {
                **was,
                "name": product.name if product else was["sku"],
                "substituted_from": line.substituted_from if line else None,
            }
        )
    return {
        "customer_id": approved["customer_id"],
        "lines": lines,
        "total": approved["total"],
        "last_message_pk": claim.last_message_pk,
    }


def _quantities(pairs) -> dict[str, Decimal]:
    found: dict[str, Decimal] = {}
    for sku, qty in pairs:
        found[sku] = found.get(sku, Decimal(0)) + Decimal(str(qty))
    return {sku: qty for sku, qty in found.items() if qty}


def _describe(quantities: dict[str, Decimal]) -> str:
    return ", ".join(f"{qty.normalize():f} x {sku}" for sku, qty in sorted(quantities.items()))


def adoption_mismatch(sent: dict[str, Any] | None, found: ErpOrder) -> str | None:
    """Why an order found by reference is not the one this request sent, or None.

    The lines (SKU and base quantity) are compared when the connector reports them. When it
    does not, the total is all there is to go on and must match whenever the ERP reports one.
    With matching lines a different total is the ERP's own pricing, handled as after a
    create (`total_differs`). A partly inserted order, or one created from terms other than
    those sent, is never adopted as the request's order."""
    if not sent:
        return (
            f"ERP order {found.number} carries this request's reference, but the order desk "
            "holds no record of what was sent"
        )
    lines = getattr(found, "lines", None)
    if lines is not None:
        want = _quantities((x["sku"], x["base_qty"]) for x in sent["lines"])
        have = _quantities((x.sku, x.base_qty) for x in lines)
        if want != have:
            return (
                f"ERP order {found.number} holds {_describe(have) or 'no lines'}, but "
                f"{_describe(want)} was sent (in base units)"
            )
        return None
    if total_differs(Decimal(sent["total"]), found.total):
        return (
            f"ERP order {found.number} has a total of {rules.round_half_up(found.total, CENT)}, "
            f"but {rules.round_half_up(Decimal(sent['total']), CENT)} was sent, and the ERP "
            "does not report the order's lines"
        )
    return None


@dataclass
class Claim:
    ctx: Ctx
    reference: str
    token: str  # written with the claim; the outcome is recorded only while it is still there
    claimed_at: datetime
    last_message_pk: int  # messages after this one arrived during the attempt
    create_unanswered_at: datetime | None  # an earlier create call whose outcome is unknown
    approved_snapshot: dict[str, Any] | None
    sent_order: dict[str, Any] | None  # what that earlier create call sent
    released: bool = False


class _LostClaim(Exception):
    """Another handoff took the claim over before the create call; nothing was sent."""


def _claim(deps: Deps, request_id: str, expected_version: int | None = None) -> Claim | None:
    """Check the gates, fix the reference and record the attempt. None when the request
    already has an ERP order number (nothing more happens, even while the ERP is paused)."""
    with deps.session() as session:
        row = get_row(session, request_id, lock=True)
        check_version(session, row, expected_version)
        if row.erp_order_number:
            return None
        if row.reconcile:
            raise Blocked(RECONCILE_EDIT.format(reason=row.reconcile))
        ctx = load(session, deps, row)
        # After a create call that went unanswered, the retry must look the order up
        # whatever happened to the request since (a customer message withdraws the
        # approval). Creating it again passes the gates again further on.
        if row.create_unanswered_at is None:
            reason = handoff_block(ctx, deps)
            if reason:
                raise Blocked(reason)
        if repo.is_paused(session, "erp"):
            raise Blocked(ERP_PAUSED)
        if claim_held(row, ctx.now):
            raise Blocked(RUNNING)
        token = secrets.token_hex(16)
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
                handoff_claim_token=token,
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
        return Claim(
            ctx,
            row.reference,
            token,
            ctx.now,
            last or 0,
            row.create_unanswered_at,
            row.approved_snapshot,
            row.sent_order,
        )


def _locked_row(session: Session, claim: Claim) -> tuple[RequestRow, bool]:
    """The request, locked, and whether this handoff still holds its claim."""
    row = get_row(session, claim.ctx.order.id, lock=True)
    return row, row.handoff_claim_token == claim.token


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
    review are cleared too. A draft postponed during the attempt runs now. A handoff that
    lost its claim records only an event."""
    claim.released = True
    with deps.session() as session:
        row, owned = _locked_row(session, claim)
        now = deps.clock()
        if not owned:
            repo.add_event(
                session,
                now,
                f"{label}. Not recorded: another handoff took this request over",
                row.id,
            )
            session.commit()
            return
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
        row.handoff_claim_token = None
        row.updated_at = now
        repo.add_event(session, now, label, row.id)
        redraft = row.drafting == "pending" and bool(row.lines) and not create_unresolved(row)
        session.commit()
    if redraft:
        deps.runner(partial(drafting.draft_in_background, deps, claim.ctx.order.id))


def _mark_sending(deps: Deps, claim: Claim, sent: dict[str, Any]) -> None:
    """Record, under the claim token, that a create call is about to be sent and what it
    sends. From here until the outcome is known the request is read-only. A handoff that
    lost its claim stops here, before sending anything."""
    with deps.session() as session:
        done = session.execute(
            update(RequestRow)
            .where(
                RequestRow.id == claim.ctx.order.id,
                RequestRow.handoff_claim_token == claim.token,
            )
            .values(create_unanswered_at=deps.clock(), sent_order=sent)
            .execution_options(synchronize_session=False)
        )
        if done.rowcount != 1:
            session.rollback()
            raise _LostClaim
        session.commit()


def _note(deps: Deps, request_id: str, label: str) -> None:
    with deps.session() as session:
        repo.add_event(session, deps.clock(), label, request_id)
        session.commit()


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


def handoff(deps: Deps, request_id: str, expected_version: int | None = None) -> None:
    """Create the ERP order once, then send the customer its number. With `expected_version`
    the handoff is refused when the request changed after the caller loaded it."""
    claim = _claim(deps, request_id, expected_version)
    if claim is None:
        return
    try:
        held = _attempt(deps, claim)
    except _LostClaim:
        claim.released = True
        _note(
            deps,
            request_id,
            "Handoff stopped before creating the order: another handoff took this request over",
        )
        raise Blocked(RUNNING) from None
    except Exception as exc:
        if not claim.released:
            # Whatever failed, the claim is released and the failure is in the history. A
            # create call that may have been sent stays unresolved (`create_unanswered_at`
            # was written before it), so the next attempt looks the order up first.
            log.exception("handoff of %s failed", request_id)
            _release(
                deps,
                claim,
                f"Handoff stopped by an unexpected error: {exc.__class__.__name__}: {exc}",
                status="error",
            )
        raise
    if held:
        return  # the clerk checks the order in the ERP, then sends the confirmation
    try:
        messaging.send_confirmation(deps, request_id)
    except Exception:
        # The order exists and is stored; the confirmation can be retried on its own.
        log.exception("confirmation of %s failed", request_id)


def _reconcile(deps: Deps, claim: Claim, reason: str) -> NoReturn:
    """Stop for a person: the ERP may hold an order that is not exactly the one approved,
    or several. Nothing is marked submitted and no confirmation is sent."""
    _release(
        deps,
        claim,
        f"Reconciliation with the ERP needed: {reason}",
        status="reconcile",
        reconcile=reason,
    )
    raise Blocked(RECONCILE_EDIT.format(reason=reason))


def _attempt(deps: Deps, claim: Claim) -> bool:
    """Adopt or create the order and record it. Returns whether the confirmation is held."""
    ctx, reference = claim.ctx, claim.reference
    create_sent = False
    sent: dict[str, Any] | None = None
    try:
        order = deps.erp.find_order(reference)
        if order is not None:
            sent = claim.sent_order or _sent_from_approval(claim)
            mismatch = adoption_mismatch(sent, order)
            if mismatch:
                _reconcile(deps, claim, mismatch)
            label = f"ERP already has order {order.number} for {reference}; adopted it"
            return _record_success(deps, claim, order, label, sent)
        ready_at = (
            claim.create_unanswered_at + _retry_wait(deps) if claim.create_unanswered_at else None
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
        # Past this point the ERP showed no order for the reference after the wait: an
        # earlier unanswered create is taken as not having happened.
        resolved = {"create_unanswered_at": None, "sent_order": None}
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
                **resolved,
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
                **resolved,
            )
            raise Blocked(f"{changed}. {REAPPROVE}")
        if deps.clock() - claim.claimed_at >= HANDOFF_DEADLINE:
            # The create call gets the rest of the claim; it must not start this late.
            _release(
                deps,
                claim,
                "Reading the ERP took too long; the order was not sent, retry the handoff",
                reading=reading,
                status="error",
            )
            raise UpstreamFailed(TOO_SLOW)
        request = erp_request(ctx, reference)
        sent = _sent(ctx, request, claim.last_message_pk)
        _mark_sending(deps, claim, sent)
        create_sent = True
        order = deps.erp.create_order(request)
    except ErpAmbiguous as exc:
        _reconcile(deps, claim, f"{exc}. Keep one and cancel the others in the ERP")
    except ErpUnavailable as exc:
        if create_sent and not _create_not_sent(exc):
            outcome = {"create_unanswered_at": deps.clock()}
        elif create_sent:  # not sent after all: what was unresolved before still is
            outcome = {
                "create_unanswered_at": claim.create_unanswered_at,
                "sent_order": claim.sent_order,
            }
        else:
            outcome = {}
        erp_sync.record_erp_problem(deps, exc)
        _release(
            deps,
            claim,
            f"ERP connection interrupted during handoff: {exc}",
            status="error",
            **outcome,
        )
        raise UpstreamFailed(INTERRUPTED) from exc
    except ErpRejected as exc:
        erp_sync.record_erp_problem(deps, exc)
        if create_sent:
            # Answered and refused: nothing was created (the connector cancels what a
            # partly accepted create left behind).
            _release(
                deps,
                claim,
                f"ERP rejected the order: {exc}",
                create_unanswered_at=None,
                sent_order=None,
            )
            raise UpstreamFailed(f"The ERP rejected the order: {exc}") from exc
        _release(deps, claim, f"ERP refused a request made before the order was sent: {exc}")
        raise UpstreamFailed(
            f"The ERP refused a request made before the order was sent, so nothing was sent: {exc}"
        ) from exc
    label = f"{order.number} created in the ERP"
    if claim.create_unanswered_at is not None:
        # An earlier create call went unanswered and was taken as not having happened. Ask
        # again, so an order it made after all is seen now rather than never.
        try:
            again = deps.erp.find_order(reference)
        except ErpAmbiguous as exc:
            _reconcile(deps, claim, f"{exc}. {order.number} was just created; cancel the extra one")
        except ConnectorError:
            label += ". The ERP could not be asked again for other orders with this reference"
        else:
            if again is not None and again.number != order.number:
                _reconcile(
                    deps,
                    claim,
                    f"The ERP holds order {again.number} for {reference} as well as "
                    f"{order.number}, just created; cancel the extra one",
                )
    return _record_success(deps, claim, order, label, sent)


def total_differs(approved: Decimal, erp_total: Decimal | None) -> bool:
    """Whether the ERP's own total is not the approved one. No reported total never differs."""
    return erp_total is not None and (
        rules.round_half_up(Decimal(erp_total), CENT)
        != rules.round_half_up(Decimal(approved), CENT)
    )


def _record_success(
    deps: Deps, claim: Claim, order: ErpOrder, label: str, sent: dict[str, Any]
) -> bool:
    """Store the created (or adopted) order as it was sent. Returns True when the customer
    confirmation is held back: the ERP's total differs from the approved total, or a
    handoff that outlived its claim reported a second order."""
    ctx = claim.ctx
    follow_up = None
    with deps.session() as session:
        row, owned = _locked_row(session, claim)
        now = deps.clock()
        if not owned:
            _record_late(session, row, claim, order, label, now)
            session.commit()
            return True
        row.erp_order_number = order.number
        row.status = "submitted"
        row.submitted_at = now
        row.submitted_total = Decimal(sent["total"])
        row.erp_total = order.total
        differs = total_differs(row.submitted_total, order.total)
        row.snapshot = sent["lines"]
        row.handoff_claimed_at = None
        row.handoff_claim_token = None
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
                f"the approved total was {rules.round_half_up(row.submitted_total, CENT)}. The "
                "confirmation was not sent: check the order in the ERP, then send it from "
                "this request",
                row.id,
            )
        erp_sync.note_erp_ok(session)
        # Messages that arrived after the create call was first sent were not in the order.
        since = min(claim.last_message_pk, sent.get("last_message_pk", claim.last_message_pk))
        late = list(
            session.scalars(
                select(MessageRow)
                .where(
                    MessageRow.request_id == row.id,
                    MessageRow.direction == "in",
                    MessageRow.pk > since,
                )
                .order_by(MessageRow.pk)
            )
        )
        if late:
            follow_up = intake.open_follow_up(session, deps, row, late)
        held = differs or bool(row.reconcile)
        session.commit()
    if follow_up:
        deps.runner(partial(drafting.draft_in_background, deps, follow_up))
    _reread_stock(deps, ctx.order.id, [x["sku"] for x in sent["lines"]])
    return held


def _record_late(
    session: Session, row: RequestRow, claim: Claim, order: ErpOrder, label: str, now: datetime
) -> None:
    """A handoff that lost its claim got an ERP order. It writes nothing the handoff that took
    over owns; if the numbers differ, the ERP may hold two orders and a person must look."""
    if row.erp_order_number == order.number:
        repo.add_event(
            session, now, f"{label}; already recorded by the handoff that took over", row.id
        )
        return
    recorded = f", while {row.erp_order_number} is recorded" if row.erp_order_number else ""
    reason = (
        f"A handoff that outlived its claim got ERP order {order.number} for "
        f"{claim.reference}{recorded}. The ERP may hold two orders: keep one and cancel the other"
    )
    row.reconcile = reason
    if row.status not in LOCKED_STATUSES:
        row.status = "reconcile"
    row.updated_at = now
    repo.add_event(session, now, f"Reconciliation with the ERP needed: {reason}", row.id)


def _reread_stock(deps: Deps, request_id: str, skus: list[str]) -> None:
    """The ERP owns stock: read it again after an order rather than subtracting here."""
    try:
        stock = erp_sync.own_orders_out(deps, deps.erp.get_stock(skus))
    except ConnectorError as exc:
        _note(deps, request_id, f"Stock could not be read again after the handoff: {exc}")
        return
    with deps.session() as session:
        repo.update_stock(session, stock, deps.clock())
        session.commit()


def resolve_reconciliation(
    deps: Deps, request_id: str, erp_order_number: str | None, expected_version: int | None = None
) -> None:
    """The clerk has checked the ERP. With a number: that order is this request's order, as
    it was sent; it is recorded and the confirmation waits for the clerk. Without: the ERP
    holds no live order for the request (any were cancelled there); the request is open
    again under a new reference and must be approved again."""
    with deps.session() as session:
        row = get_row(session, request_id, lock=True)
        now = deps.clock()
        check_version(session, row, expected_version)
        if not row.reconcile:
            raise Blocked("This request is not waiting for reconciliation with the ERP.")
        if claim_held(row, now):
            raise Blocked(RUNNING)
        number = (erp_order_number or "").strip()
        if erp_order_number is not None and not number:
            raise Invalid("Give the ERP order number, or choose that no valid ERP order exists.")
        if number:
            if row.erp_order_number and row.erp_order_number != number:
                repo.add_event(
                    session, now, f"Recorded ERP order changed from {row.erp_order_number}", row.id
                )
            sent = row.sent_order or {}
            row.erp_order_number = number
            row.status = "submitted"
            row.submitted_at = row.submitted_at or now
            if sent:
                row.snapshot = sent["lines"]
                row.submitted_total = Decimal(sent["total"])
            row.erp_total = None
            label = (
                f"Reconciled by the clerk: ERP order {number} is this request's order. Send the "
                "confirmation from this request"
            )
        else:
            if row.erp_order_number:
                raise Blocked(
                    f"ERP order {row.erp_order_number} is recorded for this request; give the "
                    "number of the order kept in the ERP."
                )
            row.reference = new_reference(row.id)
            row.status = "open"
            row.approved = False
            for line in row.lines:
                line.reviewed = False
            row.sent_order = None
            label = (
                "Reconciled by the clerk: the ERP holds no live order for this request. "
                f"Approve it again to create one under the new reference {row.reference}"
            )
        row.reconcile = ""
        row.create_unanswered_at = None
        row.updated_at = now
        repo.add_event(session, now, label, row.id)
        session.commit()
