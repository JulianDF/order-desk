"""Loads the demo JSON into domain objects for the rules tests."""

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from order_desk.domain import Customer, Line, Order, Product
from order_desk.rules import price_with_factor

DEMO = Path(__file__).resolve().parents[2] / "demo"
NOW = datetime(2026, 12, 17, 10, 0, tzinfo=UTC)


def _load(name: str):
    return json.loads((DEMO / name).read_text(encoding="utf-8"))


@dataclass
class World:
    catalog: dict[str, Product]
    customers: dict[str, Customer]
    factors: dict[str, Decimal]
    raw_requests: dict[str, dict]
    now: datetime = NOW

    def prices(self, customer_id: str | None) -> dict[str, Decimal]:
        factor = self.factors.get(customer_id or "")
        return {sku: price_with_factor(p.list_price, factor) for sku, p in self.catalog.items()}

    def order(self, request_id: str) -> Order:
        raw = self.raw_requests[request_id]
        stale = raw["stale"]
        return Order(
            id=raw["id"],
            customer_id=raw["customer"],
            lines=[Line(**{**ln, "candidates": tuple(ln["candidates"])}) for ln in raw["lines"]],
            duplicate_of=raw["duplicate_of"],
            stock_checked_at=NOW - timedelta(hours=3) if stale else NOW,
        )

    def approve(self, order: Order) -> None:
        """Review every line (lines with issues stay unreviewed), then set approval directly."""
        from order_desk.rules import review_line

        for line in order.lines:
            review_line(order, line, self.catalog)
        order.approved = True


@pytest.fixture
def world() -> World:
    catalog = {
        p["sku"]: Product(
            sku=p["sku"],
            name=p["name"],
            category=p["category"],
            units=dict(p["units"]),
            stock=p["stock"],
            list_price=Decimal(p["list_price"]),
            fits=tuple(p["fits"]),
            substitutes=tuple(p["substitutes"]),
        )
        for p in _load("catalog.json")
    }
    customers, factors = {}, {}
    for c in _load("customers.json"):
        customers[c["id"]] = Customer(
            id=c["id"],
            name=c["name"],
            contact=c["contact"],
            phones=tuple(c["phones"]),
            emails=tuple(c["emails"]),
            delivery=c["delivery"],
        )
        factors[c["id"]] = Decimal(c["price_factor"])
    raw = {r["id"]: r for r in _load("requests.json")}
    return World(catalog, customers, factors, raw)
