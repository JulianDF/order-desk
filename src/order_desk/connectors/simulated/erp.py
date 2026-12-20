"""A simulated ERP for demo mode. It keeps its own stock and orders in the database, so
they survive restarts, and it behaves like a real ERP where it matters to the order desk:
it owns stock, numbers its own orders, prices per customer, can be found by reference, and
can be told to fail once before creating an order.

Like Priority, it does not refuse a second order with the same reference; the order desk
must look first.
"""

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import JSON, Engine, Integer, String, select
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

from order_desk.connectors.base import (
    ErpAmbiguous,
    ErpRejected,
    ErpUnavailable,
    FoundLine,
    FoundOrder,
)
from order_desk.domain import Customer, ErpOrder, ErpOrderRequest, Product
from order_desk.rules import price_with_factor
from order_desk.store.types import DecimalText, UtcDateTime

FIRST_ORDER_NUMBER = 2084
ORDER_PREFIX = "SO-"


class SimBase(DeclarativeBase):
    """The simulated ERP's own tables, kept apart from the order desk's metadata so they are
    created only in demo mode."""


class SimProduct(SimBase):
    __tablename__ = "sim_products"

    sku: Mapped[str] = mapped_column(String(100), primary_key=True)
    data: Mapped[dict[str, Any]] = mapped_column(JSON)  # everything but stock
    stock: Mapped[int] = mapped_column(Integer)


class SimCustomer(SimBase):
    __tablename__ = "sim_customers"

    id: Mapped[str] = mapped_column(String(100), primary_key=True)
    data: Mapped[dict[str, Any]] = mapped_column(JSON)
    price_factor: Mapped[Decimal] = mapped_column(DecimalText)


class SimOrder(SimBase):
    __tablename__ = "sim_orders"

    number: Mapped[str] = mapped_column(String(40), primary_key=True)
    reference: Mapped[str] = mapped_column(String(100), index=True)
    customer_id: Mapped[str] = mapped_column(String(100))
    total: Mapped[Decimal] = mapped_column(DecimalText)
    lines: Mapped[list[dict[str, Any]]] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime)


class SimState(SimBase):
    """`next_order` and the request ids armed to fail once (`fail_once:<request id>`)."""

    __tablename__ = "sim_state"

    key: Mapped[str] = mapped_column(String(200), primary_key=True)
    value: Mapped[int] = mapped_column(Integer)


def _product(row: SimProduct) -> Product:
    d = row.data
    return Product(
        sku=row.sku,
        name=d["name"],
        category=d.get("category", ""),
        units={k: int(v) for k, v in d["units"].items()},
        stock=row.stock,
        list_price=Decimal(d["list_price"]),
        fits=tuple(d.get("fits", ())),
        substitutes=tuple(d.get("substitutes", ())),
    )


