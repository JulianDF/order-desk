"""Login backoff, body limits, security headers, origin check, logout persistence, bind rule."""

import hashlib
import hmac
import json
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from order_desk.app import create_app
from order_desk.auth import ConfigError, LoginLimiter, check_credentials, resolve_settings
from order_desk.connectors.factory import Connectors, make_channels
from order_desk.http_limits import CONTENT_SECURITY_POLICY, DEFAULT_BODY_LIMIT, WEBHOOK_BODY_LIMIT
from order_desk.main import proxy_options
from order_desk.service.deps import run_now

STATIC = Path(__file__).resolve().parents[1] / "src" / "order_desk" / "web" / "static"
PASSWORD = "s3cret-pass-long"
SECRET = "k" * 32


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _prod(make_settings, **kw):
    from fakes import FakeErp

    settings = make_settings(
        erp_provider="priority", admin_password=PASSWORD, secret_key=SECRET, **kw
    )
    channels = make_channels(settings)
    connectors = Connectors(erp=FakeErp(), erp_name="fake", channels=channels, webhooks=channels)
    return create_app(settings, connectors=connectors, runner=run_now)


# --- login limiter ----------------------------------------------------------------------------


def test_limiter_survives_more_than_ten_thousand_keys():
    clock = Clock()
    limiter = LoginLimiter(clock=clock)
    for i in range(10_050):
        for _ in range(5):  # enough to set a wait for every pair
            limiter.record_failure(f"10.0.{i // 250}.{i % 250}", "admin")
    assert len(limiter) <= limiter.max_keys
    # still working: a new client is counted and slowed down
    for _ in range(5):
        limiter.record_failure("192.0.2.1", "admin")
    assert limiter.retry_after("192.0.2.1", "admin") > 0


def test_limiter_prunes_expired_keys():
    clock = Clock()
    limiter = LoginLimiter(clock=clock)
    for i in range(100):
        limiter.record_failure(f"10.0.0.{i}", "admin")
    clock.now += limiter.window + 1
    limiter.record_failure("192.0.2.1", "admin")
    assert len(limiter) == 2  # the pair and the address of the last failure


def test_limiter_keeps_no_user_name():
    limiter = LoginLimiter(clock=Clock())
    limiter.record_failure("192.0.2.1", "x" * 5000)
    assert all(len("".join(key)) < 120 for key in limiter._state)


def test_wait_grows_and_is_capped():
    clock = Clock()
    limiter = LoginLimiter(clock=clock)
    waits = []
    for _ in range(12):
        limiter.record_failure("192.0.2.1", "admin")
        waits.append(limiter.retry_after("192.0.2.1", "admin"))
        clock.now += waits[-1]  # wait it out, as a patient guesser would
    assert waits[:4] == [0, 0, 0, 0]
    assert waits[4] < waits[5] < waits[6]
    assert max(waits) <= limiter.max_delay + 1


def test_failures_from_another_address_do_not_lock_the_user_out(demo_client):
    limiter = demo_client.app.state.auth.limiter
    limiter.clock = Clock()
    for _ in range(20):
        limiter.record_failure("203.0.113.9", "admin")
    ok = demo_client.post("/login", json={"username": "admin", "password": "admin"})
    assert ok.status_code == 200


def test_check_credentials_compares_digests(make_settings):
    settings = resolve_settings(make_settings())
    assert check_credentials(settings, "admin", "admin")
    assert not check_credentials(settings, "admin", "admin" * 100)
    assert not check_credentials(settings, "ADMIN", "admin")


# --- body limits --------------------------------------------------------------------------------


def test_login_fields_have_a_maximum_length(demo_client):
    r = demo_client.post("/login", json={"username": "a" * 201, "password": "admin"})
    assert r.status_code == 422
    r = demo_client.post("/login", json={"username": "admin", "password": "p" * 1025})
    assert r.status_code == 422


def test_declared_oversized_login_body_is_refused(demo_client):
    body = json.dumps({"username": "admin", "password": "x" * (DEFAULT_BODY_LIMIT + 10)})
    r = demo_client.post("/login", content=body, headers={"content-type": "application/json"})
    assert r.status_code == 413


