import base64
import logging

import pytest
from fastapi.testclient import TestClient

from order_desk.app import create_app
from order_desk.auth import SESSION_MAX_AGE, ConfigError, check_bind, resolve_settings
from order_desk.connectors.factory import Connectors
from order_desk.main import main


def test_healthz_is_open(demo_client):
    response = demo_client.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_login_page_shows_demo_credentials(demo_client):
    body = demo_client.get("/login").text
    assert "Demo mode" in body
    assert "<strong>admin</strong>" in body


def test_login_page_hides_hint_outside_demo(prod_client):
    body = prod_client.get("/login").text
    assert "Demo mode" not in body
    assert "s3cret-pass-long" not in body


def test_api_requires_login(demo_client):
    assert demo_client.get("/api/me").status_code == 401


def test_page_redirects_to_login(demo_client):
    response = demo_client.get("/", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/login"


def test_login_success_then_protected_routes_work(demo_client):
    response = demo_client.post("/login", json={"username": "admin", "password": "admin"})
    assert response.status_code == 200
    cookie = response.headers["set-cookie"].lower()
    assert "httponly" in cookie
    assert "samesite=lax" in cookie
    assert demo_client.get("/api/me").json() == {"username": "admin", "role": "admin"}
    assert demo_client.get("/").status_code == 200


def test_login_failure(demo_client):
    response = demo_client.post("/login", json={"username": "admin", "password": "wrong"})
    assert response.status_code == 401
    assert demo_client.get("/api/me").status_code == 401


def test_login_with_configured_password_outside_demo(prod_client):
    bad = prod_client.post("/login", json={"username": "admin", "password": "admin"})
    assert bad.status_code == 401
    ok = prod_client.post("/login", json={"username": "admin", "password": "s3cret-pass-long"})
    assert ok.status_code == 200


def test_logout_ends_session(demo_client):
    demo_client.post("/login", json={"username": "admin", "password": "admin"})
    assert demo_client.post("/logout").status_code == 200
    assert demo_client.get("/api/me").status_code == 401


# --- login hint -----------------------------------------------------------------------------


def test_login_page_hides_a_configured_password_in_demo_mode(make_settings):
    settings = make_settings(demo_mode_setting="true", admin_password="my-own-pass")
    with TestClient(create_app(settings)) as client:
        body = client.get("/login").text
    assert "my-own-pass" not in body
    assert "Demo mode. Username" not in body


# --- demo mode warnings and the bind rule ---------------------------------------------------


def test_demo_mode_logs_a_clear_line(make_settings, caplog):
    with caplog.at_level(logging.WARNING):
        create_app(make_settings())
    text = caplog.text
    assert "DEMO MODE" in text and "admin / admin" in text and "simulated" in text


def test_inferred_demo_mode_refuses_connector_variables(make_settings):
    with pytest.raises(ConfigError) as exc:
        create_app(
            make_settings(
                priority_base_url="https://erp.test", smtp_host="smtp.test", llm_model="m"
            )
        )
    message = str(exc.value)
    assert "PRIORITY_BASE_URL" in message and "SMTP_HOST" in message and "LLM_MODEL" in message


def _resolved(make_settings, **kw):
    return resolve_settings(make_settings(**kw))


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "::1"])
def test_loopback_demo_is_allowed(make_settings, host):
    check_bind(_resolved(make_settings), host)


@pytest.mark.parametrize("host", ["0.0.0.0", "192.168.1.5", "::"])
def test_public_demo_with_default_login_is_refused(make_settings, host):
    with pytest.raises(ConfigError, match="ADMIN_PASSWORD"):
        check_bind(_resolved(make_settings), host)


def test_public_demo_with_own_password_is_allowed(make_settings):
    settings = _resolved(make_settings, demo_mode_setting="true", admin_password="my-own-pass")
    check_bind(settings, "0.0.0.0")


def test_default_password_set_explicitly_still_counts_as_default(make_settings):
    with pytest.raises(ConfigError):
        check_bind(_resolved(make_settings, admin_password="admin"), "0.0.0.0")


@pytest.mark.parametrize("binding", ["127.0.0.1:8000", "[::1]:8000", "localhost:8000"])
def test_docker_loopback_publish_allows_listening_on_all_interfaces(make_settings, binding):
    check_bind(_resolved(make_settings, published_bind=binding), "0.0.0.0")


@pytest.mark.parametrize("binding", ["0.0.0.0:8000", "8000", "192.168.1.5:8000", ":8000"])
def test_docker_public_publish_is_refused_with_the_default_login(make_settings, binding):
    with pytest.raises(ConfigError, match="ADMIN_PASSWORD"):
        check_bind(_resolved(make_settings, published_bind=binding), "0.0.0.0")


