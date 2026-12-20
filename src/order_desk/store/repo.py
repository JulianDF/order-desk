"""Queries the service layer needs. Every function takes an open session and does not commit."""

from collections.abc import Iterable
from datetime import datetime
from decimal import Decimal

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

import order_desk.store.versioning  # noqa: F401  (raises requests.version on every change)
from order_desk.actor import current_actor
from order_desk.contacts import contact_keys
from order_desk.domain import Customer, Product
from order_desk.store.mapping import to_customer, to_product, write_customer, write_product
from order_desk.store.tables import (
    ConnectionRow,
    CounterRow,
    CustomerContactRow,
    CustomerRow,
    EventRow,
    PriceRow,
    ProductRow,
    RequestRow,
)

CONNECTION_NAMES = ("whatsapp", "email", "web", "erp")


def get_request(session: Session, request_id: str, *, lock: bool = False) -> RequestRow | None:
    stmt = select(RequestRow).where(RequestRow.id == request_id)
    if lock:
        stmt = stmt.with_for_update()
    return session.scalars(stmt).first()


def add_event(
    session: Session,
    now: datetime,
    label: str,
    request_id: str | None = None,
    actor: str | None = None,
) -> None:
    """Record an event under `actor`, by default whoever is acting now (see actor.py)."""
    session.add(
        EventRow(request_id=request_id, at=now, label=label, actor=actor or current_actor())
    )


def products(session: Session, skus: Iterable[str]) -> dict[str, Product]:
    wanted = {s for s in skus if s}
    if not wanted:
        return {}
    rows = session.scalars(select(ProductRow).where(ProductRow.sku.in_(wanted)))
    return {r.sku: to_product(r) for r in rows}


def catalog_with_links(session: Session, skus: Iterable[str]) -> dict[str, Product]:
    """Products for these SKUs plus their approved substitutes, enough for every rule."""
    found = products(session, skus)
    linked = {s for p in found.values() for s in p.substitutes} - set(found)
    found.update(products(session, linked))
    return found


def all_products(session: Session) -> list[ProductRow]:
    return list(session.scalars(select(ProductRow).order_by(ProductRow.category, ProductRow.sku)))


def replace_catalog(session: Session, items: list[Product], now: datetime) -> None:
    """Mirror the ERP's catalog: update known SKUs, add new ones, drop ones it no longer has."""
    existing = {r.sku: r for r in session.scalars(select(ProductRow))}
    for product in items:
        row = existing.pop(product.sku, None) or ProductRow(sku=product.sku)
        write_product(row, product, now)
        session.add(row)
    for row in existing.values():
        session.delete(row)


def replace_customers(session: Session, items: list[Customer], now: datetime) -> None:
    """Mirror the ERP's customers, and rebuild the contact index used to recognise senders."""
    existing = {r.id: r for r in session.scalars(select(CustomerRow))}
    for customer in items:
        row = existing.pop(customer.id, None) or CustomerRow(id=customer.id)
        write_customer(row, customer, now)
        session.add(row)
    for row in existing.values():
        session.delete(row)
    session.execute(delete(CustomerContactRow))
    session.flush()  # the customers exist before their contacts refer to them
    for customer in items:
        for kind, value in sorted(contact_keys(customer.phones, customer.emails)):
            session.add(CustomerContactRow(customer_id=customer.id, kind=kind, value=value))


def update_stock(session: Session, stock: dict[str, int], now: datetime) -> None:
    for row in session.scalars(select(ProductRow).where(ProductRow.sku.in_(set(stock)))):
        row.stock = stock[row.sku]
        row.stock_read_at = now


def customer(session: Session, customer_id: str | None) -> Customer | None:
    row = session.get(CustomerRow, customer_id) if customer_id else None
    return to_customer(row) if row else None


def all_customers(session: Session) -> list[Customer]:
    return [to_customer(r) for r in session.scalars(select(CustomerRow).order_by(CustomerRow.name))]


def prices(session: Session, customer_id: str, skus: Iterable[str]) -> dict[str, Decimal]:
    wanted = {s for s in skus if s}
    if not wanted:
        return {}
    rows = session.scalars(
        select(PriceRow).where(PriceRow.customer_id == customer_id, PriceRow.sku.in_(wanted))
    )
    return {r.sku: r.unit_price for r in rows}


def store_prices(
    session: Session,
    customer_id: str,
    skus: Iterable[str],
    found: dict[str, Decimal],
    now: datetime,
) -> None:
    """Record the ERP's answer. A SKU it left out has no price and its old price is dropped."""
    for sku in {s for s in skus if s}:
        row = session.get(PriceRow, (customer_id, sku))
        if sku in found:
            if row is None:
                row = PriceRow(customer_id=customer_id, sku=sku)
                session.add(row)
            row.unit_price = found[sku]
            row.read_at = now
        elif row is not None:
            session.delete(row)


def connection(session: Session, name: str) -> ConnectionRow:
    row = session.get(ConnectionRow, name)
    if row is None:
        row = ConnectionRow(name=name, paused=False, last_error="")
        session.add(row)
    return row


def is_paused(session: Session, name: str) -> bool:
    row = session.get(ConnectionRow, name)
    return bool(row and row.paused)


def next_number(session: Session, name: str, start: int) -> int:
    """Take the next value of a running number. The row lock serialises concurrent callers.

    A missing row is inserted with ON CONFLICT DO NOTHING, so two first callers do not collide
    on the primary key; both then lock the one row that exists."""
    if session.get(CounterRow, name) is None:
        insert = sqlite_insert if session.get_bind().dialect.name == "sqlite" else pg_insert
        session.execute(insert(CounterRow).values(name=name, value=start).on_conflict_do_nothing())
    row = session.scalars(
        select(CounterRow)
        .where(CounterRow.name == name)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).one()
    value = row.value
    row.value = value + 1
    session.flush()
    return value


def raise_counter(session: Session, name: str, at_least: int) -> None:
    """Make sure the next value of a running number is at least `at_least`."""
    row = session.get(CounterRow, name)
    if row is None:
        session.add(CounterRow(name=name, value=at_least))
    elif row.value < at_least:
        row.value = at_least