def test_chunked_oversized_body_is_refused_while_streaming(demo_client):
    def chunks():
        yield b'{"username": "admin", "password": "'
        for _ in range(DEFAULT_BODY_LIMIT // 1024 + 2):
            yield b"x" * 1024
        yield b'"}'

    r = demo_client.post("/login", content=chunks(), headers={"content-type": "application/json"})
    assert r.status_code == 413


def test_json_api_body_is_limited(demo_client):
    demo_client.post("/login", json={"username": "admin", "password": "admin"})
    big = {"name": "x" * (DEFAULT_BODY_LIMIT + 1)}
    assert demo_client.post("/api/brand", json=big).status_code == 413


def test_logo_upload_keeps_its_own_larger_limit(demo_client):
    demo_client.post("/login", json={"username": "admin", "password": "admin"})
    data = b"\x89PNG\r\n\x1a\n" + b"\0" * (DEFAULT_BODY_LIMIT * 2)
    r = demo_client.post("/api/brand/logo", files={"file": ("logo.png", data, "image/png")})
    assert r.status_code != 413  # reaches the route, which reads the image


def test_webhook_bodies_are_limited_without_connector_changes(make_settings):
    app = _prod(make_settings, webform_secret="form-secret")
    with TestClient(app) as client:
        small = client.post("/webhooks/web", content=b"x" * (DEFAULT_BODY_LIMIT * 2))
        assert small.status_code != 413  # webhooks allow more than the API

        def chunks():
            for _ in range(WEBHOOK_BODY_LIMIT // 65536 + 2):
                yield b"x" * 65536

        assert client.post("/webhooks/web", content=chunks()).status_code == 413
        big = b"x" * (WEBHOOK_BODY_LIMIT + 1)
        assert client.post("/webhooks/web", content=big).status_code == 413


def test_a_signed_webhook_under_the_limit_still_works(make_settings):
    app = _prod(make_settings, webform_secret="form-secret", webform_require_timestamp=False)
    body = json.dumps({"name": "B", "email": "b@shop.example", "message": "hello"}).encode()
    sig = "sha256=" + hmac.new(b"form-secret", body, hashlib.sha256).hexdigest()
    with TestClient(app) as client:
        r = client.post("/webhooks/web", content=body, headers={"X-Signature-256": sig})
    assert r.status_code == 200, r.text


# --- security headers ---------------------------------------------------------------------------


@pytest.mark.parametrize("path", ["/login", "/healthz", "/static/app.js", "/brand.css"])
def test_security_headers_on_every_response(demo_client, path):
    r = demo_client.get(path)
    assert r.headers["content-security-policy"] == CONTENT_SECURITY_POLICY
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["referrer-policy"] == "same-origin"
    assert r.headers["x-frame-options"] == "DENY"
    assert "strict-transport-security" not in r.headers  # demo mode: cookie not Secure


def test_errors_carry_the_headers_too(demo_client):
    r = demo_client.post("/login", content=b"x" * (DEFAULT_BODY_LIMIT + 1))
    assert r.status_code == 413
    assert r.headers["x-frame-options"] == "DENY"


def test_logo_keeps_its_stricter_policy(demo_client):
    r = demo_client.get("/brand/logo")
    assert r.headers["content-security-policy"] == "default-src 'none'; sandbox"


def test_hsts_when_the_cookie_is_secure(make_settings):
    with TestClient(_prod(make_settings)) as client:
        assert client.get("/healthz").headers["strict-transport-security"].startswith("max-age=")


def test_pages_need_nothing_the_policy_blocks():
    """No inline script or style, no event handler attributes, no outside or data: sources."""
    for name in ("index.html", "login.html"):
        page = (STATIC / name).read_text(encoding="utf-8")
        assert not re.search(r"<script(?![^>]*\bsrc=)", page), name
        assert "<style" not in page and "style=" not in page, name
        assert not re.search(r"\son[a-z]+=", page), name
        assert not re.search(r"(src|href)=\"(https?:|//|data:)", page), name
    for name in ("app.js", "login.js", "api.js", "html.js", "format.js"):
        script = (STATIC / name).read_text(encoding="utf-8")
        assert "style=" not in script and "eval(" not in script, name


def test_logged_in_page_loads_with_the_policy(demo_client):
    demo_client.post("/login", json={"username": "admin", "password": "admin"})
    page = demo_client.get("/")
    assert page.status_code == 200
    for src in re.findall(r'(?:src|href)="(/[^"]+)"', page.text):
        assert demo_client.get(src).status_code == 200, src


# --- origin check behind a proxy ----------------------------------------------------------------


def test_public_origin_is_used_for_the_origin_check(make_settings):
    app = _prod(make_settings, public_origin="https://orders.example.com")
    with TestClient(app) as client:
        login = {"username": "admin", "password": PASSWORD}
        # a proxy that rewrote Host: the browser's Origin is the public one
        ok = client.post("/login", json=login, headers={"Origin": "https://orders.example.com"})
        assert ok.status_code == 200
        other = client.post("/login", json=login, headers={"Origin": "https://testserver"})
        assert other.status_code == 403


def test_bad_public_origin_is_a_config_error(make_settings):
    with pytest.raises(ConfigError, match="PUBLIC_ORIGIN"):
        _prod(make_settings, public_origin="orders.example.com/app")


# --- logout survives a restart ------------------------------------------------------------------


def test_logout_holds_across_a_restart(make_settings):
    settings = make_settings(demo_mode_setting="true", secret_key="s" * 32)
    with TestClient(create_app(settings)) as client:
        client.post("/login", json={"username": "admin", "password": "admin"})
        stolen = dict(client.cookies)
        client.post("/logout")
    with TestClient(create_app(settings)) as client:  # a new process on the same database
        client.cookies.update(stolen)
        assert client.get("/api/me").status_code == 401


def test_a_session_not_logged_out_survives_a_restart(make_settings):
    settings = make_settings(demo_mode_setting="true", secret_key="s" * 32)
    with TestClient(create_app(settings)) as client:
        client.post("/login", json={"username": "admin", "password": "admin"})
        kept = dict(client.cookies)
    with TestClient(create_app(settings)) as client:
        client.cookies.update(kept)
        assert client.get("/api/me").status_code == 200


def test_expired_revocations_are_pruned(demo_client):
    from order_desk.store.sessions import RevokedSessionRow

    auth = demo_client.app.state.auth
    clock = Clock()
    auth.clock = clock
    for _ in range(3):
        demo_client.post("/login", json={"username": "admin", "password": "admin"})
        demo_client.post("/logout")
    clock.now += 13 * 3600
    demo_client.post("/login", json={"username": "admin", "password": "admin"})
    demo_client.post("/logout")
    with demo_client.app.state.session_factory() as db:
        assert db.query(RevokedSessionRow).count() == 1


# --- the demo login is not served to the network ------------------------------------------------


def test_factory_path_refuses_a_public_published_bind(make_settings):
    with pytest.raises(ConfigError, match="ADMIN_PASSWORD"):
        create_app(make_settings(published_bind="0.0.0.0:8000"))


def test_default_demo_login_is_refused_on_a_network_address(make_settings):
    app = create_app(make_settings())
    with TestClient(app, base_url="http://192.168.1.5") as client:
        assert client.get("/login").status_code == 403
    with TestClient(app, base_url="http://127.0.0.1") as client:
        assert client.get("/login").status_code == 200


def test_own_password_demo_is_served_on_a_network_address(make_settings):
    app = create_app(make_settings(demo_mode_setting="true", admin_password="my-own-pass"))
    with TestClient(app, base_url="http://192.168.1.5") as client:
        assert client.get("/login").status_code == 200


# --- proxy addresses ----------------------------------------------------------------------------


def test_proxy_headers_are_off_unless_proxies_are_trusted():
    assert proxy_options("") == {"proxy_headers": False}
    assert proxy_options(" 10.0.0.2 , 10.1.0.0/16 ") == {
        "proxy_headers": True,
        "forwarded_allow_ips": "10.0.0.2,10.1.0.0/16",
    }


def test_main_passes_trusted_proxies_to_uvicorn(monkeypatch, tmp_path):
    from order_desk.main import main

    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("FORWARDED_ALLOW_IPS", "172.18.0.1")
    served = []
    monkeypatch.setattr("order_desk.main.uvicorn.run", lambda *a, **k: served.append(k))
    main(["--host", "127.0.0.1"])
    assert served[0]["forwarded_allow_ips"] == "172.18.0.1" and served[0]["proxy_headers"]


@pytest.mark.parametrize("value", ["proxy.local", "10.0.0.1/8", "*,10.0.0.1"])
def test_bad_forwarded_allow_ips_is_a_config_error(make_settings, value):
    with pytest.raises(ConfigError, match="FORWARDED_ALLOW_IPS"):
        create_app(make_settings(forwarded_allow_ips=value))
