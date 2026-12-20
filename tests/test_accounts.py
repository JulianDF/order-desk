"""Accounts the admin adds: the rules, the admin-only endpoints, sessions that follow the
account, the audit trail and the login path of a clerk."""

import base64
import hashlib

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from order_desk import accounts
from order_desk.app import create_app
from order_desk.connectors.factory import Connectors
from order_desk.service.deps import run_now
from order_desk.store.tables import EventRow
from order_desk.store.users import UserRow

PASSWORD = "clerk-password-1"
NEW_PASSWORD = "another-password-2"
ADMIN_PASSWORD = "s3cret-pass-long"

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
)


@pytest.fixture
def app(make_settings):
    return create_app(make_settings(), runner=run_now)  # demo mode: admin / admin


@pytest.fixture
def admin(app):
    with TestClient(app) as client:
        assert client.post("/login", json={"username": "admin", "password": "admin"}).is_success
        yield client


def login(app, username, password=PASSWORD) -> TestClient:
    client = TestClient(app)
    response = client.post("/login", json={"username": username, "password": password})
    assert response.status_code == 200, response.text
    return client


def add(admin, username="dana", password=PASSWORD) -> dict:
    response = admin.post("/api/users", json={"username": username, "password": password})
    assert response.status_code == 201, response.text
    return response.json()


@pytest.fixture
def clerk(app, admin):
    add(admin)
    return login(app, "dana")


# --- hashing ----------------------------------------------------------------------------------


def test_hash_is_salted_scrypt_and_verifies():
    one, two = accounts.hash_password(PASSWORD), accounts.hash_password(PASSWORD)
    assert one != two and one.startswith("scrypt$")
    assert accounts.verify_password(PASSWORD, one)
    assert not accounts.verify_password(PASSWORD + "x", one)


@pytest.mark.parametrize(
    "stored", ["", "plain", "scrypt$1$2", "md5$1$1$1$AA$AA", "scrypt$x$8$1$AA$AA"]
)
def test_a_malformed_hash_never_verifies(stored):
    assert accounts.verify_password(PASSWORD, stored) is False


def test_a_hash_with_absurd_parameters_is_refused():
    assert not accounts.verify_password("x", "scrypt$1048576$32$16$AAAA$AAAA")


# --- user management --------------------------------------------------------------------------


def test_admin_adds_lists_resets_deactivates_and_deletes(admin):
    assert admin.get("/api/users").json() == []
    created = add(admin, "Dana.K")
    assert created["username"] == "Dana.K" and created["role"] == "clerk" and created["active"]
    assert set(created) == {"id", "username", "role", "active", "created_at", "updated_at"}
    uid = created["id"]
    assert [u["username"] for u in admin.get("/api/users").json()] == ["Dana.K"]

    reset = admin.post(f"/api/users/{uid}/password", json={"password": NEW_PASSWORD})
    assert reset.status_code == 200
    off = admin.post(f"/api/users/{uid}/active", json={"active": False})
    assert off.json()["active"] is False
    on = admin.post(f"/api/users/{uid}/active", json={"active": True})
    assert on.json()["active"] is True
    assert admin.delete(f"/api/users/{uid}").json() == {"ok": True}
    assert admin.get("/api/users").json() == []


def test_the_hash_is_stored_and_never_returned(app, admin):
    add(admin)
    assert "password" not in admin.get("/api/users").text
    with app.state.session_factory() as db:
        row = db.scalars(select(UserRow)).one()
    assert row.password_hash.startswith("scrypt$") and PASSWORD not in row.password_hash


@pytest.mark.parametrize(
    "name",
    ["", "ab", " ", "a b", "dana/x", "-dana", "x" * 65, "dänä1", "<b>dana</b>", "dana<script>"],
)
def test_bad_user_names_are_refused(admin, name):
    r = admin.post("/api/users", json={"username": name, "password": PASSWORD})
    assert r.status_code == 422, name


def test_user_names_are_unique_ignoring_case(admin):
    add(admin, "Dana")
    for name in ("dana", "DANA", " Dana "):
        r = admin.post("/api/users", json={"username": name, "password": PASSWORD})
        assert r.status_code == 409


