"""Blocking checks for lines and orders. The reason strings go to the clerk and the API."""

from collections.abc import Collection, Mapping
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from order_desk.domain import Line, Order, Product
from order_desk.rules.pricing import base_units, missing_prices, valid_price, valid_unit_size

DEFAULT_MAX_LINE_QTY = 1000
DEFAULT_STOCK_MAX_AGE = timedelta(minutes=60)
# A stock time this far ahead of the clock is accepted as clock skew; further is not trusted.
STOCK_CLOCK_SKEW = timedelta(minutes=5)

NO_MATCH = "No supported catalog match"
CONFIRM_PRODUCT = "Confirm product"
CONFIRM_UNIT = "Confirm selling unit"
CONFIRM_QTY = "Confirm requested quantity"
DOES_NOT_FIT = "Does not fit the selected product"
IDENTIFY_CUSTOMER = "Identify the customer"
RESOLVE_DUPLICATE = "Resolve the possible duplicate"
REFRESH_STOCK = "Refresh the stock snapshot"
ADD_LINE = "Add an order line"
AWAITING_REPLY = "Waiting for customer clarification"
NO_PRICE = "No price for this customer"
INVALID_PRICE = "The ERP price for this customer is not valid"
INVALID_UNIT_SIZE = "The ERP unit size of this selling unit is not valid"
ON_HOLD = "Reopen this request before approving"
REVIEW_PREFIX = "Review line"


def quantity_message(max_qty: int) -> str:
    return f"Enter a whole quantity from 1 to {max_qty:,}"


def _valid_quantity(qty: int | float | None, max_qty: int) -> bool:
    if qty is None or isinstance(qty, bool):
        return False
    if isinstance(qty, float) and not qty.is_integer():
        return False
    return 1 <= qty <= max_qty


def demand_for_sku(order: Order, product: Product) -> int | float:
    """Base units asked for across every line of the order that uses this SKU."""
    return sum(base_units(product, x) for x in order.lines if x.sku == product.sku)


def _aware(value: datetime) -> datetime:
    """A time without a zone is taken as UTC, so naive and aware times can be compared."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


def is_stock_stale(order: Order, now: datetime, max_age: timedelta = DEFAULT_STOCK_MAX_AGE) -> bool:
    """Stock is out of date when it was never read, was read longer than `max_age` ago, or
    carries a time further in the future than STOCK_CLOCK_SKEW (a wrong clock or bad data
    would otherwise keep it fresh for ever)."""
    if order.stock_checked_at is None:
        return True
    age = _aware(now) - _aware(order.stock_checked_at)
    return age > max_age or age < -STOCK_CLOCK_SKEW


def line_issues(
    order: Order,
    line: Line,
    catalog: Mapping[str, Product],
    *,
    max_qty: int = DEFAULT_MAX_LINE_QTY,
) -> list[str]:
    """Reasons this line cannot be reviewed, in a fixed order."""
    product = catalog.get(line.sku or "")
    if product is None:
        return [NO_MATCH]
    issues: list[str] = []
    if not line.sku_confirmed:
        issues.append(CONFIRM_PRODUCT)
    if not _valid_quantity(line.qty, max_qty):
        issues.append(quantity_message(max_qty))
    if line.unit not in product.units or not line.unit_confirmed:
        issues.append(CONFIRM_UNIT)
    elif not valid_unit_size(product.units[line.unit]):
        issues.append(INVALID_UNIT_SIZE)
    if line.qty_confirmed is False:
        issues.append(CONFIRM_QTY)
    if line.for_line:
        target = next((x for x in order.lines if x.id == line.for_line), None)
        main = catalog.get(target.sku or "") if target else None
        if main is None or product.sku not in main.fits:
            issues.append(DOES_NOT_FIT)
    demand = demand_for_sku(order, product)
    if demand > product.stock:
        issues.append(f"Short by {demand - product.stock:,} pieces")
    return issues


def order_issues(
    order: Order,
    catalog: Mapping[str, Product],
    customers: Collection[str],
    now: datetime,
    *,
    prices: Mapping[str, Decimal],
    max_qty: int = DEFAULT_MAX_LINE_QTY,
    stock_max_age: timedelta = DEFAULT_STOCK_MAX_AGE,
) -> list[str]:
    """Everything that stops approval, in a fixed order. `customers` holds known ids and
    `prices` the customer's price per base unit by SKU. A line whose product has no price is
    never priced at zero: it blocks. That is asked only once the customer is known; until
    then "Identify the customer" blocks. A price from the ERP that is not a finite amount
    above zero blocks too. A request on hold, or waiting for the customer's answer to a
    clarification question, cannot be approved."""
    result: list[str] = []
    if order.status == "held":
        result.append(ON_HOLD)
    known = bool(order.customer_id) and order.customer_id in customers
    if not known:
        result.append(IDENTIFY_CUSTOMER)
    no_price = set(missing_prices(order, catalog, prices)) if known else set()
    if order.duplicate_of and not order.duplicate_resolved:
        result.append(RESOLVE_DUPLICATE)
    if is_stock_stale(order, now, stock_max_age):
        result.append(REFRESH_STOCK)
    if not order.lines:
        result.append(ADD_LINE)
    for i, line in enumerate(order.lines, start=1):
        result.extend(f"Line {i}: {x}" for x in line_issues(order, line, catalog, max_qty=max_qty))
        if line.sku in no_price:
            result.append(f"Line {i}: {NO_PRICE}")
        elif known and line.sku in prices and not valid_price(prices[line.sku]):
            result.append(f"Line {i}: {INVALID_PRICE}")
        if not line.reviewed:
            result.append(f"{REVIEW_PREFIX} {i}")
    if order.status == "waiting":
        # Set only by a clarification question; a plain reply to the customer does not block.
        result.append(AWAITING_REPLY)
    return result


def checks(
    order: Order,
    catalog: Mapping[str, Product],
    customers: Collection[str],
    now: datetime,
    *,
    prices: Mapping[str, Decimal],
    max_qty: int = DEFAULT_MAX_LINE_QTY,
    stock_max_age: timedelta = DEFAULT_STOCK_MAX_AGE,
) -> list[str]:
    """The issues the clerk has to fix: `order_issues` without the line review prompts."""
    return [
        x
        for x in order_issues(
            order,
            catalog,
            customers,
            now,
            prices=prices,
            max_qty=max_qty,
            stock_max_age=stock_max_age,
        )
        if not x.startswith(REVIEW_PREFIX)
    ]


def offered_substitutes(
    product: Product, line: Line, catalog: Mapping[str, Product], order: Order | None = None
) -> list[Product]:
    """Approved substitutes with enough stock for this line's quantity and unit, on top of
    what the order's other lines already ask of the same product.

    The list is a recommendation only. It takes effect when the clerk records that the
    customer agreed.
    """
    others = [x for x in order.lines if x is not line] if order is not None else []
    offered = []
    for sku in product.substitutes:
        sub = catalog.get(sku)
        if sub is None:
            continue
        demand = base_units(sub, line) + sum(base_units(sub, x) for x in others if x.sku == sku)
        if demand <= sub.stock:
            offered.append(sub)
    return offered
