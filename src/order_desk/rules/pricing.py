"""Units, prices and totals. Pure functions; all money is Decimal rounded half-up.

Values from the ERP are checked before they are used: a unit size must be a whole number of
base units from 1 to `MAX_UNIT_SIZE`, and a price a finite amount above zero and at most
`MAX_UNIT_PRICE`. A line with an invalid value contributes nothing to a total, and the
checks in `rules.checks` block it, so it can never be approved or sent.
"""

from collections.abc import Mapping
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation, localcontext

from order_desk.domain import BASE_UNIT, Line, Order, Product

CENT = Decimal("0.01")
MILLI = Decimal("0.001")
MAX_UNIT_SIZE = 10**9  # base units in one selling unit
MAX_UNIT_PRICE = Decimal("1000000000")  # per base unit


def round_half_up(value: Decimal, step: Decimal) -> Decimal:
    """Round to `step`. Never raises on a large finite value; a value that is not finite
    (NaN or infinity) is returned unchanged, and the checks block it."""
    if not value.is_finite():
        return value
    with localcontext() as ctx:
        # Enough digits for the whole result, so quantize cannot overflow the context.
        exponent = step.as_tuple().exponent
        places = -exponent if isinstance(exponent, int) else 0
        ctx.prec = max(28, value.adjusted() + places + 2)
        return value.quantize(step, rounding=ROUND_HALF_UP)


def valid_unit_size(size: object) -> bool:
    """A unit size the rules accept: a whole number of base units from 1 to MAX_UNIT_SIZE."""
    if isinstance(size, bool):
        return False
    if isinstance(size, float):
        if not size.is_integer():
            return False
        size = int(size)
    return isinstance(size, int) and 1 <= size <= MAX_UNIT_SIZE


def valid_price(price: object) -> bool:
    """A price the rules accept: a finite amount above zero and at most MAX_UNIT_PRICE."""
    if isinstance(price, bool):
        return False
    try:
        value = price if isinstance(price, Decimal) else Decimal(str(price))
    except (InvalidOperation, ValueError, TypeError):
        return False
    return value.is_finite() and Decimal(0) < value <= MAX_UNIT_PRICE


def price_with_factor(list_price: Decimal, factor: Decimal | None) -> Decimal:
    """List price times a customer price factor, rounded half-up to 3 decimals.

    No factor (None) means no adjustment. A factor of zero, a negative factor or one that
    is not finite is an error in the price data, so it raises ValueError rather than being
    read as "no adjustment". The simulated ERP uses this to answer price requests; a real
    ERP supplies its own prices.
    """
    if factor is None:
        effective = Decimal("1")
    else:
        effective = Decimal(factor)
        if not effective.is_finite() or effective <= 0:
            raise ValueError("A customer price factor must be a number above zero")
    return round_half_up(list_price * effective, MILLI)


def base_units(product: Product | None, line: Line) -> int | float:
    """Base units (pieces) a line asks for. No product gives 0; a missing quantity gives 0.

    An unknown unit counts as one base unit per unit. It is not valid, and
    `line_issues` reports it, so such a line never reaches the ERP.
    """
    if product is None or line.qty is None:
        return 0
    total = line.qty * product.units.get(line.unit or BASE_UNIT, 1)
    if isinstance(total, float) and total.is_integer():
        return int(total)
    return total


def _priceable(product: Product, line: Line, prices: Mapping[str, Decimal]) -> bool:
    if product.sku not in prices or not valid_price(prices[product.sku]):
        return False
    size = product.units.get(line.unit or BASE_UNIT)
    return size is None or valid_unit_size(size)


def line_amount(product: Product | None, line: Line, prices: Mapping[str, Decimal]) -> Decimal:
    """Base units times the customer unit price, rounded half-up to 2 decimals.

    A line with no product, no price in `prices`, a price that is not valid or a unit size
    that is not valid contributes 0; the checks block such a line.
    """
    if product is None or not _priceable(product, line, prices):
        return Decimal("0.00")
    try:
        amount = Decimal(str(base_units(product, line))) * prices[product.sku]
    except InvalidOperation:
        return Decimal("0.00")
    if not amount.is_finite():
        return Decimal("0.00")
    return round_half_up(amount, CENT)


def order_total(
    order: Order, catalog: Mapping[str, Product], prices: Mapping[str, Decimal]
) -> Decimal:
    """Sum of the rounded line amounts. The sum itself is exact, so it is not rounded again."""
    total = Decimal("0.00")
    for line in order.lines:
        total += line_amount(catalog.get(line.sku or ""), line, prices)
    return total


def missing_prices(
    order: Order, catalog: Mapping[str, Product], prices: Mapping[str, Decimal]
) -> list[str]:
    """SKUs on the order that are in the catalog but have no price. Callers must resolve these."""
    skus = {ln.sku for ln in order.lines if ln.sku and ln.sku in catalog}
    return sorted(sku for sku in skus if sku not in prices)


def accessory_quantity(
    parent: Product,
    parent_qty: int | float | None,
    parent_unit: str | None,
    accessory: Product,
    unit: str | None = None,
) -> tuple[int, str] | None:
    """The quantity of an accessory that matches its parent line piece for piece.

    The parent line's base units are converted to the accessory's selling unit and rounded
    up to whole units: two cartons of 1,000 cups give four cartons of a 500-count lid.
    `unit` is the accessory unit the customer named; without one, the parent's unit is used
    when the accessory is sold in it. Returns (quantity, unit), or None when no proposal
    can be made (no parent quantity, a unit missing on either product, an invalid size).
    It is a proposal for the clerk to confirm, never a confirmed quantity.
    """
    if parent_qty is None or isinstance(parent_qty, bool) or not parent_unit:
        return None
    if isinstance(parent_qty, float):
        if not parent_qty.is_integer():
            return None
        parent_qty = int(parent_qty)
    if parent_qty < 1:
        return None
    parent_size = parent.units.get(parent_unit)
    target = unit if unit is not None else parent_unit
    accessory_size = accessory.units.get(target)
    if not valid_unit_size(parent_size) or not valid_unit_size(accessory_size):
        return None
    pieces = parent_qty * int(parent_size)  # type: ignore[arg-type]
    return -(-pieces // int(accessory_size)), target  # type: ignore[arg-type]  # round up
