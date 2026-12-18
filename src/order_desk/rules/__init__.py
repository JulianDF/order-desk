"""Business rules as pure functions over the domain types. No I/O; the clock is passed in."""

from order_desk.rules.checks import (
    DEFAULT_MAX_LINE_QTY,
    DEFAULT_STOCK_MAX_AGE,
    NO_PRICE,
    checks,
    demand_for_sku,
    is_stock_stale,
    line_issues,
    offered_substitutes,
    order_issues,
)
from order_desk.rules.pricing import (
    base_units,
    line_amount,
    missing_prices,
    order_total,
    price_with_factor,
    round_half_up,
)
from order_desk.rules.workflow import (
    APPROVE_FIRST,
    REOPEN_FIRST,
    can_approve,
    handoff_block,
    invalidate,
    review_line,
)

__all__ = [
    "APPROVE_FIRST",
    "DEFAULT_MAX_LINE_QTY",
    "DEFAULT_STOCK_MAX_AGE",
    "NO_PRICE",
    "REOPEN_FIRST",
    "base_units",
    "can_approve",
    "checks",
    "demand_for_sku",
    "handoff_block",
    "invalidate",
    "is_stock_stale",
    "line_amount",
    "line_issues",
    "missing_prices",
    "offered_substitutes",
    "order_issues",
    "order_total",
    "price_with_factor",
    "review_line",
    "round_half_up",
]
