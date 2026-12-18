"""Conversion between table rows and the domain types the rules work on."""

from datetime import datetime

from order_desk.domain import Customer, Line, Order, Product
from order_desk.store.tables import CustomerRow, LineRow, ProductRow, RequestRow


def _qty(value: float | None) -> int | float | None:
    if value is None:
        return None
    return int(value) if float(value).is_integer() else value


def to_line(row: LineRow) -> Line:
    return Line(
        id=row.line_id,
        sku=row.sku,
        qty=_qty(row.qty),
        unit=row.unit,
        sku_confirmed=row.sku_confirmed,
        unit_confirmed=row.unit_confirmed,
        qty_confirmed=row.qty_confirmed,
        reviewed=row.reviewed,
        source=row.source,
        reason=row.reason,
        candidates=tuple(row.candidates or ()),
        for_line=row.for_line,
        substituted_from=row.substituted_from,
        clerk_choices=tuple(row.clerk_choices or ()),
    )


def to_order(row: RequestRow) -> Order:
    return Order(
        id=row.id,
        customer_id=row.customer_id,
        status=row.status,
        lines=[to_line(x) for x in row.lines],
        duplicate_of=row.duplicate_of,
        duplicate_resolved=row.duplicate_resolved,
        awaiting_reply=row.awaiting_reply,
        approved=row.approved,
        stock_checked_at=row.stock_checked_at,
        erp_order_number=row.erp_order_number,
    )


def write_order(row: RequestRow, order: Order, now: datetime) -> None:
    """Copy the rule-relevant state back onto the row. Lines are replaced as a whole."""
    row.customer_id = order.customer_id
    row.status = order.status
    row.duplicate_of = order.duplicate_of
    row.duplicate_resolved = order.duplicate_resolved
    row.awaiting_reply = order.awaiting_reply
    row.approved = order.approved
    row.stock_checked_at = order.stock_checked_at
    row.erp_order_number = order.erp_order_number
    row.updated_at = now
    old = {x.line_id: x for x in row.lines}
    new_rows = []
    for position, line in enumerate(order.lines):
        line_row = old.get(line.id) or LineRow(line_id=line.id)
        line_row.position = position
        line_row.sku = line.sku
        line_row.qty = None if line.qty is None else float(line.qty)
        line_row.unit = line.unit
        line_row.sku_confirmed = line.sku_confirmed
        line_row.unit_confirmed = line.unit_confirmed
        line_row.qty_confirmed = line.qty_confirmed
        line_row.reviewed = line.reviewed
        line_row.source = line.source
        line_row.reason = line.reason
        line_row.candidates = list(line.candidates)
        line_row.for_line = line.for_line
        line_row.substituted_from = line.substituted_from
        line_row.clerk_choices = list(line.clerk_choices)
        new_rows.append(line_row)
    row.lines = new_rows


def to_product(row: ProductRow) -> Product:
    return Product(
        sku=row.sku,
        name=row.name,
        category=row.category,
        units=dict(row.units),
        stock=row.stock,
        list_price=row.list_price,
        fits=tuple(row.fits or ()),
        substitutes=tuple(row.substitutes or ()),
    )


def write_product(row: ProductRow, product: Product, now: datetime) -> None:
    row.name = product.name
    row.category = product.category
    row.units = dict(product.units)
    row.stock = product.stock
    row.list_price = product.list_price
    row.fits = list(product.fits)
    row.substitutes = list(product.substitutes)
    row.read_at = now
    row.stock_read_at = now


def to_customer(row: CustomerRow) -> Customer:
    return Customer(
        id=row.id,
        name=row.name,
        contact=row.contact,
        phones=tuple(row.phones or ()),
        emails=tuple(row.emails or ()),
        delivery=row.delivery,
    )


def write_customer(row: CustomerRow, customer: Customer, now: datetime) -> None:
    row.name = customer.name
    row.contact = customer.contact
    row.phones = list(customer.phones)
    row.emails = list(customer.emails)
    row.delivery = customer.delivery
    row.read_at = now
