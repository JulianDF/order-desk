"""Application factory."""

import html
import logging
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import timedelta
from functools import partial
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from pydantic import BaseModel
from starlette.middleware.sessions import SessionMiddleware
from starlette.staticfiles import StaticFiles

from order_desk.api import api_router, install_error_handlers
from order_desk.auth import (
    SESSION_MAX_AGE,
    AuthState,
    ConfigError,
    CsrfMiddleware,
    check_credentials,
    cookie_secure,
    current_user,
    ignored_connector_variables,
    require_user,
    resolve_settings,
    uses_default_login,
)
from order_desk.brand import brand_router
from order_desk.config import Settings, get_settings
from order_desk.connectors.factory import Connectors, build_connectors
from order_desk.db import create_tables, make_engine, make_session_factory
from order_desk.domain import InboundMessage
from order_desk.service import drafting, erp_sync, intake
from order_desk.service.catalog_links import catalog_links_from_settings
from order_desk.service.deps import Deps, Runner

STATIC_DIR = Path(__file__).parent / "web" / "static"
DEFAULT_PREFIX = "R-"
MAX_PREFIX_LENGTH = 8  # keeps the ERP reference within 25 characters

log = logging.getLogger(__name__)

# Pages and scripts are revalidated on every load, so a new version is never stale.
_PAGE_HEADERS = {"Cache-Control": "no-cache"}


class _StaticFiles(StaticFiles):
    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-cache"
        return response


class LoginBody(BaseModel):
    username: str
    password: str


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
    prefix = settings.request_id_prefix.strip()
    if len(prefix) > MAX_PREFIX_LENGTH:
        raise ConfigError(f"REQUEST_ID_PREFIX must be at most {MAX_PREFIX_LENGTH} characters.")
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
    if demo is not None:
        deps.extra_actions = partial(demo.extra_actions, deps)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        create_tables(engine)
        if demo is not None:
            demo.seed_if_empty(deps)
        else:
            erp_sync.sync_catalog(deps)  # fails soft: logged, shown on Connections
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
        ignored = ignored_connector_variables(settings)
        if ignored:
            log.warning(
                "Still in demo mode: %s %s set but no model, ERP or channel is configured "
                "(LLM_PROVIDER, LLM_API_KEY, ERP_PROVIDER, the WhatsApp variables, WEBFORM_SECRET "
                "or MAILBOX_WEBHOOK_SECRET). These variables are ignored.",
                ", ".join(ignored),
                "is" if len(ignored) == 1 else "are",
            )

    app = FastAPI(
        title="Order desk", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None
    )
    app.state.settings = settings
    app.state.auth = AuthState(settings)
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
    app.add_middleware(CsrfMiddleware)  # added last, so it runs first
    install_error_handlers(app)
    app.include_router(api_router(demo=demo is not None))
    app.include_router(brand_router(settings.data_dir, require_user))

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
        # Always check the password, so a locked-out client learns nothing from the timing.
        valid = check_credentials(settings, body.username, body.password)
        wait = auth.limiter.retry_after(address, body.username)
        if wait:
            raise HTTPException(
                status_code=429,
                detail="Too many failed logins. Try again later.",
                headers={"Retry-After": str(wait)},
            )
        if not valid:
            auth.limiter.record_failure(address, body.username)
            raise HTTPException(status_code=401, detail="Invalid username or password")
        auth.limiter.record_success(address, body.username)
        auth.start(request.session)
        return {"username": settings.admin_username}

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
