"""The admin from the environment and the clerks the admin adds, signed HTTP-only session
cookie, CSRF guard and login backoff."""

import hashlib
import hmac
import ipaddress
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import urlsplit

from fastapi import HTTPException, Request
from sqlalchemy.orm import Session, sessionmaker
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from order_desk.accounts import ROLE_ADMIN, ROLE_CLERK, Accounts, burn_time, session_token
from order_desk.config import DEMO_PASSWORD, ConfigError, Settings, validate_settings
from order_desk.db import read_session
from order_desk.store import sessions as session_store
from order_desk.store import users as user_store
from order_desk.store.users import UserRow

# ConfigError lives in config.py; connectors and tests import it from here too.

DEMO_USERNAME = "admin"
CSRF_HEADER = "x-requested-with"
CSRF_VALUE = "order-desk"
SESSION_MAX_AGE = 60 * 60 * 12
MIN_SECRET_KEY_LENGTH = 32
MIN_ADMIN_PASSWORD_LENGTH = 12


def resolve_settings(settings: Settings) -> Settings:
    """Fill demo defaults, or refuse unsafe configuration outside demo mode."""
    validate_settings(settings)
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
    elif len(settings.admin_password) < MIN_ADMIN_PASSWORD_LENGTH:
        problems.append(f"ADMIN_PASSWORD must be at least {MIN_ADMIN_PASSWORD_LENGTH} characters")
    if not settings.secret_key:
        problems.append("SECRET_KEY must be set")
    elif len(settings.secret_key) < MIN_SECRET_KEY_LENGTH:
        problems.append(
            f"SECRET_KEY must be at least {MIN_SECRET_KEY_LENGTH} characters (for example the "
            'output of python -c "import secrets; print(secrets.token_urlsafe(32))")'
        )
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


def is_loopback(host: str) -> bool:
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


def serves_default_demo_login(settings: Settings) -> bool:
    return settings.demo_mode and uses_default_login(settings)


def check_bind(settings: Settings, host: str) -> None:
    """Refuse to serve the default demo login to the network.

    In Docker the process listens on 0.0.0.0 by design, and Compose passes PUBLISHED_BIND (the
    host side of the port mapping) so the check looks at where the port is really published.
    `main()` checks the --host it binds. An app started by another server (for example
    `uvicorn --factory`) is checked against PUBLISHED_BIND here when it is set, and otherwise
    per request by `DemoLoopbackMiddleware`.
    """
    if not serves_default_demo_login(settings):
        return
    exposed = _publish_host(settings.published_bind) if settings.published_bind.strip() else host
    if is_loopback(exposed):
        return
    raise ConfigError(
        "Refusing to serve demo mode with the default login (admin / admin) on "
        f"{exposed or '0.0.0.0'}. Set DEMO_MODE=true and ADMIN_PASSWORD to your own value, or "
        "bind to 127.0.0.1."
    )


def _digest(value: str) -> bytes:
    return hashlib.sha256(value.encode()).digest()


def check_credentials(settings: Settings, username: str, password: str) -> bool:
    """Constant-time comparison of fixed-length digests, so neither the time nor the length of
    the comparison depends on the stored values; both fields are always evaluated."""
    user_ok = hmac.compare_digest(_digest(username), _digest(settings.admin_username))
    pass_ok = hmac.compare_digest(_digest(password), _digest(settings.admin_password))
    return user_ok and pass_ok