@pytest.mark.parametrize("name", ["admin", "ADMIN", "Admin", " admin "])
def test_the_admin_name_is_reserved(admin, name):
    r = admin.post("/api/users", json={"username": name, "password": PASSWORD})
    assert r.status_code == 409 and "reserved" in r.json()["detail"]


def test_a_configured_admin_name_is_reserved(make_settings):
    app = create_app(make_settings(demo_mode_setting="true", admin_username="Boss"), runner=run_now)
    with TestClient(app) as client:
        client.post("/login", json={"username": "Boss", "password": "admin"})
        r = client.post("/api/users", json={"username": "boss", "password": PASSWORD})
    assert r.status_code == 409


def test_passwords_need_twelve_characters(admin):
    short = admin.post("/api/users", json={"username": "dana", "password": "x" * 11})
    assert short.status_code == 422 and "12" in short.json()["detail"]
    uid = add(admin)["id"]
    r = admin.post(f"/api/users/{uid}/password", json={"password": "x" * 11})
    assert r.status_code == 422
    assert (
        admin.post("/api/users", json={"username": "eli", "password": " " * 12}).status_code == 422
    )
    assert (
        admin.post("/api/users", json={"username": "eli", "password": "x" * 257}).status_code == 422
    )


def test_unknown_accounts_answer_404(admin):
    assert admin.post("/api/users/999/password", json={"password": PASSWORD}).status_code == 404
    assert admin.post("/api/users/999/active", json={"active": False}).status_code == 404
    assert admin.delete("/api/users/999").status_code == 404


def test_user_endpoints_need_the_csrf_header(admin):
    del admin.headers["X-Requested-With"]
    assert (
        admin.post("/api/users", json={"username": "dana", "password": PASSWORD}).status_code == 403
    )
    assert admin.delete("/api/users/1").status_code == 403


def test_adding_users_works_outside_demo_mode(prod_client):
    prod_client.post("/login", json={"username": "admin", "password": ADMIN_PASSWORD})
    add(prod_client)
    assert login(prod_client.app, "dana").get("/api/me").json()["role"] == "clerk"


# --- roles ------------------------------------------------------------------------------------

ADMIN_ONLY = [
    ("GET", "/api/users", None),
    ("POST", "/api/users", {"username": "eli", "password": PASSWORD}),
    ("POST", "/api/users/1/password", {"password": NEW_PASSWORD}),
    ("POST", "/api/users/1/active", {"active": False}),
    ("DELETE", "/api/users/1", None),
    ("POST", "/api/brand", {"name": "X", "tagline": "", "colors": {}}),
    ("DELETE", "/api/brand", None),
    ("POST", "/api/connections/web/pause", None),
    ("POST", "/api/connections/web/resume", None),
    ("POST", "/api/demo/reset", None),
]


@pytest.mark.parametrize("method,path,body", ADMIN_ONLY)
def test_a_clerk_is_refused_every_admin_endpoint(clerk, method, path, body):
    r = clerk.request(method, path, json=body)
    assert r.status_code == 403, path
    assert r.json() == {"detail": "Only the admin can do this"}


def test_a_clerk_cannot_upload_a_logo(clerk):
    r = clerk.post("/api/brand/logo", files={"file": ("logo.png", PNG, "image/png")})
    assert r.status_code == 403
    assert clerk.get("/brand.json").json()["is_default"] is True


@pytest.mark.parametrize("method,path,body", ADMIN_ONLY)
def test_nobody_logged_out_reaches_an_admin_endpoint(app, method, path, body):
    with TestClient(app) as anon:
        assert anon.request(method, path, json=body).status_code == 401


def test_a_refused_clerk_changed_nothing(admin, clerk):
    clerk.post("/api/connections/web/pause")
    clerk.delete("/api/brand")
    clerk.post("/api/users", json={"username": "eli", "password": PASSWORD})
    assert [u["username"] for u in admin.get("/api/users").json()] == ["dana"]
    assert admin.get("/api/connections").json()
    assert not any(c["paused"] for c in admin.get("/api/connections").json())


