"""Application factory."""

import html
import logging
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import timedelta
from functools import partial
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from starlette.middleware.sessions import SessionMiddleware
from starlette.staticfiles import StaticFiles

from order_desk.accounts import retire_demo_accounts
from order_desk.api import api_router, install_error_handlers
from order_desk.auth import (
    SESSION_MAX_AGE,
    AuthState,
    CsrfMiddleware,
    check_bind,
    cookie_secure,
    current_user,
    require_admin,
    require_user,
    resolve_settings,
    serves_default_demo_login,
    uses_default_login,
)
from order_desk.brand import brand_router
from order_desk.config import Settings, get_settings
from order_desk.connectors.factory import Connectors, build_connectors
from order_desk.db import make_engine, make_session_factory
from order_desk.domain import InboundMessage
from order_desk.http_limits import (
    BodySizeLimitMiddleware,
    DemoLoopbackMiddleware,
    SecurityHeadersMiddleware,
)
from order_desk.migrations import upgrade_database
from order_desk.service import drafting, erp_sync, intake
from order_desk.service.catalog_links import catalog_links_from_settings
from order_desk.service.deps import Deps, Runner
from order_desk.store.tables import RequestRow

STATIC_DIR = Path(__file__).parent / "web" / "static"
DEFAULT_PREFIX = "R-"

log = logging.getLogger(__name__)

# Pages and scripts are revalidated on every load, so a new version is never stale.
_PAGE_HEADERS = {"Cache-Control": "no-cache"}


class _StaticFiles(StaticFiles):
    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-cache"
        return response


class LoginBody(BaseModel):
    username: str = Field(max_length=200)
    password: str = Field(max_length=1024)


def requeue_pending_drafts(deps: Deps) -> list[str]:
    """Queue again the drafts a stopped process left unfinished: the queue is in memory."""
    with deps.session() as session:
        ids = list(session.scalars(select(RequestRow.id).where(RequestRow.drafting == "pending")))
    for request_id in ids:
        deps.runner(partial(drafting.draft_in_background, deps, request_id))
    if ids:
        log.info("Re-queued %d unfinished AI drafts", len(ids))
    return ids


