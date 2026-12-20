"""Outside demo mode: signed webhooks, demo isolation, ERP wiring and startup refusals."""

import builtins
import hashlib
import hmac
import json
import pathlib
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import inspect

from fakes import FakeErp, FakeExtractor, line
from order_desk.app import create_app
from order_desk.auth import ConfigError
from order_desk.config import Settings
from order_desk.connectors.factory import Connectors, make_channels, make_erp
from order_desk.connectors.priority import PriorityConnector
from order_desk.domain import Customer, Product
from order_desk.extraction.base import Draft
from order_desk.service.deps import run_now

DEMO_DIR = Path(__file__).resolve().parents[2] / "demo"
SECRET = "form-secret"
TEXT = "Two cartons of item A please"
BASE = {"admin_password": "s3cret-pass-long", "secret_key": "k" * 32}


def settings(tmp_path, **kw) -> Settings:
    return Settings(_env_file=None, data_dir=str(tmp_path), **{**BASE, **kw})


def _erp() -> FakeErp:
    item = Product(
        sku="A-1", name="Item A", units={"carton": 10, "piece": 1}, stock=100, list_price=Decimal(1)
    )
    return FakeErp(
        products={"A-1": item},
        customers={"c1": Customer(id="c1", name="Account one", emails=("buyer@shop.example",))},
    )


def _app(tmp_path, **kw):
    # The test signs the body alone; timestamped signatures are covered with the connector.
    kw = {"webform_require_timestamp": False, **kw}
    s = settings(tmp_path, erp_provider="priority", webform_secret=SECRET, **kw)
    channels = make_channels(s)
    connectors = Connectors(
        erp=_erp(),
        erp_name="fake",
        channels=channels,
        extractor=FakeExtractor({TEXT: Draft([line("A-1", 2)])}),
        webhooks=channels,
    )
    return create_app(s, connectors=connectors, runner=run_now)


def _login(client):
    assert (
        client.post(
            "/login", json={"username": "admin", "password": BASE["admin_password"]}
        ).status_code
        == 200
    )


def test_signed_webhook_becomes_a_drafted_request(tmp_path):
    body = json.dumps({"name": "Buyer", "email": "buyer@shop.example", "message": TEXT}).encode()
    signature = "sha256=" + hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()
    with TestClient(_app(tmp_path)) as client:
        unsigned = client.post("/webhooks/web", content=body)
        assert unsigned.status_code == 401
        _login(client)
        assert client.get("/api/requests").json()["items"] == []
        ok = client.post("/webhooks/web", content=body, headers={"X-Signature-256": signature})
        assert ok.status_code == 200
        items = client.get("/api/requests").json()["items"]
        assert [x["id"] for x in items] == ["R-1001"]
        d = client.get("/api/requests/R-1001").json()
        # The form's details are typed by the visitor: only a suggestion until confirmed.
        assert d["customer"] is None and d["suggested_customer"]["id"] == "c1"
        assert "Identify the customer" in d["checks"]
        d = client.post("/api/requests/R-1001/customer", json={"customer_id": "c1"}).json()
        assert d["customer"]["id"] == "c1"
        assert d["drafting"] == "drafted"
        assert d["lines"][0]["sku"] == "A-1" and d["lines"][0]["amount"] == "20.00"
        # A redelivery of the same body is ignored.
        client.post("/webhooks/web", content=body, headers={"X-Signature-256": signature})
        assert len(client.get("/api/requests").json()["items"]) == 1


def test_demo_code_and_data_are_not_reachable_outside_demo_mode(tmp_path, monkeypatch):
    touched = []
    real_read_text, real_open = pathlib.Path.read_text, builtins.open

    def watch(path):
        if str(DEMO_DIR) in str(Path(path).resolve()):
            touched.append(str(path))

    def read_text(self, *a, **k):
        watch(self)
        return real_read_text(self, *a, **k)

    def open_(file, *a, **k):
        if isinstance(file, (str, Path)):
            watch(file)
        return real_open(file, *a, **k)

    monkeypatch.setattr(pathlib.Path, "read_text", read_text)
    monkeypatch.setattr(builtins, "open", open_)
    app = _app(tmp_path)
    with TestClient(app) as client:
        _login(client)
        for path in ("/api/demo/reset", "/api/demo/arrival", "/api/demo/requests/R-1/check-reply"):
            assert client.post(path).status_code == 404
        assert client.get("/api/app").json()["demo_mode"] is False
        tables = inspect(app.state.engine).get_table_names()
    assert not [t for t in tables if t.startswith("sim_")]
    assert touched == []


def test_refuses_to_start_without_an_erp_outside_demo_mode(tmp_path):
    with pytest.raises(ConfigError, match="ERP_PROVIDER must be set"):
        create_app(settings(tmp_path, webform_secret=SECRET))


def test_refuses_unknown_erp(tmp_path):
    with pytest.raises(ConfigError, match="Unknown ERP_PROVIDER"):
        create_app(settings(tmp_path, erp_provider="nonesuch"))


