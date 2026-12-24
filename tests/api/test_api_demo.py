"""The JSON API in demo mode: login, shapes, status codes and one full approve-and-handoff."""

import pytest
from fastapi.testclient import TestClient

from order_desk.app import create_app
from order_desk.config import Settings
from order_desk.service.deps import run_now


@pytest.fixture
def client(tmp_path):
    app = create_app(Settings(_env_file=None, data_dir=str(tmp_path)), runner=run_now)
    with TestClient(app) as c:
        c.post("/login", json={"username": "admin", "password": "admin"})
        yield c


@pytest.mark.parametrize(
    "method,path",
    [
        ("get", "/api/app"),
        ("get", "/api/requests"),
        ("get", "/api/requests/K-1042"),
        ("post", "/api/requests/K-1041/approve"),
        ("get", "/api/catalog"),
        ("get", "/api/customers"),
        ("get", "/api/connections"),
        ("get", "/api/activity"),
        ("post", "/api/demo/reset"),
    ],
)
def test_api_requires_login(tmp_path, method, path):
    app = create_app(Settings(_env_file=None, data_dir=str(tmp_path)), runner=run_now)
    with TestClient(app) as c:
        assert getattr(c, method)(path).status_code == 401


def test_app_info(client):
    info = client.get("/api/app").json()
    assert info["demo_mode"] is True
    assert info["user"] == {"username": "admin", "role": "admin"}
    assert info["erp_provider"] == "simulated"


def test_queue_counts_and_filters(client):
    body = client.get("/api/requests").json()
    assert body["counts"]["open"] == 15
    assert body["counts"]["awaiting_reply"] == 0
    assert len(body["items"]) == 15
    assert [x["id"] for x in client.get("/api/requests?channel=web").json()["items"]] == [
        "K-1040", "K-1037", "K-1033", "K-1030",
    ]  # fmt: skip
    assert [x["id"] for x in client.get("/api/requests?q=glass").json()["items"]] == ["K-1031"]
    checks = client.get("/api/requests?status=checks").json()["items"]
    # The website requests wait for the clerk to confirm the suggested customer.
    web = {"K-1040", "K-1037", "K-1033", "K-1030"}
    assert {x["id"] for x in checks} == {
        "K-1042", "K-1039", "K-1036", "K-1034", "K-1032", "K-1031", *web,
    }  # fmt: skip
    assert client.get("/api/requests?status=bogus").status_code == 422


def test_request_detail_shape(client):
    d = client.get("/api/requests/K-1030").json()
    assert d["customer"] is None and d["checks"] == ["Identify the customer"]
    suggested = d["suggested_customer"]
    assert suggested["name"] and "pick_customer" in d["actions"]
    d = client.post("/api/requests/K-1030/customer", json={"customer_id": suggested["id"]}).json()
    assert d["customer"]["name"] == suggested["name"] and d["suggested_customer"] is None
    forks = d["lines"][0]
    assert forks["base_qty"] == 300
    assert forks["unit_price"] == "0.078"
    assert forks["amount"] == "23.40"
    assert d["total"] == "54.90"
    assert {"name": "sleeve", "base_units": 100} in forks["units"]
    assert d["badge"] == {"text": "Ready to review", "tone": "green"}


def test_full_approve_and_handoff(client):
    rid = "K-1041"
    d = client.post(f"/api/requests/{rid}/review-all").json()
    assert "approve" in d["actions"]
    d = client.post(f"/api/requests/{rid}/approve").json()
    assert d["approved"] is True and "handoff" in d["actions"]
    d = client.post(f"/api/requests/{rid}/handoff").json()
    assert d["status"] == "submitted"
    assert d["erp_order_number"] == "SO-2084"
    assert d["badge"]["text"] == "SO-2084"
    exported = client.get(f"/api/requests/{rid}/export").json()
    assert exported["erp_order_number"] == "SO-2084"
    assert exported["lines"][0]["sku"] == "BOX-750"
    assert client.post(f"/api/requests/{rid}/hold").json() == {
        "detail": "This request is read-only after handoff or linking."
    }


def test_error_codes(client):
    r = client.post("/api/requests/K-1042/approve")
    assert r.status_code == 409 and r.json() == {"detail": "Line 1: Confirm product"}
    assert client.get("/api/requests/K-9999").status_code == 404
    assert client.post("/api/requests/K-1042/lines/zz/review").status_code == 404
    bad = client.post("/api/requests/K-1042/lines/a/quantity", json={"qty": "two"})
    assert bad.status_code == 422 and isinstance(bad.json()["detail"], str)
    assert (
        client.post("/api/requests/K-1042/customer", json={"customer_id": "nobody"}).status_code
        == 422
    )
    assert client.get("/api/requests/K-1042/export").status_code == 409


def test_line_actions_over_http(client):
    d = client.post("/api/requests/K-1042/lines/a/product", json={"sku": "CUP-350"}).json()
    assert d["lines"][0]["sku_confirmed"] is True
    d = client.post("/api/requests/K-1042/lines/c/confirm-unit").json()
    assert d["lines"][2]["unit_confirmed"] is True
    d = client.post("/api/requests/K-1042/lines/b/confirm-quantity").json()
    assert d["lines"][1]["qty_confirmed"] is True
    sub = d["lines"][1]["substitutes"][0]
    assert sub["sku"] == "LID-95R" and sub["amount"] == "206.00"
    d = client.post(
        "/api/requests/K-1042/lines/b/substitute", json={"sku": "LID-95R", "customer_agreed": True}
    ).json()
    assert d["lines"][1]["substituted_from"] == "LID-95"
    assert d["checks"] == []
    assert d["total"] == "881.00"