def test_main_refuses_public_demo_before_serving(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    served = []
    monkeypatch.setattr("order_desk.main.uvicorn.run", lambda *a, **k: served.append(k))
    with pytest.raises(SystemExit):
        main(["--host", "0.0.0.0"])
    assert not served
    assert "ADMIN_PASSWORD" in capsys.readouterr().err


def test_main_serves_loopback_demo(monkeypatch, tmp_path):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    served = []
    monkeypatch.setattr("order_desk.main.uvicorn.run", lambda *a, **k: served.append(k))
    main(["--host", "127.0.0.1", "--port", "9001"])
    assert served == [{"host": "127.0.0.1", "port": 9001, "proxy_headers": False}]


# --- CSRF -----------------------------------------------------------------------------------


@pytest.fixture
def logged_in(demo_client):
    assert _good_login(demo_client).status_code == 200
    return demo_client


def _bare(client):
    del client.headers["X-Requested-With"]
    return client


def test_login_without_the_header_is_refused(demo_client):
    r = _bare(demo_client).post("/login", json={"username": "admin", "password": "admin"})
    assert r.status_code == 403
    assert demo_client.get("/api/me").status_code == 401


def test_logout_without_the_header_is_refused(logged_in):
    assert _bare(logged_in).post("/logout").status_code == 403
    logged_in.headers["X-Requested-With"] = "order-desk"
    assert logged_in.get("/api/me").status_code == 200


def test_form_encoded_post_to_an_api_route_is_refused(logged_in):
    rid = logged_in.get("/api/requests").json()["items"][0]["id"]
    before = logged_in.get(f"/api/requests/{rid}").json()
    r = _bare(logged_in).post(f"/api/requests/{rid}/handoff", data={"x": "1"})
    assert r.status_code == 403
    logged_in.headers["X-Requested-With"] = "order-desk"
    assert logged_in.get(f"/api/requests/{rid}").json() == before


def test_text_plain_brand_post_is_refused(logged_in):
    r = _bare(logged_in).post(
        "/api/brand", content=b'{"name": "Evil"}', headers={"content-type": "text/plain"}
    )
    assert r.status_code == 403
    logged_in.headers["X-Requested-With"] = "order-desk"
    assert logged_in.get("/brand.json").json()["is_default"] is True


def test_brand_delete_without_the_header_is_refused(logged_in):
    assert _bare(logged_in).delete("/api/brand").status_code == 403


def test_cross_origin_post_is_refused_even_with_the_header(demo_client):
    r = demo_client.post(
        "/login",
        json={"username": "admin", "password": "admin"},
        headers={"Origin": "https://evil.example"},
    )
    assert r.status_code == 403


def test_cross_site_fetch_metadata_is_refused(demo_client):
    r = demo_client.post(
        "/login",
        json={"username": "admin", "password": "admin"},
        headers={"Sec-Fetch-Site": "cross-site"},
    )
    assert r.status_code == 403
    same_site = demo_client.post(
        "/login",
        json={"username": "admin", "password": "admin"},
        headers={"Sec-Fetch-Site": "same-site"},
    )
    assert same_site.status_code == 403


def test_same_origin_browser_post_is_accepted(demo_client):
    r = demo_client.post(
        "/login",
        json={"username": "admin", "password": "admin"},
        headers={"Origin": "https://testserver", "Sec-Fetch-Site": "same-origin"},
    )
    assert r.status_code == 200


def test_logo_upload_still_works_through_the_whole_app(logged_in):
    png = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
    )
    r = logged_in.post("/api/brand/logo", files={"file": ("logo.png", png, "image/png")})
    assert r.status_code == 200, r.text


def test_webhooks_are_exempt_from_the_header_rule(make_settings):
    from fakes import FakeErp

    settings = make_settings(
        erp_provider="priority",
        webform_secret="shh",
        admin_password="s3cret-pass-long",
        secret_key="k" * 32,
    )
    app = create_app(settings, connectors=Connectors(erp=FakeErp(), erp_name="fake"))
    with TestClient(app) as client:
        del client.headers["X-Requested-With"]
        r = client.post("/webhooks/web", content=b"{}")
    assert r.status_code != 403  # reaches the connector, which answers for the signature


# --- cookie flag ----------------------------------------------------------------------------


def _prod_app(make_settings, **kw):
    from fakes import FakeErp

    settings = make_settings(erp_provider="priority", **kw)
    return create_app(settings, connectors=Connectors(erp=FakeErp(), erp_name="fake"))


def _login_cookie(make_settings, prod=False, **kw):
    app = _prod_app(make_settings, **kw) if prod else create_app(make_settings(**kw))
    with TestClient(app) as client:
        r = client.post(
            "/login", json={"username": "admin", "password": kw.get("admin_password", "admin")}
        )
    assert r.status_code == 200
    return r.headers["set-cookie"].lower()


