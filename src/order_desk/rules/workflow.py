"""Review, invalidation, approval and handoff gates."""

from collections.abc import Collection, Mapping
from datetime import datetime, timedelta
from decimal import Decimal

from order_desk.domain import Line, Order, Product
from order_desk.rules.checks import (
    DEFAULT_MAX_LINE_QTY,
    DEFAULT_STOCK_MAX_AGE,
    line_issues,
    order_issues,
)

REOPEN_FIRST = "Reopen this request before submitting."
APPROVE_FIRST = "Approve the completed order first."


def review_line(
    order: Order,
    line: Line,
    catalog: Mapping[str, Product],
    *,
    max_qty: int = DEFAULT_MAX_LINE_QTY,
) -> bool:
    """Mark a line reviewed when it has no issues. Clears approval. Returns whether it worked."""
    if line_issues(order, line, catalog, max_qty=max_qty):
        return False
    line.reviewed = True
    order.approved = False
    return True


def invalidate(order: Order, line: Line | None = None) -> None:
    """Any change to an order clears approval and the review of the changed line (or all lines).

    An order in `error` returns to `open`.
    """
    order.approved = False
    for x in [line] if line is not None else order.lines:
        x.reviewed = False
    if order.status == "error":
        order.status = "open"


def can_approve(
    order: Order,
    catalog: Mapping[str, Product],
    customers: Collection[str],
    now: datetime,
    *,
    prices: Mapping[str, Decimal],
    max_qty: int = DEFAULT_MAX_LINE_QTY,
    stock_max_age: timedelta = DEFAULT_STOCK_MAX_AGE,
) -> bool:
    """Approval is allowed only when there are no issues, review prompts and missing prices
    included. This is the one approval gate; the service calls nothing else."""
    return not order_issues(
        order,
        catalog,
        customers,
        now,
        prices=prices,
        max_qty=max_qty,
        stock_max_age=stock_max_age,
    )


def handoff_block(
    order: Order,
    catalog: Mapping[str, Product],
    customers: Collection[str],
    now: datetime,
    *,
    prices: Mapping[str, Decimal],
    max_qty: int = DEFAULT_MAX_LINE_QTY,
    stock_max_age: timedelta = DEFAULT_STOCK_MAX_AGE,
) -> str | None:
    """The reason handoff must not proceed, or None when it may.

    The caller handles an order that already has an ERP order number before calling this.
    """
    if order.status in ("linked", "held"):
        return REOPEN_FIRST
    issues = order_issues(
        order,
        catalog,
        customers,
        now,
        prices=prices,
        max_qty=max_qty,
        stock_max_age=stock_max_age,
    )
    if issues:
        return issues[0]
    if not order.approved:
        return APPROVE_FIRST
    return None