def test_the_admin_still_reaches_them(admin):
    assert admin.post("/api/connections/web/pause").status_code == 200
    assert admin.post("/api/connections/web/resume").status_code == 200
    assert admin.post("/api/brand/logo", files={"file": ("l.png", PNG, "image/png")}).is_success
    assert admin.delete("/api/brand").status_code == 200
    assert admin.post("/api/demo/reset").status_code == 200


def test_a_clerk_reads_what_the_desk_shows(clerk):
    me = clerk.get("/api/me").json()
    assert me == {"username": "dana", "role": "clerk"}
    assert clerk.get("/api/app").json()["user"] == {"username": "dana", "role": "clerk"}
    assert clerk.get("/api/requests").status_code == 200
    assert clerk.get("/api/connections").status_code == 200
    assert clerk.get("/api/activity").status_code == 200
    assert clerk.get("/brand.json").status_code == 200
    assert clerk.get("/").status_code == 200


def test_a_clerk_works_a_request_through_to_the_erp(clerk):
    rid = "K-1041"
    assert clerk.post(f"/api/requests/{rid}/review-all").status_code == 200
    assert clerk.post(f"/api/requests/{rid}/approve").status_code == 200
    done = clerk.post(f"/api/requests/{rid}/handoff")
    assert done.status_code == 200 and done.json()["status"] == "submitted"
    assert clerk.post(f"/api/requests/{rid}/confirmation/retry").status_code in (200, 409)
    assert clerk.post("/api/catalog/sync").status_code == 200


def test_the_actor_of_an_approval_is_the_clerk(admin, clerk):
    rid = "K-1041"
    clerk.post(f"/api/requests/{rid}/review-all")
    clerk.post(f"/api/requests/{rid}/approve")
    clerk.post(f"/api/requests/{rid}/handoff")
    events = {e["label"]: e["actor"] for e in admin.get(f"/api/requests/{rid}").json()["events"]}
    assert events["Order approved for ERP handoff"] == "dana"
    attempts = [a for label, a in events.items() if label.startswith("ERP handoff attempt")]
    assert attempts and set(attempts) == {"dana"}
    feed = admin.get("/api/activity").json()
    approved = next(e for e in feed if e["label"].endswith("Order approved for ERP handoff"))
    assert approved["actor"] == "dana"


def test_the_admin_is_recorded_as_the_admin(admin):
    admin.post("/api/requests/K-1041/review-all")
    admin.post("/api/requests/K-1041/approve")
    feed = admin.get("/api/activity").json()
    approved = next(e for e in feed if e["label"].endswith("Order approved for ERP handoff"))
    assert approved["actor"] == "admin"


# --- audit ------------------------------------------------------------------------------------


def test_user_management_is_recorded_under_the_admin(app, admin):
    uid = add(admin)["id"]
    admin.post(f"/api/users/{uid}/password", json={"password": NEW_PASSWORD})
    admin.post(f"/api/users/{uid}/active", json={"active": False})
    admin.post(f"/api/users/{uid}/active", json={"active": True})
    admin.delete(f"/api/users/{uid}")
    feed = admin.get("/api/activity").json()
    seen = {e["label"]: e["actor"] for e in feed}
    for label in (
        "User created: dana",
        "Password reset: dana",
        "User deactivated: dana",
        "User reactivated: dana",
        "User deleted: dana",
    ):
        assert seen[label] == "admin", label
    with app.state.session_factory() as db:
        labels = " ".join(db.scalars(select(EventRow.label)))
    assert PASSWORD not in labels and NEW_PASSWORD not in labels and "scrypt" not in labels


def test_a_repeated_state_change_records_nothing_new(admin):
    uid = add(admin)["id"]
    admin.post(f"/api/users/{uid}/active", json={"active": True})  # already active
    labels = [e["label"] for e in admin.get("/api/activity").json()]
    assert "User reactivated: dana" not in labels


# --- login and sessions -----------------------------------------------------------------------