class SimulatedErp:
    name = "simulated"

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._sessions = session_factory

    # -- demo setup ------------------------------------------------------------------------

    @staticmethod
    def create_tables(engine: Engine) -> None:
        SimBase.metadata.create_all(engine)

    @staticmethod
    def drop_tables(engine: Engine) -> None:
        SimBase.metadata.drop_all(engine)

    def seed(self, catalog: list[dict[str, Any]], customers: list[dict[str, Any]]) -> None:
        """Load the demo catalog and customers. Existing simulated data is kept."""
        with self._sessions() as s:
            if s.scalars(select(SimProduct.sku)).first() is not None:
                return
            for p in catalog:
                data = {k: v for k, v in p.items() if k not in ("sku", "stock")}
                s.add(SimProduct(sku=p["sku"], data=data, stock=int(p["stock"])))
            for c in customers:
                data = {k: v for k, v in c.items() if k not in ("id", "price_factor")}
                s.add(SimCustomer(id=c["id"], data=data, price_factor=Decimal(c["price_factor"])))
            s.add(SimState(key="next_order", value=FIRST_ORDER_NUMBER))
            s.commit()

    def fail_once(self, request_id: str) -> None:
        """The next create_order for this request's reference fails before creating."""
        with self._sessions() as s:
            s.merge(SimState(key=f"fail_once:{request_id}", value=1))
            s.commit()

    # -- ErpConnector ----------------------------------------------------------------------

    def list_products(self) -> list[Product]:
        with self._sessions() as s:
            return [_product(r) for r in s.scalars(select(SimProduct).order_by(SimProduct.sku))]

    def get_stock(self, skus: list[str]) -> dict[str, int]:
        with self._sessions() as s:
            rows = s.scalars(select(SimProduct).where(SimProduct.sku.in_(skus)))
            return {r.sku: r.stock for r in rows}

    def list_customers(self) -> list[Customer]:
        with self._sessions() as s:
            out = []
            for r in s.scalars(select(SimCustomer).order_by(SimCustomer.id)):
                d = r.data
                out.append(
                    Customer(
                        id=r.id,
                        name=d["name"],
                        contact=d.get("contact", ""),
                        phones=tuple(d.get("phones", ())),
                        emails=tuple(d.get("emails", ())),
                        delivery=d.get("delivery", ""),
                    )
                )
            return out

    def get_prices(self, customer_id: str, skus: list[str]) -> dict[str, Decimal]:
        with self._sessions() as s:
            customer = s.get(SimCustomer, customer_id)
            if customer is None:
                raise ErpRejected(f"Unknown customer {customer_id}")
            rows = s.scalars(select(SimProduct).where(SimProduct.sku.in_(skus)))
            return {
                r.sku: price_with_factor(Decimal(r.data["list_price"]), customer.price_factor)
                for r in rows
            }

    def find_order(self, reference: str) -> FoundOrder | None:
        with self._sessions() as s:
            rows = list(
                s.scalars(
                    select(SimOrder)
                    .where(SimOrder.reference == reference)
                    .order_by(SimOrder.number)
                )
            )
        if len(rows) > 1:
            raise ErpAmbiguous(reference, [r.number for r in rows])
        if not rows:
            return None
        row = rows[0]
        return FoundOrder(
            number=row.number,
            reference=row.reference,
            total=Decimal(row.total),
            lines=[FoundLine(x["sku"], Decimal(x["base_qty"])) for x in row.lines],
        )

    def create_order(self, order: ErpOrderRequest) -> ErpOrder:
        with self._sessions() as s:
            # The order desk reference is "<request id>-<suffix>".
            armed = s.get(SimState, f"fail_once:{order.reference.rsplit('-', 1)[0]}")
            if armed is not None:
                s.delete(armed)
                s.commit()
                raise ErpUnavailable("Simulated ERP interruption before the order was created")
            if s.get(SimCustomer, order.customer_id) is None:
                raise ErpRejected(f"Unknown customer {order.customer_id}")
            stock = {r.sku: r for r in s.scalars(select(SimProduct))}
            for line in order.lines:
                row = stock.get(line.sku)
                if row is None:
                    raise ErpRejected(f"Unknown item {line.sku}")
                if row.stock < line.base_qty:
                    raise ErpRejected(f"Not enough stock for {line.sku}")
            for line in order.lines:
                stock[line.sku].stock -= line.base_qty
            counter = s.get(SimState, "next_order")
            number = f"{ORDER_PREFIX}{counter.value}"
            counter.value += 1
            s.add(
                SimOrder(
                    number=number,
                    reference=order.reference,
                    customer_id=order.customer_id,
                    total=order.total,
                    lines=[
                        {"sku": x.sku, "qty": x.qty, "unit": x.unit, "base_qty": x.base_qty}
                        for x in order.lines
                    ],
                    created_at=datetime.now(UTC),
                )
            )
            s.commit()
            return ErpOrder(number=number, reference=order.reference, total=order.total)
