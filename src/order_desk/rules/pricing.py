"""Units, prices and totals. Pure functions; all money is Decimal rounded half-up."""

from collections.abc import Mapping
from decimal import ROUND_HALF_UP, Decimal

from order_desk.domain import BASE_UNIT, Line, Order, Product

CENT = Decimal("0.01")
MILLI = Decimal("0.001")


def round_half_up(value: Decimal, step: Decimal) -> Decimal:
    return value.quantize(step, rounding=ROUND_HALF_UP)


def price_with_factor(list_price: Decimal, factor: Decimal | None) -> Decimal:
    """List price times a customer price factor, rounded half-up to 3 decimals.

    A missing or zero factor means no adjustment (factor 1). The simulated ERP
    uses this to answer price requests; a real ERP supplies its own prices.
    """
    effective = factor if factor else Decimal("1")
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


def line_amount(product: Product | None, line: Line, prices: Mapping[str, Decimal]) -> Decimal:
    """Base units times the customer unit price, rounded half-up to 2 decimals.

    A line with no product, or no price in `prices`, contributes 0.
    """
    if product is None or product.sku not in prices:
        return Decimal("0.00")
    amount = Decimal(str(base_units(product, line))) * prices[product.sku]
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