class LoginLimiter:
    """Growing delay after failed logins, per client address and user name, and a cap per address.

    The first `free_failures` failures of an address and user name cost nothing. After that,
    each failure makes the next try wait twice as long as the one before, from `base_delay` up to
    `max_delay` seconds, so a guesser gets a handful of tries a minute while the real user, once
    the wait is over, logs in at once (a wait never grows past `max_delay`). Failures are
    forgotten after `window` seconds without one. A wider cap on the address alone stops one
    client trying many user names: `address_max_failures` failures lock the address for
    `address_lockout` seconds.

    Keys hold a digest of the user name, never the name itself, and at most `max_keys` keys are
    kept: expired ones are pruned regularly, and past the cap the least recently used go first.
    State is per process. Behind a reverse proxy, set FORWARDED_ALLOW_IPS so each client is
    counted by its own address rather than the proxy's.
    """

    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        free_failures: int = 5,
        base_delay: float = 2.0,
        max_delay: float = 30.0,
        window: float = 300.0,
        address_max_failures: int = 25,
        address_lockout: float = 60.0,
        max_keys: int = 10_000,
    ) -> None:
        self.clock = clock
        self.free_failures = free_failures
        self.base_delay = base_delay
        self.max_delay = max_delay
        self.window = window
        self.address_max_failures = address_max_failures
        self.address_lockout = address_lockout
        self.max_keys = max_keys
        # key -> [failures, last failure, blocked until]; ordered by last use.
        self._state: dict[tuple[str, ...], list[float]] = {}

    @staticmethod
    def _keys(address: str, username: str) -> list[tuple[str, ...]]:
        address = address[:64]
        user = hashlib.sha256(username.strip().lower().encode()).hexdigest()[:32]
        return [("pair", address, user), ("address", address)]

    def retry_after(self, address: str, username: str) -> int:
        """Seconds the client must wait, 0 when it may try."""
        now = self.clock()
        wait = 0.0
        for key in self._keys(address, username):
            state = self._state.get(key)
            if state is not None and state[2] > now:
                wait = max(wait, state[2] - now)
        return int(wait) + 1 if wait else 0

    def record_failure(self, address: str, username: str) -> None:
        now = self.clock()
        self._prune(now)
        for key in self._keys(address, username):
            state = self._state.pop(key, None)
            if state is None or now - state[1] > self.window:
                state = [0, now, 0.0]
            state[0] += 1
            state[1] = now
            if key[0] == "pair" and state[0] >= self.free_failures:
                extra = state[0] - self.free_failures
                state[2] = now + min(self.base_delay * 2 ** min(extra, 32), self.max_delay)
            elif key[0] == "address" and state[0] >= self.address_max_failures:
                state[2] = now + self.address_lockout
            self._state[key] = state  # re-inserted last: the most recently used
        while len(self._state) > self.max_keys:
            del self._state[next(iter(self._state))]

    def record_success(self, address: str, username: str) -> None:
        self._state.pop(self._keys(address, username)[0], None)

    def _prune(self, now: float) -> None:
        """Drop expired keys. Keys are ordered by their last failure, so the expired ones are
        at the front and this stops at the first live one: cheap enough for every call."""
        while self._state:
            key = next(iter(self._state))
            last, until = self._state[key][1], self._state[key][2]
            if now - last <= self.window or until > now:
                break
            del self._state[key]

    def __len__(self) -> int:
        return len(self._state)


@dataclass(frozen=True)
class Principal:
    """Who is logged in: the admin from the environment, or a clerk added by the admin."""

    username: str
    role: str
    user_id: int | None = None  # None for the environment admin

    @property
    def is_admin(self) -> bool:
        return self.role == ROLE_ADMIN


