"""Fixtures for service tests: a fake ERP loaded with the demo catalog, and the demo app."""

import json
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from fakes import FakeChannel, FakeErp
from order_desk.app import create_app
from order_desk.config import Settings
from order_desk.db import create_tables, make_engine, make_session_factory
from order_desk.domain import Customer, Product
from order_desk.service import erp_sync
from order_desk.service.deps import Deps, run_now

DEMO = Path(__file__).resolve().parents[2] / "demo"


def _load(name: str):
    return json.loads((DEMO / name).read_text(encoding="utf-8"))


def demo_erp() -> FakeErp:
    products = {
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
    return FakeErp(products=products, customers=customers, factors=factors)


@pytest.fixture
def erp() -> FakeErp:
    return demo_erp()


@pytest.fixture
def channels() -> dict[str, FakeChannel]:
    return {c: FakeChannel(c) for c in ("whatsapp", "email", "web")}


@pytest.fixture
def make_deps(tmp_path, erp, channels):
    def build(extractor=None) -> Deps:
        settings = Settings(_env_file=None, data_dir=str(tmp_path))
        engine = make_engine(settings)
        create_tables(engine)
        deps = Deps(
            engine=engine,
            session_factory=make_session_factory(engine),
            erp=erp,
            erp_name="fake",
            channels=channels,
            extractor=extractor,
            runner=run_now,
        )
        erp_sync.sync_catalog(deps)
        return deps

    return build


@dataclass
class DemoEnv:
    deps: Deps
    demo: object
    client: TestClient

    def stock(self, sku: str) -> int:
        return self.demo.erp.get_stock([sku])[sku]


@pytest.fixture
def demo_env(tmp_path):
    app = create_app(Settings(_env_file=None, data_dir=str(tmp_path)), runner=run_now)
    with TestClient(app) as client:
        client.post("/login", json={"username": "admin", "password": "admin"})
        yield DemoEnv(app.state.deps, app.state.demo, client)
