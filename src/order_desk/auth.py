"""Single admin user, signed HTTP-only session cookie, CSRF guard and login backoff."""

import hashlib
import hmac
import ipaddress
import secrets
import time
from collections.abc import Callable
from urllib.parse import urlsplit

from fastapi import HTTPException, Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from order_desk.config import Settings

DEMO_USERNAME = "admin"
DEMO_PASSWORD = "admin"
CSRF_HEADER = "x-requested-with"
CSRF_VALUE = "order-desk"
SESSION_MAX_AGE = 60 * 60 * 12

# Variables that do nothing while the app is in demo mode (see Settings.demo_mode).
_CONNECTOR_VARIABLES = (
    "llm_model", "llm_base_url", "priority_base_url", "priority_username", "priority_password",
    "priority_token", "priority_app_id", "priority_app_key", "smtp_host", "smtp_username",
    "smtp_password", "smtp_from",
)  # fmt: skip


class ConfigError(Exception):
    """The configuration is not safe to start with."""


def resolve_settings(settings: Settings) -> Settings:
    """Fill demo defaults, or refuse unsafe configuration outside demo mode."""
    currency = settings.currency.strip().upper()
    if currency and not (len(currency) == 3 and currency.isascii() and currency.isalpha()):
        raise ConfigError("CURRENCY must be a three-letter ISO 4217 code such as ILS, USD or EUR.")
    if settings.cookie_secure.strip().lower() not in ("", "true", "false"):
        raise ConfigError("COOKIE_SECURE must be empty, true or false.")
    if settings.demo_mode:
        return settings.model_copy(
            update={
                "currency": currency or "ILS",
                "admin_username": settings.admin_username or DEMO_USERNAME,
                "admin_password": settings.admin_password or DEMO_PASSWORD,
                "secret_key": settings.secret_key or secrets.token_urlsafe(32),
            }
        )
    problems = []
    if not settings.admin_password or settings.admin_password == DEMO_PASSWORD:
        problems.append("ADMIN_PASSWORD must be set and must not be 'admin'")
    if not settings.secret_key:
        problems.append("SECRET_KEY must be set")
    if not settings.erp_provider.strip():
        problems.append(
            "ERP_PROVIDER must be set (for example priority), because the order desk cannot "
            "price or create orders without an ERP. A model key alone does not start it"
        )
    if problems:
        raise ConfigError("Refusing to start outside demo mode: " + "; ".join(problems) + ".")
    return settings.model_copy(
        update={"currency": currency, "admin_username": settings.admin_username or DEMO_USERNAME}
    )


def uses_default_login(settings: Settings) -> bool:
    """True while the well-known demo password is the one that opens the app."""
    return settings.admin_password == DEMO_PASSWORD


def cookie_secure(settings: Settings) -> bool:
    """COOKIE_SECURE: empty means automatic (off in demo mode, on otherwise)."""
    value = settings.cookie_secure.strip().lower()
    if value:
        return value == "true"
    return not settings.demo_mode


def ignored_connector_variables(settings: Settings) -> list[str]:
    """Connector variables that are set although the app stays in demo mode."""
    if not settings.demo_mode:
        return []
    return [name.upper() for name in _CONNECTOR_VARIABLES if str(getattr(settings, name)).strip()]


def _is_loopback(host: str) -> bool:
    host = host.strip().strip("[]")
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _publish_host(binding: str) -> str:
    """Host part of a Compose port binding such as 127.0.0.1:8000, [::1]:8000 or 8000."""
    binding = binding.strip()
    if binding.startswith("["):
        return binding[1:].partition("]")[0]
    if binding.count(":") == 1:
        return binding.partition(":")[0]
    return ""  # a bare port publishes on every interface


def check_bind(settings: Settings, host: str) -> None:
    """Refuse to serve the default demo login to the network.

    In Docker the process listens on 0.0.0.0 by design, and Compose passes PUBLISHED_BIND (the
    host side of the port mapping) so the check looks at where the port is really published.
    """
    if not (settings.demo_mode and uses_default_login(settings)):
        return
    exposed = _publish_host(settings.published_bind) if settings.published_bind.strip() else host
    if _is_loopback(exposed):
        return
    raise ConfigError(
        "Refusing to serve demo mode with the default login (admin / admin) on "
        f"{exposed or '0.0.0.0'}. Set ADMIN_PASSWORD to your own value, or bind to 127.0.0.1."
    )


def check_credentials(settings: Settings, username: str, password: str) -> bool:
    """Constant-time comparison of both fields; both are always evaluated."""
    user_ok = secrets.compare_digest(username.encode(), settings.admin_username.encode())
    pass_ok = secrets.compare_digest(password.encode(), settings.admin_password.encode())
    return user_ok and pass_ok