def test_priority_needs_base_url_and_credentials(tmp_path):
    with pytest.raises(ConfigError, match="PRIORITY_BASE_URL"):
        create_app(settings(tmp_path, erp_provider="priority", priority_token="t"))
    with pytest.raises(ConfigError, match="PRIORITY_TOKEN, or PRIORITY_USERNAME"):
        create_app(
            settings(tmp_path, erp_provider="priority", priority_base_url="https://erp.test/odata")
        )
    with pytest.raises(ConfigError, match="PRIORITY_TOKEN, or PRIORITY_USERNAME"):
        create_app(
            settings(
                tmp_path,
                erp_provider="priority",
                priority_base_url="https://erp.test/odata",
                priority_username="u",
            )
        )


def test_priority_is_wired_from_settings_without_calling_it(tmp_path):
    s = settings(
        tmp_path,
        erp_provider="priority",
        priority_base_url="https://erp.test/odata/Priority/tabula.ini/demo",
        priority_token="t",
        priority_warehouses="Main, Second",
        priority_currency="ILS",
    )
    assert isinstance(make_erp(s), PriorityConnector)
    app = create_app(s)  # builds without contacting the ERP; startup sync would fail soft
    assert app.state.deps.erp_name == "priority"


def test_partial_whatsapp_settings_are_refused(tmp_path):
    with pytest.raises(ConfigError, match="WhatsApp needs all"):
        make_channels(settings(tmp_path, whatsapp_verify_token="v"))


def test_long_request_prefix_is_refused(tmp_path):
    with pytest.raises(ConfigError, match="REQUEST_ID_PREFIX"):
        create_app(
            settings(tmp_path, erp_provider="priority", request_id_prefix="TOOLONGPREFIX-"),
            connectors=Connectors(erp=_erp(), erp_name="fake"),
        )


def test_missing_model_is_allowed(tmp_path):
    with TestClient(_app(tmp_path)) as client:
        _login(client)
        assert client.get("/api/app").json()["model_configured"] is True
    s = settings(tmp_path, erp_provider="priority")
    app = create_app(s, connectors=Connectors(erp=_erp(), erp_name="fake"), runner=run_now)
    assert app.state.deps.extractor is None


def test_startup_sync_fails_soft(tmp_path):
    erp = _erp()
    erp.unavailable = True
    s = settings(tmp_path, erp_provider="priority")
    app = create_app(s, connectors=Connectors(erp=erp, erp_name="fake"), runner=run_now)
    with TestClient(app) as client:
        _login(client)
        conn = next(c for c in client.get("/api/connections").json() if c["name"] == "erp")
        assert "down" in conn["problem"]
        assert client.post("/api/catalog/sync").status_code == 502
        erp.unavailable = False
        assert client.post("/api/catalog/sync").json()["total"] == 1


def test_priority_options_are_mapped_from_settings(tmp_path):
    from datetime import timedelta
    from zoneinfo import ZoneInfo

    erp = make_erp(
        settings(
            tmp_path,
            erp_provider="priority",
            priority_base_url="https://erp.test/odata/Priority/tabula.ini/demo",
            priority_token="t",
            priority_order_stock_lag_hours=48,
            priority_timezone="Asia/Jerusalem",
            priority_stock_key="WARHSNAME, LOCNAME",
        )
    )
    assert erp.order_stock_lag == timedelta(hours=48)
    assert erp._timezone == ZoneInfo("Asia/Jerusalem")
    assert erp._stock_key == ("WARHSNAME", "LOCNAME")


def test_priority_defaults_when_the_options_are_empty(tmp_path):
    from datetime import timedelta

    erp = make_erp(
        Settings(
            _env_file=None,
            data_dir=str(tmp_path),
            erp_provider="priority",
            priority_base_url="https://erp.test/odata/Priority/tabula.ini/demo",
            priority_token="t",
            priority_order_stock_lag_hours="",
            priority_timezone="",
            priority_stock_key="",
        )
    )
    assert erp.order_stock_lag == timedelta(hours=24)
    assert erp._stock_key == ("WARHSNAME", "LOCNAME", "CUSTNAME")


@pytest.mark.parametrize(
    "option,value",
    [("priority_timezone", "Mars/Olympus"), ("priority_order_stock_lag_hours", -1)],
)
def test_bad_priority_options_are_refused(tmp_path, option, value):
    s = settings(
        tmp_path,
        erp_provider="priority",
        priority_base_url="https://erp.test/odata/Priority/tabula.ini/demo",
        priority_token="t",
        **{option: value},
    )
    with pytest.raises(ConfigError, match=option.upper()):
        make_erp(s)


def test_llm_token_limit_param_reaches_the_openai_compatible_extractor(tmp_path):
    from order_desk.connectors.factory import make_model

    def model(param):
        return make_model(
            settings(
                tmp_path,
                llm_provider="openai_compatible",
                llm_model="m",
                llm_base_url="http://127.0.0.1:9/v1",
                llm_token_limit_param=param,
            )
        )

    assert model("max_completion_tokens").token_limit_param == "max_completion_tokens"
    assert model("").token_limit_param in ("max_tokens", "max_completion_tokens")
    with pytest.raises(ConfigError, match="token_limit_param"):
        model("max_words")
