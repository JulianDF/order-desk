"""In-memory fakes for the ERP, a channel and the extractor."""

from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal

from fastapi import APIRouter

from order_desk.connectors.base import (
    ChannelError,
    ErpRejected,
    ErpUnavailable,
    FoundLine,
    FoundOrder,
)
from order_desk.domain import Customer, ErpOrder, ErpOrderRequest, Product
from order_desk.extraction.base import Draft, DraftLine, ExtractionError, ExtractionInput
from order_desk.rules import price_with_factor


@dataclass
class FakeErp:
    products: dict[str, Product] = field(default_factory=dict)
    customers: dict[str, Customer] = field(default_factory=dict)
    factors: dict[str, Decimal] = field(default_factory=dict)
    orders: dict[str, ErpOrder] = field(default_factory=dict)  # by reference, with lines
    created: list[ErpOrderRequest] = field(default_factory=list)
    next_number: int = 5001
    unavailable: bool = False  # every call raises ErpUnavailable
    fail_before_create: int = 0  # this many create calls raise before creating
    raise_after_create: int = 0  # this many create calls create, then raise
    reject_with: str = ""  # create raises ErpRejected with this text
    no_price_for: set[str] = field(default_factory=set)
    # None: the ERP reports no total. Otherwise it reports the sent total plus this amount
    # (Decimal(0) is an ERP that keeps the total as sent).
    total_delta: Decimal | None = None
    # False: an ERP whose stock figure is stock on hand, which a new order does not lower.
    stock_drops_on_create: bool = True
    order_stock_lag: timedelta = timedelta(0)
    name: str = "fake"

    def _check(self) -> None:
        if self.unavailable:
            raise ErpUnavailable("fake ERP is down")

    def list_products(self) -> list[Product]:
        self._check()
        return [Product(**vars(p)) for p in self.products.values()]

    def get_stock(self, skus: list[str]) -> dict[str, int]:
        self._check()
        return {s: self.products[s].stock for s in skus if s in self.products}

    def list_customers(self) -> list[Customer]:
        self._check()
        return list(self.customers.values())

    def get_prices(self, customer_id: str, skus: list[str]) -> dict[str, Decimal]:
        self._check()
        factor = self.factors.get(customer_id)
        return {
            s: price_with_factor(self.products[s].list_price, factor)
            for s in skus
            if s in self.products and s not in self.no_price_for
        }

    def find_order(self, reference: str) -> ErpOrder | None:
        self._check()
        return self.orders.get(reference)

    def create_order(self, order: ErpOrderRequest) -> ErpOrder:
        self._check()
        if self.fail_before_create:
            self.fail_before_create -= 1
            raise ErpUnavailable("timeout before create")
        if self.reject_with:
            raise ErpRejected(self.reject_with)
        total = None if self.total_delta is None else order.total + self.total_delta
        created = FoundOrder(
            number=f"SO-{self.next_number}",
            reference=order.reference,
            total=total,
            lines=[FoundLine(x.sku, Decimal(x.base_qty)) for x in order.lines],
        )
        self.next_number += 1
        self.created.append(order)
        self.orders[order.reference] = created
        for line in order.lines if self.stock_drops_on_create else ():
            self.products[line.sku].stock -= line.base_qty
        if self.raise_after_create:
            self.raise_after_create -= 1
            raise ErpUnavailable("timeout after create")
        return created


class FakeChannel:
    def __init__(self, channel: str, fail: bool = False) -> None:
        self.channel = channel
        self.fail = fail
        self.sent: list[tuple[str, str, str]] = []

    def router(self, ingest) -> APIRouter:
        return APIRouter()

    def send(self, recipient: str, text: str, thread: str = "") -> str:
        if self.fail:
            raise ChannelError("channel down")
        self.sent.append((recipient, text, thread))
        return f"{self.channel}-out-{len(self.sent)}"


class FakeExtractor:
    """Returns the draft registered for a message text, or raises ExtractionError."""

    name = "fake"

    def __init__(self, drafts: dict[str, Draft] | None = None) -> None:
        self.drafts = drafts or {}
        self.inputs: list[ExtractionInput] = []

    def draft(self, data: ExtractionInput) -> Draft:
        self.inputs.append(data)
        for message in reversed(data.messages):
            if message.direction == "in" and message.text in self.drafts:
                return self.drafts[message.text]
        raise ExtractionError("no draft for this text")


def line(sku, qty, unit="carton", certain=True, **kw) -> DraftLine:
    return DraftLine(
        source=kw.pop("source", sku or ""),
        sku=sku,
        qty=qty,
        unit=unit,
        sku_certain=certain,
        qty_certain=certain,
        unit_certain=certain,
        **kw,
    )