def create_app(
    settings: Settings | None = None,
    *,
    connectors: Connectors | None = None,
    runner: Runner | None = None,
) -> FastAPI:
    """Build the app. Raises ConfigError when the configuration is unsafe or incomplete.

    `connectors` and `runner` let tests swap in fakes and run drafting synchronously.
    Nothing here calls the ERP; the catalog is read at startup and fails soft.
    """
    settings = resolve_settings(settings or get_settings())
    if settings.published_bind.strip():
        check_bind(settings, "")  # main() checks its --host; this covers other servers
    prefix = settings.request_id_prefix.strip()
    engine = make_engine(settings)
    session_factory = make_session_factory(engine)

    demo = None
    if connectors is None and settings.demo_mode:
        from order_desk.service.demo import Demo, DemoData, find_demo_dir

        demo = Demo(session_factory, DemoData.load(find_demo_dir()))
        connectors = Connectors(
            erp=demo.erp, erp_name="simulated", channels=demo.channels, extractor=demo.extractor
        )
        prefix = prefix or demo.data.prefix
    connectors = connectors or build_connectors(settings)

    executor = None
    if runner is None:
        executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="drafting")
        runner = executor.submit
    deps = Deps(
        engine=engine,
        session_factory=session_factory,
        erp=connectors.erp,
        erp_name=connectors.erp_name,
        channels=connectors.channels,
        extractor=connectors.extractor,
        runner=runner,
        max_qty=settings.max_line_qty,
        stock_max_age=settings.stock_max_age,
        request_prefix=prefix or DEFAULT_PREFIX,
        demo_mode=demo is not None,
        currency=settings.currency,
        catalog_links=catalog_links_from_settings(settings),
        handoff_retry_wait=timedelta(seconds=max(settings.handoff_retry_wait_seconds, 0)),
    )
    deps.intake_policy = intake.IntakePolicy.from_settings(settings)
    if demo is not None:
        deps.extra_actions = partial(demo.extra_actions, deps)
        if not deps.intake_policy.phone_country_code and demo.data.phone_country_code:
            deps.intake_policy = replace(
                deps.intake_policy, phone_country_code=demo.data.phone_country_code
            )

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        upgrade_database(engine)
        if demo is not None:
            demo.seed_if_empty(deps)
        else:
            with deps.session() as session:
                removed = retire_demo_accounts(session, deps.clock())
            if removed:
                log.warning(
                    "Removed %d account(s) made in demo mode: this database was seeded by demo "
                    "mode and is now started outside it.",
                    len(removed),
                )
            erp_sync.sync_catalog(deps)  # fails soft: logged, shown on Connections
        requeue_pending_drafts(deps)
        yield
        if executor is not None:
            executor.shutdown(wait=True)
        engine.dispose()

    # The interactive API docs and the schema are not served: the app is not a public API.
    if settings.demo_mode:
        login_text = (
            "Login is admin / admin"
            if uses_default_login(settings)
            else "Login is the configured ADMIN_USERNAME and ADMIN_PASSWORD"
        )
        log.warning(
            "DEMO MODE: sample data, a simulated ERP and simulated channels. %s. "
            "Do not expose this to a network.",
            login_text,
        )

    app = FastAPI(
        title="Order desk", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None
    )
    app.state.settings = settings
    app.state.auth = AuthState(settings, session_factory)
    app.state.engine = engine
    app.state.session_factory = session_factory
    app.state.deps = deps
    app.state.demo = demo
    app.add_middleware(
        SessionMiddleware,
        secret_key=settings.secret_key,
        session_cookie="order_desk_session",
        same_site="lax",
        https_only=cookie_secure(settings),
        max_age=SESSION_MAX_AGE,
    )
    # Each middleware added wraps the ones before it, so the last one added runs first.
    app.add_middleware(CsrfMiddleware, public_origin=settings.public_origin)
    if serves_default_demo_login(settings) and not settings.published_bind.strip():
        app.add_middleware(DemoLoopbackMiddleware)
    app.add_middleware(BodySizeLimitMiddleware)
    app.add_middleware(SecurityHeadersMiddleware, hsts=cookie_secure(settings))
    install_error_handlers(app)
    app.include_router(api_router(demo=demo is not None))
    app.include_router(brand_router(settings.data_dir, require_user, require_admin))

    def ingest(message: InboundMessage) -> None:
        """Called by a webhook after it verified the signature: store now, draft later."""
        result = intake.ingest(deps, message)
        if result.needs_draft:
            deps.runner(partial(drafting.draft_in_background, deps, result.request_id))

    # Webhooks are not behind the login: each connector verifies the provider's signature.
    for channel, connector in connectors.webhooks.items():
        app.include_router(connector.router(ingest), prefix=f"/webhooks/{channel}")

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/login", response_class=HTMLResponse)
    def login_page() -> HTMLResponse:
        page = (STATIC_DIR / "login.html").read_text(encoding="utf-8")
        hint = ""
        if settings.demo_mode and uses_default_login(settings):
            hint = (
                "Demo mode. Username: "
                f"<strong>{html.escape(settings.admin_username)}</strong>, password: "
                f"<strong>{html.escape(settings.admin_password)}</strong>"
            )
        return HTMLResponse(page.replace("<!--DEMO_HINT-->", hint), headers=_PAGE_HEADERS)

    @app.post("/login")
    def login(body: LoginBody, request: Request) -> dict[str, str]:
        auth = request.app.state.auth
        address = request.client.host if request.client else ""
        # A client that must wait is answered before any password is hashed, so a flood costs
        # nothing. The limiter keys on the address and the typed name only, never on whether
        # the account exists, so the 429 is the same for every name.
        wait = auth.limiter.retry_after(address, body.username)
        if wait:
            raise HTTPException(
                status_code=429,
                detail="Too many failed logins. Try again later.",
                headers={"Retry-After": str(wait)},
            )
        found = auth.authenticate(body.username, body.password)
        if found is None:
            auth.limiter.record_failure(address, body.username)
            raise HTTPException(status_code=401, detail="Invalid username or password")
        auth.limiter.record_success(address, body.username)
        principal, row = found
        auth.start(request.session, principal, row)
        return {"username": principal.username, "role": principal.role}

    @app.post("/logout")
    def logout(request: Request) -> JSONResponse:
        request.app.state.auth.end(request.session)
        return JSONResponse({"ok": True})

    @app.get("/")
    def index(request: Request) -> Response:
        if current_user(request) is None:
            return RedirectResponse("/login", status_code=303)
        return HTMLResponse(
            (STATIC_DIR / "index.html").read_text(encoding="utf-8"), headers=_PAGE_HEADERS
        )

    app.mount("/static", _StaticFiles(directory=STATIC_DIR), name="static")
    return app