class AuthState:
    """Per-app session checks: credential-bound token, logout recorded in the database, login
    backoff."""

    def __init__(
        self,
        settings: Settings,
        session_factory: sessionmaker[Session],
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.settings = settings
        self.session_factory = session_factory
        self.clock = clock
        self.limiter = LoginLimiter()
        self.accounts = Accounts(settings.admin_username)

    def credential_token(self) -> str:
        """The admin's token, derived from the username, password and secret: changing any of
        them ends the admin's sessions."""
        material = f"{self.settings.admin_username}\0{self.settings.admin_password}".encode()
        return hmac.new(self.settings.secret_key.encode(), material, hashlib.sha256).hexdigest()

    def authenticate(self, username: str, password: str) -> tuple[Principal, UserRow | None] | None:
        """The principal for these credentials, or None.

        The admin is compared exactly as before (digests of the fields, both always
        evaluated). Every path, admin, clerk, wrong password, inactive or unknown user name,
        costs one scrypt run, so the time does not tell which user names exist.
        """
        user_ok = hmac.compare_digest(_digest(username), _digest(self.settings.admin_username))
        if user_ok:
            burn_time(password)
            pass_ok = hmac.compare_digest(_digest(password), _digest(self.settings.admin_password))
            if not pass_ok:
                return None
            return Principal(self.settings.admin_username, ROLE_ADMIN), None
        with read_session(self.session_factory) as db:
            row = self.accounts.authenticate(db, username, password)
        if row is None:
            return None
        return Principal(row.username, ROLE_CLERK, row.id), row

    def start(self, session: dict, principal: Principal, row: UserRow | None = None) -> None:
        session.clear()
        session["user"] = principal.username
        session["role"] = principal.role
        if principal.is_admin:
            session["ct"] = self.credential_token()
        else:
            assert row is not None
            session["uid"] = principal.user_id
            session["ct"] = session_token(self.settings.secret_key, row)
        session["sid"] = secrets.token_urlsafe(16)
        session["iat"] = int(self.clock())

    def user(self, session: dict) -> Principal | None:
        user = session.get("user")
        if not user:
            return None
        if self.clock() - float(session.get("iat", 0)) > SESSION_MAX_AGE:
            return None
        sid = str(session.get("sid", ""))
        if not sid:
            return None
        role = session.get("role")
        presented = str(session.get("ct", "")).encode()
        # A read session: checking every request must not take SQLite's write lock.
        with read_session(self.session_factory) as db:
            if session_store.is_revoked(db, sid):
                return None
            if role == ROLE_ADMIN:
                if not hmac.compare_digest(presented, self.credential_token().encode()):
                    return None
                return Principal(str(user), ROLE_ADMIN)
            if role != ROLE_CLERK or not isinstance(session.get("uid"), int):
                return None
            row = user_store.get(db, session["uid"])
            if row is None or not row.active or row.role != ROLE_CLERK:
                return None
            expected = session_token(self.settings.secret_key, row)
            if not hmac.compare_digest(presented, expected.encode()):
                return None
            return Principal(row.username, ROLE_CLERK, row.id)

    def end(self, session: dict) -> None:
        sid = session.get("sid")
        if sid:
            now = self.clock()
            expires = float(session.get("iat", now)) + SESSION_MAX_AGE
            with self.session_factory() as db:
                session_store.revoke(db, str(sid), max(expires, now), now)
        session.clear()


def current_principal(request: Request) -> Principal | None:
    return request.app.state.auth.user(request.session)


def current_user(request: Request) -> str | None:
    principal = current_principal(request)
    return principal.username if principal else None


def require_principal(request: Request) -> Principal:
    """API dependency: 401 when not logged in."""
    principal = current_principal(request)
    if principal is None:
        raise HTTPException(status_code=401, detail="Not authenticated")
    return principal


def require_user(request: Request) -> str:
    """The logged-in user name; 401 when not logged in."""
    return require_principal(request).username


def require_admin(request: Request) -> Principal:
    """API dependency: 401 when not logged in, 403 for a clerk."""
    principal = require_principal(request)
    if not principal.is_admin:
        raise HTTPException(status_code=403, detail="Only the admin can do this")
    return principal


def _origin(url: str) -> tuple[str, str]:
    parts = urlsplit(url.strip())
    return parts.scheme.lower(), parts.netloc.lower()


class CsrfMiddleware:
    """Unsafe methods need the custom header and, if the browser says so, a same-origin source.

    A custom header cannot be sent cross-origin without a CORS preflight, which this app never
    approves. `Origin` and `Sec-Fetch-Site` are checked as a second layer: `Origin` is compared
    with PUBLIC_ORIGIN when it is set, otherwise with the Host header (so a reverse proxy must
    then forward the original Host). Webhooks are exempt: they are authenticated by signature,
    not by cookie.
    """

    SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

    def __init__(self, app: ASGIApp, public_origin: str = "") -> None:
        self.app = app
        self.public_origin = _origin(public_origin) if public_origin.strip() else None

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

    def _problem(self, headers: dict[str, str]) -> str | None:
        if headers.get(CSRF_HEADER) != CSRF_VALUE:
            return "Missing X-Requested-With header"
        site = headers.get("sec-fetch-site")
        if site is not None and site != "same-origin":
            return "Cross-site request refused"
        origin = headers.get("origin")
        if origin is None:
            return None
        if self.public_origin is not None:
            if _origin(origin) != self.public_origin:
                return "Cross-origin request refused"
        elif urlsplit(origin).netloc.lower() != headers.get("host", "").lower():
            return "Cross-origin request refused"
        return None