def test_login_answers_with_the_role(app, admin):
    add(admin)
    r = TestClient(app).post("/login", json={"username": "dana", "password": PASSWORD})
    assert r.json() == {"username": "dana", "role": "clerk"}
    assert admin.post("/login", json={"username": "admin", "password": "admin"}).json() == {
        "username": "admin",
        "role": "admin",
    }


def test_the_user_name_is_matched_ignoring_case(app, admin):
    add(admin, "Dana")
    me = login(app, "dAnA").get("/api/me").json()
    assert me == {"username": "Dana", "role": "clerk"}


def test_wrong_password_and_unknown_user_look_the_same(app, admin):
    add(admin)
    wrong = TestClient(app).post("/login", json={"username": "dana", "password": "nope-nope-nope"})
    unknown = TestClient(app).post(
        "/login", json={"username": "nobody", "password": "nope-nope-nope"}
    )
    assert wrong.status_code == unknown.status_code == 401
    assert wrong.json() == unknown.json()


def test_every_login_path_costs_one_scrypt_run(app, admin, monkeypatch):
    uid = add(admin)["id"]
    add(admin, "eli")
    admin.post(f"/api/users/{uid}/active", json={"active": False})
    calls = []
    real = hashlib.scrypt

    def counting(*a, **kw):
        calls.append(1)
        return real(*a, **kw)

    monkeypatch.setattr(accounts.hashlib, "scrypt", counting)
    attempts = {
        "unknown user": ("nobody", PASSWORD),
        "wrong clerk password": ("eli", "wrong-password-1"),
        "deactivated clerk": ("dana", PASSWORD),
        "good clerk": ("eli", PASSWORD),
        "wrong admin password": ("admin", "wrong"),
        "good admin": ("admin", "admin"),
    }
    for label, (name, password) in attempts.items():
        calls.clear()
        TestClient(app).post("/login", json={"username": name, "password": password})
        assert len(calls) == 1, label


def test_the_login_limiter_covers_clerk_names(app, admin):
    add(admin)
    anon = TestClient(app)
    for _ in range(5):
        assert (
            anon.post("/login", json={"username": "dana", "password": "bad-bad-bad"}).status_code
            == 401
        )
    locked = anon.post("/login", json={"username": "dana", "password": PASSWORD})
    assert locked.status_code == 429 and int(locked.headers["retry-after"]) > 0


def test_logout_ends_a_clerk_session(clerk):
    assert clerk.get("/api/me").status_code == 200
    clerk.post("/logout")
    assert clerk.get("/api/me").status_code == 401


def test_the_session_cookie_is_the_same_kind_for_a_clerk(app, admin):
    add(admin)
    cookie = (
        TestClient(app)
        .post("/login", json={"username": "dana", "password": PASSWORD})
        .headers["set-cookie"]
        .lower()
    )
    assert "httponly" in cookie and "samesite=lax" in cookie


def test_a_deactivated_user_cannot_log_in_and_loses_the_session(app, admin, clerk):
    uid = admin.get("/api/users").json()[0]["id"]
    assert clerk.get("/api/requests").status_code == 200
    admin.post(f"/api/users/{uid}/active", json={"active": False})
    assert clerk.get("/api/me").status_code == 401
    assert clerk.get("/api/requests").status_code == 401
    r = TestClient(app).post("/login", json={"username": "dana", "password": PASSWORD})
    assert r.status_code == 401


def test_reactivating_does_not_revive_an_old_session(app, admin, clerk):
    uid = admin.get("/api/users").json()[0]["id"]
    admin.post(f"/api/users/{uid}/active", json={"active": False})
    admin.post(f"/api/users/{uid}/active", json={"active": True})
    assert clerk.get("/api/me").status_code == 401
    assert login(app, "dana").get("/api/me").status_code == 200


def test_a_password_reset_ends_the_sessions_and_the_old_password(app, admin, clerk):
    uid = admin.get("/api/users").json()[0]["id"]
    second = login(app, "dana")
    admin.post(f"/api/users/{uid}/password", json={"password": NEW_PASSWORD})
    assert clerk.get("/api/me").status_code == 401
    assert second.get("/api/me").status_code == 401
    assert (
        TestClient(app).post("/login", json={"username": "dana", "password": PASSWORD}).status_code
        == 401
    )
    assert login(app, "dana", NEW_PASSWORD).get("/api/me").status_code == 200


