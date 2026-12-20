"""Loads a request with everything the rules need, and asks the rules about it."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from order_desk import rules
from order_desk.actor import NON_PERSON_ACTORS
from order_desk.domain import Customer, Line, Order, Product
from order_desk.service.deps import Blocked, Deps, NotFound, StaleRequest
from order_desk.store import repo
from order_desk.store.mapping import to_order
from order_desk.store.tables import EventRow, RequestRow

READ_ONLY = "This request is read-only after handoff or linking."
LOCKED_STATUSES = ("submitted", "linked")
RUNNING_EDIT = "The ERP handoff of this request is running. Try again in a moment."
UNRESOLVED_EDIT = (
    "The ERP may already hold this order: the last create call went unanswered. Nothing on "
    "this request can change until a retry of the handoff finds the order or confirms there "
    "is none."
)
RECONCILE_EDIT = "This request waits for reconciliation with the ERP: {reason}"
# A handoff claim older than this is left over from a crashed attempt. It must be well above
# HANDOFF_DEADLINE plus the longest create call, so a live handoff never loses its claim; the
# claim token catches the rare one that does (a process paused for minutes).
HANDOFF_CLAIM_TIMEOUT = timedelta(minutes=15)
# A handoff that has used this much of its claim before the create call stops without
# sending it, leaving the rest of the claim for the create call itself.
HANDOFF_DEADLINE = timedelta(minutes=3)


@dataclass
class Ctx:
    row: RequestRow
    order: Order
    catalog: dict[str, Product]  # the order's products, candidates and their substitutes
    customer: Customer | None
    prices: dict[str, Decimal]  # the customer's prices; empty when the customer is unknown
    now: datetime

    @property
    def customer_ids(self) -> set[str]:
        return {self.customer.id} if self.customer else set()


def order_skus(order: Order) -> set[str]:
    skus = {x.sku for x in order.lines if x.sku}
    for line in order.lines:
        skus.update(line.candidates)
    return skus


def load(session: Session, deps: Deps, row: RequestRow) -> Ctx:
    order = to_order(row)
    catalog = repo.catalog_with_links(session, order_skus(order))
    customer = repo.customer(session, order.customer_id)
    prices = repo.prices(session, customer.id, catalog) if customer else {}
    return Ctx(row, order, catalog, customer, prices, deps.clock())


def reload_catalog(session: Session, ctx: Ctx) -> None:
    """Re-read products and prices after the order or the cached ERP data changed."""
    ctx.catalog = repo.catalog_with_links(session, order_skus(ctx.order))
    ctx.prices = repo.prices(session, ctx.customer.id, ctx.catalog) if ctx.customer else {}


def get_row(session: Session, request_id: str, *, lock: bool = False) -> RequestRow:
    row = repo.get_request(session, request_id, lock=lock)
    if row is None:
        raise NotFound(f"Request {request_id} not found")
    return row


def check_version(session: Session, row: RequestRow, expected: int | None) -> None:
    """Refuse a save made from an outdated view. Call it with the row locked, before any
    change. `expected` is the version the caller last saw; None skips the check, as for a
    caller that does not track versions."""
    if expected is None or expected == row.version:
        return
    actor = session.scalars(
        select(EventRow.actor).where(EventRow.request_id == row.id).order_by(EventRow.pk.desc())
    ).first()
    if actor and actor not in NON_PERSON_ACTORS:
        who = f"was changed by {actor}"
    else:
        who = "was updated automatically (a new message or a finished draft)"
    raise StaleRequest(
        f"This request {who} a moment ago. It has been reloaded; check it and try again."
    )


def claim_held(row: RequestRow, now: datetime) -> bool:
    """Whether a handoff of this request holds the claim and is talking to the ERP."""
    claimed = row.handoff_claimed_at
    return bool(claimed and now - claimed < HANDOFF_CLAIM_TIMEOUT)


def create_unresolved(row: RequestRow) -> bool:
    """Whether the ERP may hold an order for this request that the order desk has not
    recorded: a create call whose outcome is unknown, or an order waiting to be reconciled."""
    return row.create_unanswered_at is not None or bool(row.reconcile)


def claim_live(row: RequestRow, now: datetime) -> bool:
    """Whether the approved order may be turning into an ERP order right now: a handoff
    holds the claim, or a create call's outcome is not known yet. Intake and drafting treat
    both alike: a message is kept on the request and its draft waits, and the handoff opens
    a follow-up request for it if the order turns out to exist."""
    return claim_held(row, now) or create_unresolved(row)


def ensure_editable(row: RequestRow, now: datetime) -> None:
    """`now` is `deps.clock()`, so the claim timeout follows the same clock as the claim.

    While a create call's outcome is unknown, nothing that changes the order may run (edits,
    re-drafting, hold, linking, refreshing): if the ERP holds the order, the order desk must
    record exactly what was sent. Only a retry of the handoff resolves it."""
    if row.status in LOCKED_STATUSES:
        raise Blocked(READ_ONLY)
    if claim_held(row, now):
        raise Blocked(RUNNING_EDIT)
    if row.reconcile:
        raise Blocked(RECONCILE_EDIT.format(reason=row.reconcile))
    if row.create_unanswered_at is not None:
        raise Blocked(UNRESOLVED_EDIT)


def _gate_args(ctx: Ctx, deps: Deps) -> dict:
    return {
        "prices": ctx.prices,
        "max_qty": deps.max_qty,
        "stock_max_age": deps.stock_max_age,
    }


def issues(ctx: Ctx, deps: Deps) -> list[str]:
    """Everything that blocks approval, review prompts and missing prices included."""
    return rules.order_issues(
        ctx.order, ctx.catalog, ctx.customer_ids, ctx.now, **_gate_args(ctx, deps)
    )


def checks(ctx: Ctx, deps: Deps) -> list[str]:
    """The issues without the review prompts: what the clerk still has to resolve."""
    return rules.checks(ctx.order, ctx.catalog, ctx.customer_ids, ctx.now, **_gate_args(ctx, deps))


def handoff_block(ctx: Ctx, deps: Deps) -> str | None:
    return rules.handoff_block(
        ctx.order, ctx.catalog, ctx.customer_ids, ctx.now, **_gate_args(ctx, deps)
    )


def unit_prices(ctx: Ctx) -> dict[str, Decimal]:
    """Prices to show: the customer's, or list prices while the customer is unknown.

    List prices are for display only; an unknown customer blocks approval anyway.
    """
    if ctx.customer is not None:
        return ctx.prices
    return {sku: p.list_price for sku, p in ctx.catalog.items()}


def can_approve_reason(ctx: Ctx, deps: Deps) -> str | None:
    """Why approval is refused, or None. Approval needs no issues at all, reviews included."""
    found = issues(ctx, deps)
    return found[0] if found else None


def line_or_404(ctx: Ctx, line_id: str) -> Line:
    for line in ctx.order.lines:
        if line.id == line_id:
            return line
    raise NotFound(f"Line {line_id} not found on {ctx.order.id}")
