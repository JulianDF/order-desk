"""Demo reset never wipes data demo mode did not create; unfinished drafts resume at startup."""

from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from order_desk.app import create_app
from order_desk.auth import ConfigError
from order_desk.service.demo import SEEDED_MARKER
from order_desk.service.deps import run_now
from order_desk.store.tables import CounterRow, MessageRow, RequestRow


def _login(client):
    assert client.post("/login", json={"username": "admin", "password": "admin"}).status_code == 200


def _drop_marker(app):
    with app.state.session_factory() as session:
        session.delete(session.get(CounterRow, SEEDED_MARKER))
        session.commit()


def test_reset_works_on_the_seeded_demo_database(make_settings):
    with TestClient(create_app(make_settings(), runner=run_now)) as client:
        _login(client)
        assert client.post("/api/demo/reset").status_code == 200
        assert client.post("/api/demo/reset").status_code == 200  # the marker survives a reset


def test_reset_refuses_a_database_without_the_demo_marker(make_settings):
    app = create_app(make_settings(), runner=run_now)
    with TestClient(app) as client:
        _login(client)
        _drop_marker(app)
        r = client.post("/api/demo/reset")
        assert r.status_code == 409
        assert client.get("/api/requests").json()["items"]  # nothing was dropped


def test_reset_refuses_outside_demo_mode(make_settings):
    app = create_app(make_settings(), runner=run_now)
    with TestClient(app) as client:
        _login(client)
        app.state.deps.demo_mode = False
        assert client.post("/api/demo/reset").status_code == 409


def test_demo_mode_refuses_a_database_with_live_data(make_settings):
    settings = make_settings()
    app = create_app(settings, runner=run_now)
    with TestClient(app):
        _drop_marker(app)
        with app.state.session_factory() as session:
            rid = session.query(RequestRow.id).first()[0]
            session.add(
                MessageRow(
                    request_id=rid, channel="whatsapp", external_id="wamid.real", direction="in",
                    text="hello", at=datetime.now(UTC), source_request_id=rid,
                )
            )  # fmt: skip
            session.commit()
    with pytest.raises(ConfigError, match="did not create"):
        with TestClient(create_app(settings, runner=run_now)):
            pass


def test_a_demo_database_from_before_the_marker_is_recognised(make_settings):
    settings = make_settings()
    app = create_app(settings, runner=run_now)
    with TestClient(app):
        _drop_marker(app)
    again = create_app(settings, runner=run_now)
    with TestClient(again) as client:
        _login(client)
        assert client.post("/api/demo/reset").status_code == 200


def test_pending_drafts_are_queued_again_at_startup(make_settings):
    settings = make_settings()
    app = create_app(settings, runner=run_now)
    with TestClient(app):
        with app.state.session_factory() as session:
            row = session.query(RequestRow).order_by(RequestRow.id).first()
            row.drafting = "pending"  # as left by a process stopped mid-draft
            pending = row.id
            session.commit()
    queued = []
    with TestClient(create_app(settings, runner=queued.append)):
        pass
    assert len(queued) == 1
    queued[0]()  # the queued job drafts the request
    with app.state.session_factory() as session:
        assert session.get(RequestRow, pending).drafting != "pending"