def test_cookie_is_not_secure_by_default_in_demo_mode(make_settings):
    assert "secure" not in _login_cookie(make_settings)


def test_cookie_is_secure_by_default_outside_demo_mode(make_settings):
    cookie = _login_cookie(
        make_settings, prod=True, admin_password="s3cret-pass-long", secret_key="k" * 32
    )
    assert "secure" in cookie


def test_cookie_secure_can_be_forced_either_way(make_settings):
    assert "secure" in _login_cookie(make_settings, cookie_secure="true")
    off = _login_cookie(
        make_settings,
        prod=True,
        admin_password="s3cret-pass-long",
        secret_key="k" * 32,
        cookie_secure="false",
    )
    assert "secure" not in off


def test_bad_cookie_secure_value_is_a_config_error(make_settings):
    with pytest.raises(ConfigError, match="COOKIE_SECURE"):
        create_app(make_settings(cookie_secure="maybe"))


# --- docs endpoints -------------------------------------------------------------------------


@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json"])
def test_api_docs_are_not_served(logged_in, path):
    assert logged_in.get(path).status_code == 404


# --- login backoff --------------------------------------------------------------------------


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def _good_login(client):
    return client.post("/login", json={"username": "admin", "password": "admin"})


def _bad_login(client, user="admin"):
    return client.post("/login", json={"username": user, "password": "wrong"})


def test_repeated_failures_lock_the_login_with_retry_after(demo_client):
    clock = Clock()
    demo_client.app.state.auth.limiter.clock = clock
    for _ in range(5):
        assert _bad_login(demo_client).status_code == 401
    locked = _bad_login(demo_client)
    assert locked.status_code == 429
    assert int(locked.headers["retry-after"]) > 0
    # even the right password is refused while the wait runs
    right = demo_client.post("/login", json={"username": "admin", "password": "admin"})
    assert right.status_code == 429
    # the wait is short, so the real user is not kept out for long
    clock.now += int(locked.headers["retry-after"])
    assert _good_login(demo_client).status_code == 200


def test_failures_outside_the_window_do_not_add_up(demo_client):
    clock = Clock()
    demo_client.app.state.auth.limiter.clock = clock
    for _ in range(4):
        _bad_login(demo_client)
    clock.now += 301
    for _ in range(4):
        assert _bad_login(demo_client).status_code == 401


def test_lockout_is_per_username(demo_client):
    demo_client.app.state.auth.limiter.clock = Clock()
    for _ in range(5):
        _bad_login(demo_client, "someone")
    assert _bad_login(demo_client, "someone").status_code == 429
    assert _good_login(demo_client).status_code == 200


def test_many_usernames_from_one_address_are_limited(demo_client):
    demo_client.app.state.auth.limiter.clock = Clock()
    codes = [_bad_login(demo_client, f"user{i}").status_code for i in range(30)]
    assert 429 in codes


# --- sessions follow the credentials --------------------------------------------------------


def test_changing_the_password_ends_old_sessions(make_settings):
    first = _prod_app(make_settings, admin_password="first-password", secret_key="k" * 32)
    with TestClient(first) as client:
        client.post("/login", json={"username": "admin", "password": "first-password"})
        assert client.get("/api/me").status_code == 200
        cookies = dict(client.cookies)
    new = _prod_app(make_settings, admin_password="second-password", secret_key="k" * 32)
    with TestClient(new) as client:
        client.cookies.update(cookies)
        assert client.get("/api/me").status_code == 401


def test_changing_the_secret_ends_old_sessions(make_settings):
    kw = {"admin_password": "first-password"}
    with TestClient(_prod_app(make_settings, secret_key="one" * 11, **kw)) as client:
        client.post("/login", json={"username": "admin", "password": "first-password"})
        cookies = dict(client.cookies)
    with TestClient(_prod_app(make_settings, secret_key="two" * 11, **kw)) as client:
        client.cookies.update(cookies)
        assert client.get("/api/me").status_code == 401


def test_a_cookie_replayed_after_logout_is_rejected(demo_client):
    demo_client.post("/login", json={"username": "admin", "password": "admin"})
    stolen = dict(demo_client.cookies)
    demo_client.post("/logout")
    demo_client.cookies.clear()
    demo_client.cookies.update(stolen)
    assert demo_client.get("/api/me").status_code == 401


def test_sessions_expire(demo_client):
    auth = demo_client.app.state.auth
    clock = Clock()
    auth.clock = clock
    demo_client.post("/login", json={"username": "admin", "password": "admin"})
    assert demo_client.get("/api/me").status_code == 200
    clock.now += SESSION_MAX_AGE + 1
    assert demo_client.get("/api/me").status_code == 401
