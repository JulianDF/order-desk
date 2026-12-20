"""The API side of edit-conflict detection: `version` in the detail and `expected_version`."""

import pytest
from fastapi.testclient import TestClient

from order_desk.app import create_app
from order_desk.config import Settings
from order_desk.service.deps import run_now

REQUEST = "K-1042"  # three lines: a, b, c
CLERK_PASSWORD = "clerk-password-1"


@pytest.fixture
def two_sessions(tmp_path):
    """The admin and a clerk, logged in separately against one app."""
    app = create_app(Settings(_env_file=None, data_dir=str(tmp_path)), runner=run_now)
    with TestClient(app) as admin:
        admin.post("/login", json={"username": "admin", "password": "admin"})
        made = admin.post("/api/users", json={"username": "dana", "password": CLERK_PASSWORD})
        assert made.status_code == 201
        clerk = TestClient(app)
        assert clerk.post(
            "/login", json={"username": "dana", "password": CLERK_PASSWORD}
        ).is_success
        yield admin, clerk
        clerk.close()


def detail(client, rid: str = REQUEST) -> dict:
    return client.get(f"/api/requests/{rid}").json()


def test_the_detail_and_the_queue_carry_the_version(demo_client):
    demo_client.post("/login", json={"username": "admin", "password": "admin"})
    d = detail(demo_client)
    assert isinstance(d["version"], int) and d["version"] >= 1
    queue = demo_client.get("/api/requests?status=all").json()["items"]
    assert {x["id"]: x["version"] for x in queue}[REQUEST] == d["version"]


def test_each_response_carries_the_version_the_next_call_needs(two_sessions):
    admin, _ = two_sessions
    v = detail(admin)["version"]
    for qty in (3, 4, 5):
        r = admin.post(
            f"/api/requests/{REQUEST}/lines/a/quantity", json={"qty": qty, "expected_version": v}
        )
        assert r.status_code == 200
        assert r.json()["version"] > v
        v = r.json()["version"]


def test_a_stale_edit_answers_409_with_the_colleagues_name_and_changes_nothing(two_sessions):
    admin, clerk = two_sessions
    seen = detail(admin)["version"]
    assert clerk.post(f"/api/requests/{REQUEST}/lines/a/quantity", json={"qty": 7}).is_success
    after = detail(admin)

    r = admin.post(
        f"/api/requests/{REQUEST}/lines/a/quantity", json={"qty": 99, "expected_version": seen}
    )

    assert r.status_code == 409
    assert "changed by dana a moment ago" in r.json()["detail"]
    assert detail(admin) == after


def test_every_state_changing_endpoint_refuses_a_stale_version(two_sessions):
    admin, clerk = two_sessions
    seen = detail(admin)["version"]
    clerk.post(f"/api/requests/{REQUEST}/notes", json={"notes": "colleague"})
    first = detail(admin)["lines"][0]["id"]
    base = f"/api/requests/{REQUEST}"
    calls = [
        ("customer", {"customer_id": "carmel"}),
        ("lines", {"sku": "CUP-350", "qty": 1, "unit": "carton"}),
        ("review-all", {}),
        ("approve", {}),
        ("unapprove", {}),
        ("hold", {}),
        ("reopen", {}),
        ("clarification", {"text": "hello"}),
        ("reply", {"text": "hello"}),
        ("answered", {"note": "phoned"}),
        ("refresh-stock", {}),
        ("link-duplicate", {}),
        ("keep-separate", {}),
        ("owner", {"owner": "dana"}),
        ("notes", {"notes": "mine"}),
        ("redraft", {}),
        ("handoff", {}),
        ("resolve-reconciliation", {"erp_order_number": None}),
        ("confirmation/retry", {}),
        (f"lines/{first}/product", {"sku": "CUP-350"}),
        (f"lines/{first}/quantity", {"qty": 2}),
        (f"lines/{first}/unit", {"unit": "carton"}),
        (f"lines/{first}/confirm-unit", {}),
        (f"lines/{first}/confirm-quantity", {}),
        (f"lines/{first}/review", {}),
        (f"lines/{first}/remove", {}),
        (f"lines/{first}/unlink", {}),
        (f"lines/{first}/substitute", {"sku": "CUP-350", "customer_agreed": True}),
    ]
    before = detail(admin)
    for path, body in calls:
        r = admin.post(f"{base}/{path}", json={**body, "expected_version": seen})
        assert r.status_code == 409, path
        assert "a moment ago" in r.json()["detail"], path
    assert detail(admin) == before


def test_without_expected_version_the_call_works_as_before(demo_client):
    demo_client.post("/login", json={"username": "admin", "password": "admin"})
    assert demo_client.post(f"/api/requests/{REQUEST}/notes", json={"notes": "a"}).is_success
    assert demo_client.post(f"/api/requests/{REQUEST}/review-all").is_success
    assert demo_client.post(f"/api/requests/{REQUEST}/approve").status_code in (200, 409)


def test_a_body_less_action_accepts_a_version(two_sessions):
    admin, clerk = two_sessions
    v = detail(admin)["version"]
    r = admin.post(f"/api/requests/{REQUEST}/review-all", json={"expected_version": v})
    assert r.status_code == 200
    stale = admin.post(f"/api/requests/{REQUEST}/review-all", json={"expected_version": v})
    assert stale.status_code == 409


def test_a_version_below_one_is_refused_as_malformed(demo_client):
    demo_client.post("/login", json={"username": "admin", "password": "admin"})
    r = demo_client.post(f"/api/requests/{REQUEST}/hold", json={"expected_version": 0})
    assert r.status_code == 422