def test_a_reset_leaves_other_users_and_the_admin_signed_in(app, admin):
    add(admin)
    add(admin, "eli")
    other = login(app, "eli")
    uid = next(u["id"] for u in admin.get("/api/users").json() if u["username"] == "dana")
    admin.post(f"/api/users/{uid}/password", json={"password": NEW_PASSWORD})
    assert other.get("/api/me").status_code == 200
    assert admin.get("/api/me").status_code == 200


def test_a_deleted_user_loses_the_session_and_a_new_one_with_the_same_name_does_not_inherit_it(
    app, admin, clerk
):
    uid = admin.get("/api/users").json()[0]["id"]
    assert admin.delete(f"/api/users/{uid}").status_code == 200
    assert clerk.get("/api/me").status_code == 401
    assert (
        TestClient(app).post("/login", json={"username": "dana", "password": PASSWORD}).status_code
        == 401
    )
    add(admin, "dana")  # may reuse the id; the old cookie must stay dead
    assert clerk.get("/api/me").status_code == 401


def test_clerk_sessions_end_when_the_secret_changes(make_settings):
    from fakes import FakeErp

    def build(secret):
        return create_app(
            make_settings(
                erp_provider="priority", admin_password=ADMIN_PASSWORD, secret_key=secret
            ),
            connectors=Connectors(erp=FakeErp(), erp_name="fake"),
            runner=run_now,
        )

    with TestClient(build("a" * 32)) as admin_client:
        admin_client.post("/login", json={"username": "admin", "password": ADMIN_PASSWORD})
        add(admin_client)
        clerk_client = TestClient(admin_client.app)
        clerk_client.post("/login", json={"username": "dana", "password": PASSWORD})
        cookies = dict(clerk_client.cookies)
    with TestClient(build("b" * 32)) as fresh:
        fresh.cookies.update(cookies)
        assert fresh.get("/api/me").status_code == 401


def test_a_clerk_session_lasts_as_long_as_the_admin_one(app, admin, clerk):
    from order_desk.auth import SESSION_MAX_AGE

    auth = app.state.auth
    real = auth.clock
    auth.clock = lambda: real() + SESSION_MAX_AGE + 5
    assert clerk.get("/api/me").status_code == 401


def test_the_admin_password_rule_and_login_are_unchanged(prod_client):
    assert (
        prod_client.post("/login", json={"username": "admin", "password": "admin"}).status_code
        == 401
    )
    ok = prod_client.post("/login", json={"username": "admin", "password": ADMIN_PASSWORD})
    assert ok.status_code == 200 and ok.json()["role"] == "admin"


def test_the_admin_is_not_in_the_users_table(app, admin):
    assert admin.get("/api/users").json() == []
    with app.state.session_factory() as db:
        assert db.scalars(select(UserRow)).first() is None


# --- demo reset -------------------------------------------------------------------------------


def test_the_demo_reset_keeps_users_and_their_sessions(app, admin, clerk):
    uid = admin.get("/api/users").json()[0]["id"]
    assert admin.post("/api/demo/reset").status_code == 200
    assert [u["username"] for u in admin.get("/api/users").json()] == ["dana"]
    assert clerk.get("/api/me").status_code == 200  # same account, same token version
    assert login(app, "dana").get("/api/me").status_code == 200
    admin.post(f"/api/users/{uid}/password", json={"password": NEW_PASSWORD})
    assert clerk.get("/api/me").status_code == 401


def _replayed(app, client) -> TestClient:
    """A new client holding a copy of this client's session cookie, as a stolen one would."""
    copy = TestClient(app)
    copy.cookies.set("order_desk_session", client.cookies.get("order_desk_session"))
    return copy