class LoginLimiter:
    """In-memory backoff on failed logins, per client address and username.

    `max_failures` failures within `window` seconds lock that key for `lockout` seconds. A
    second, wider limit on the address alone stops one client trying many user names. State is
    per process and is lost on restart. Behind a reverse proxy every client shares the proxy's
    address, so the address-only limit is deliberately generous.
    """

    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        max_failures: int = 5,
        window: float = 300.0,
        lockout: float = 60.0,
        address_max_failures: int = 25,
    ) -> None:
        self.clock = clock
        self.window = window
        self.lockout = lockout
        self._limits = {"pair": max_failures, "address": address_max_failures}
        self._failures: dict[tuple, list[float]] = {}
        self._locked: dict[tuple, float] = {}

    def _keys(self, address: str, username: str) -> list[tuple]:
        return [("pair", address, username.strip().lower()), ("address", address)]

    def retry_after(self, address: str, username: str) -> int:
        """Seconds the client must wait, 0 when it may try."""
        now = self.clock()
        wait = 0.0
        for key in self._keys(address, username):
            until = self._locked.get(key)
            if until is not None:
                if until <= now:
                    del self._locked[key]
                else:
                    wait = max(wait, until - now)
        return int(wait) + 1 if wait else 0

    def record_failure(self, address: str, username: str) -> None:
        now = self.clock()
        if len(self._failures) > 10_000:
            self._failures = {k: v for k, v in self._failures.items() if v[-1] > now - self.window}
        for key in self._keys(address, username):
            recent = [t for t in self._failures.get(key, []) if t > now - self.window]
            recent.append(now)
            self._failures[key] = recent
            if len(recent) >= self._limits[key[0]]:
                self._locked[key] = now + self.lockout
                self._failures[key] = []

    def record_success(self, address: str, username: str) -> None:
        self._failures.pop(self._keys(address, username)[0], None)


class AuthState:
    """Per-app session checks: credential-bound token, server-side logout, login backoff."""

    def __init__(self, settings: Settings, clock: Callable[[], float] = time.time) -> None:
        self.settings = settings
        self.clock = clock
        self.limiter = LoginLimiter()
        self._revoked: dict[str, float] = {}

    def credential_token(self) -> str:
        """Derived from the username, password and secret: changing any of them ends sessions."""
        material = f"{self.settings.admin_username}\0{self.settings.admin_password}".encode()
        return hmac.new(self.settings.secret_key.encode(), material, hashlib.sha256).hexdigest()

    def start(self, session: dict) -> None:
        session.clear()
        session["user"] = self.settings.admin_username
        session["ct"] = self.credential_token()
        session["sid"] = secrets.token_urlsafe(16)
        session["iat"] = int(self.clock())

    def user(self, session: dict) -> str | None:
        user = session.get("user")
        if not user or not secrets.compare_digest(
            str(session.get("ct", "")).encode(), self.credential_token().encode()
        ):
            return None
        if self.clock() - float(session.get("iat", 0)) > SESSION_MAX_AGE:
            return None
        if session.get("sid") in self._revoked:
            return None
        return str(user)

    def end(self, session: dict) -> None:
        now = self.clock()
        self._revoked = {k: t for k, t in self._revoked.items() if t > now}
        if session.get("sid"):
            self._revoked[session["sid"]] = now + SESSION_MAX_AGE
        session.clear()


def current_user(request: Request) -> str | None:
    return request.app.state.auth.user(request.session)


def require_user(request: Request) -> str:
    """API dependency: 401 when not logged in."""
    user = current_user(request)
    if user is None:
        raise HTTPException(status_code=401, detail="Not authenticated")
    return user


class CsrfMiddleware:
    """Unsafe methods need the custom header and, if the browser says so, a same-origin source.

    A custom header cannot be sent cross-origin without a CORS preflight, which this app never
    approves. `Origin` and `Sec-Fetch-Site` are checked as a second layer. Webhooks are exempt:
    they are authenticated by signature, not by cookie.
    """

    SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] in self.SAFE_METHODS:
            await self.app(scope, receive, send)
            return
        if scope["path"].startswith("/webhooks/"):
            await self.app(scope, receive, send)
            return
        headers = {k.decode("latin-1"): v.decode("latin-1") for k, v in scope["headers"]}
        problem = self._problem(headers)
        if problem:
            response = JSONResponse({"detail": problem}, status_code=403)
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)

    @staticmethod
    def _problem(headers: dict[str, str]) -> str | None:
        if headers.get(CSRF_HEADER) != CSRF_VALUE:
            return "Missing X-Requested-With header"
        site = headers.get("sec-fetch-site")
        if site is not None and site != "same-origin":
            return "Cross-site request refused"
        origin = headers.get("origin")
        if origin is not None and urlsplit(origin).netloc != headers.get("host", ""):
            return "Cross-origin request refused"
        return None
