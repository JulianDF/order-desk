"""Every event records who caused it: the logged-in user for API actions, "system" otherwise."""

import threading

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from order_desk.actor import SYSTEM, acting_as, current_actor
from order_desk.app import create_app
from order_desk.config import Settings
from order_desk.service.deps import run_now
from order_desk.store import repo
from order_desk.store.tables import EventRow

CLERK = "dana"
PASSWORD = "s3cret-pass-long"


@pytest.fixture
def app(tmp_path):
    settings = Settings(
        _env_file=None,
        data_dir=str(tmp_path),
        demo_mode="true",
        admin_username=CLERK,
        admin_password=PASSWORD,
    )
    return create_app(settings, runner=run_now)


@pytest.fixture
def client(app):
    with TestClient(app) as c:
        assert c.post("/login", json={"username": CLERK, "password": PASSWORD}).is_success
        yield c


def _events(client, rid: str) -> dict[str, str | None]:
    return {e["label"]: e["actor"] for e in client.get(f"/api/requests/{rid}").json()["events"]}


def test_approval_is_attributed_to_the_logged_in_user(client):
    rid = "K-1041"
    client.post(f"/api/requests/{rid}/review-all")
    assert client.post(f"/api/requests/{rid}/approve").status_code == 200

    events = _events(client, rid)
    assert events["Order approved for ERP handoff"] == CLERK
    assert events["Email request received"] == SYSTEM  # arrived through the channel
    feed = client.get("/api/activity").json()
    approved = next(e for e in feed if e["label"].endswith("Order approved for ERP handoff"))
    assert approved["actor"] == CLERK


def test_handoff_is_attributed_to_the_user_who_ran_it(client):
    rid = "K-1041"
    client.post(f"/api/requests/{rid}/review-all")
    client.post(f"/api/requests/{rid}/approve")
    assert client.post(f"/api/requests/{rid}/handoff").json()["status"] == "submitted"
    events = client.get(f"/api/requests/{rid}").json()["events"]
    attempts = [e for e in events if e["label"].startswith("ERP handoff attempt")]
    assert attempts and all(e["actor"] == CLERK for e in attempts)


def test_ai_draft_events_are_the_systems_even_when_a_clerk_asks(client):
    rid = "K-1041"
    before = len(client.get(f"/api/requests/{rid}").json()["events"])
    assert client.post(f"/api/requests/{rid}/redraft").status_code == 200
    new = client.get(f"/api/requests/{rid}").json()["events"][before:]
    assert new[0] == {**new[0], "label": "Sample draft requested by the clerk", "actor": CLERK}
    assert new[1:] and all(e["actor"] == SYSTEM for e in new[1:])


def test_the_user_does_not_leak_into_work_outside_the_request(client, app):
    client.post("/api/requests/K-1041/hold")
    assert current_actor() == SYSTEM  # the test thread never saw the request's user
    deps = app.state.deps
    with deps.session() as session:
        repo.add_event(session, deps.clock(), "after the request")
        session.commit()
        row = session.scalars(select(EventRow).where(EventRow.label == "after the request")).one()
    assert row.actor == SYSTEM


def test_acting_as_is_per_thread():
    seen: dict[str, str] = {}
    barrier = threading.Barrier(2)

    def work(name: str) -> None:
        with acting_as(name):
            barrier.wait()
            seen[name] = current_actor()

    threads = [threading.Thread(target=work, args=(n,)) for n in ("anna", "ben")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert seen == {"anna": "anna", "ben": "ben"}
    assert current_actor() == SYSTEM