def test_a_logged_out_clerk_session_stays_ended_after_a_demo_reset(app, admin, clerk):
    old = _replayed(app, clerk)
    assert old.get("/api/me").status_code == 200
    clerk.post("/logout")
    assert old.get("/api/me").status_code == 401
    assert admin.post("/api/demo/reset").status_code == 200
    assert old.get("/api/me").status_code == 401


def test_a_logged_out_admin_session_stays_ended_after_a_demo_reset(app, admin):
    old = _replayed(app, admin)
    other = login(app, "admin", "admin")
    stale = _replayed(app, other)
    assert stale.get("/api/me").status_code == 200
    other.post("/logout")
    assert old.get("/api/me").status_code == 200
    assert admin.post("/api/demo/reset").status_code == 200
    assert old.get("/api/me").status_code == 200  # still valid sessions stay valid
    assert admin.get("/api/me").status_code == 200  # the acting admin is not logged out
    assert stale.get("/api/me").status_code == 401


# --- login flood ------------------------------------------------------------------------------


def test_a_limited_client_gets_429_without_a_password_check(app, admin, monkeypatch):
    add(admin)
    anon = TestClient(app)
    for _ in range(5):
        anon.post("/login", json={"username": "dana", "password": "bad-bad-bad"})
    calls = []
    real = hashlib.scrypt
    monkeypatch.setattr(
        accounts.hashlib, "scrypt", lambda *a, **kw: calls.append(1) or real(*a, **kw)
    )
    for password in (PASSWORD, "bad-bad-bad"):  # the right password is refused too
        response = anon.post("/login", json={"username": "dana", "password": password})
        assert response.status_code == 429 and int(response.headers["retry-after"]) > 0
    assert calls == []  # no hashing for the limited name
    # A name that does not exist is answered like one that does once the address is limited.
    unknown = TestClient(app)
    for n in range(25):  # many names from one address
        unknown.post("/login", json={"username": f"nobody{n}", "password": "bad-bad-bad"})
    calls.clear()
    for name in ("dana", "ghost"):
        response = unknown.post("/login", json={"username": name, "password": PASSWORD})
        assert response.status_code == 429
    assert calls == []


# --- reserved names ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["system", "System", "SYSTEM", " system "])
def test_the_automatic_actor_name_is_reserved(admin, name):
    response = admin.post("/api/users", json={"username": name, "password": PASSWORD})
    assert response.status_code == 409, response.text
    assert admin.get("/api/users").json() == []


# --- demo reset and database ids --------------------------------------------------------------


def test_a_user_added_after_a_demo_reset_gets_a_fresh_id(admin):
    first = add(admin, "dana")
    admin.post("/api/demo/reset")
    second = add(admin, "eli")
    assert second["id"] > first["id"]


# --- a demo database started outside demo mode ------------------------------------------------


def _live_app(make_settings):
    from fakes import FakeErp

    settings = make_settings(
        erp_provider="priority", admin_password=ADMIN_PASSWORD, secret_key="k" * 32
    )
    connectors = Connectors(erp=FakeErp(), erp_name="fake")
    return create_app(settings, connectors=connectors, runner=run_now)


def test_accounts_made_in_demo_mode_are_removed_when_the_database_goes_live(make_settings):
    demo_app = create_app(make_settings(), runner=run_now)
    with TestClient(demo_app) as demo:
        demo.post("/login", json={"username": "admin", "password": "admin"})
        add(demo)
    with TestClient(_live_app(make_settings)) as live:
        assert (
            TestClient(live.app)
            .post("/login", json={"username": "dana", "password": PASSWORD})
            .status_code
            == 401
        )
        live.post("/login", json={"username": "admin", "password": ADMIN_PASSWORD})
        assert live.get("/api/users").json() == []
        labels = [e["label"] for e in live.get("/api/activity").json()]
        assert any("demo" in label.lower() and "dana" in label for label in labels)
        # Accounts added in live mode are kept across later starts.
        add(live, "eli")
    with TestClient(_live_app(make_settings)) as again:
        again.post("/login", json={"username": "admin", "password": ADMIN_PASSWORD})
        assert [u["username"] for u in again.get("/api/users").json()] == ["eli"]