def test_demo_reply_and_arrival_endpoints(client):
    client.post("/api/requests/K-1036/clarification")
    d = client.post("/api/demo/requests/K-1036/check-reply").json()
    assert d["lines"][0]["qty"] == 3
    assert d["status"] == "open"
    d = client.post("/api/demo/arrival").json()
    assert d["id"] == "K-1043"
    body = client.post("/api/demo/reset").json()
    assert len(body["items"]) == 15


def test_connections_pause_and_resume(client):
    conns = client.post("/api/connections/erp/pause").json()
    erp = next(c for c in conns if c["name"] == "erp")
    assert erp["paused"] is True and erp["available"] is False
    r = client.post("/api/requests/K-1041/refresh-stock")
    assert r.status_code == 409 and "ERP is paused" in r.json()["detail"]
    assert client.get("/api/requests").json()["counts"]["connections_ok"] is False
    client.post("/api/connections/erp/resume")
    assert client.post("/api/requests/K-1034/refresh-stock").json()["stock_stale"] is False


def test_catalog_customers_activity(client):
    cat = client.get("/api/catalog?q=cup").json()
    assert cat["total"] >= 2 and cat["products"][0]["list_price"].count(".") == 1
    assert len(client.get("/api/catalog").json()["products"]) == 75
    assert len(client.get("/api/customers").json()) == 10
    activity = client.get("/api/activity").json()
    assert activity[0]["label"] == "Order desk ready."


def _put_in_reconcile(
    client, rid, reason="ERP order SO-9 holds 1 x BOX-750, but 2 x BOX-750 was sent"
):
    from order_desk.store.tables import RequestRow

    deps = client.app.state.deps
    with deps.session() as s:
        row = s.get(RequestRow, rid)
        row.reference = row.reference or f"{rid}-abc123"
        row.status = "reconcile"
        row.reconcile = reason
        s.commit()


def test_new_detail_fields_have_their_defaults(client):
    d = client.get("/api/requests/K-1041").json()
    assert d["reconcile"] is None and d["create_unresolved"] is False
    assert d["confirmation_uncertain"] is False
    assert d["handoff_label"] == "Create ERP order"
    assert all(isinstance(x["reason_is_ai"], bool) for x in d["lines"])
    assert all(isinstance(x["individual_review"], bool) for x in d["lines"])


def test_reconcile_offers_only_its_resolution(client):
    _put_in_reconcile(client, "K-1041")
    d = client.get("/api/requests/K-1041").json()
    assert d["actions"] == ["resolve_reconciliation"]
    assert d["badge"] == {"text": "Check ERP order", "tone": "red"}
    assert "SO-9" in d["reconcile"]
    assert client.post("/api/requests/K-1041/approve").status_code == 409


def test_resolve_reconciliation_with_the_erp_order(client):
    _put_in_reconcile(client, "K-1041")
    r = client.post(
        "/api/requests/K-1041/resolve-reconciliation", json={"erp_order_number": "SO-9"}
    )
    d = r.json()
    assert r.status_code == 200 and d["status"] == "submitted" and d["erp_order_number"] == "SO-9"
    assert d["reconcile"] is None and "retry_confirmation" in d["actions"]
    again = client.post(
        "/api/requests/K-1041/resolve-reconciliation", json={"erp_order_number": "SO-9"}
    )
    assert again.status_code == 409


def test_resolve_reconciliation_without_an_order_reopens(client):
    _put_in_reconcile(client, "K-1041")
    before = client.get("/api/requests/K-1041").json()["reference"]
    d = client.post(
        "/api/requests/K-1041/resolve-reconciliation", json={"erp_order_number": None}
    ).json()
    assert d["status"] == "open" and d["erp_order_number"] is None and d["approved"] is False
    assert d["reference"] != before and "resolve_reconciliation" not in d["actions"]


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"erp_order_number": ""},
        {"erp_order_number": "x" * 65},
        {"erp_order_number": "SO-9", "x": 1},
    ],
)
def test_resolve_reconciliation_validates_its_body(client, body):
    _put_in_reconcile(client, "K-1041")
    r = client.post("/api/requests/K-1041/resolve-reconciliation", json=body)
    assert r.status_code == 422


def test_mark_answered_ends_the_wait(client):
    d = client.post("/api/requests/K-1036/clarification").json()
    assert d["status"] == "waiting" and "mark_answered" in d["actions"]
    d = client.post("/api/requests/K-1036/answered", json={"note": "Called: three cartons"}).json()
    assert d["status"] == "open" and d["awaiting_reply"] is False
    assert "mark_answered" not in d["actions"]
    assert any("Called: three cartons" in e["label"] for e in d["events"])
    r = client.post("/api/requests/K-1036/answered", json={"note": "again"})
    assert r.status_code == 409


@pytest.mark.parametrize("body", [{}, {"note": ""}, {"note": "x" * 301}, {"note": "ok", "x": 1}])
def test_mark_answered_validates_its_body(client, body):
    client.post("/api/requests/K-1036/clarification")
    assert client.post("/api/requests/K-1036/answered", json=body).status_code == 422


def test_demo_drafts_are_labelled_as_samples(client):
    """Demo mode calls no model, so nothing it records may claim an AI draft."""
    labels = [e["label"] for e in client.get("/api/requests/K-1042").json()["events"]]
    assert any(label.startswith("Sample draft created") for label in labels)
    assert not any("AI draft" in e["label"] for e in client.get("/api/activity").json())
