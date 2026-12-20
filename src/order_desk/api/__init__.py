"""Authenticated JSON API under /api. docs/api.md describes every endpoint."""

from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from order_desk.accounts import AccountError
from order_desk.api import requests, users, workspace
from order_desk.api.deps import bind_actor
from order_desk.auth import require_user
from order_desk.service.deps import Blocked, Invalid, NotFound, ServiceError, UpstreamFailed

STATUS = {NotFound: 404, Blocked: 409, Invalid: 422, UpstreamFailed: 502}


def api_router(*, demo: bool) -> APIRouter:
    router = APIRouter(prefix="/api", dependencies=[Depends(require_user), Depends(bind_actor)])
    router.include_router(workspace.router)
    router.include_router(users.router)
    router.include_router(requests.router)
    if demo:
        from order_desk.api import demo as demo_api

        router.include_router(demo_api.router)
    return router


def install_error_handlers(app: FastAPI) -> None:
    """Every error is {"detail": "<text>"}; the text is the rule's own reason."""

    @app.exception_handler(ServiceError)
    def service_error(_: Request, exc: ServiceError) -> JSONResponse:
        status = next((code for kind, code in STATUS.items() if isinstance(exc, kind)), 400)
        return JSONResponse({"detail": str(exc)}, status_code=status)

    @app.exception_handler(AccountError)
    def account_error(_: Request, exc: AccountError) -> JSONResponse:
        return JSONResponse({"detail": exc.message}, status_code=exc.status)

    @app.exception_handler(RequestValidationError)
    def validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
        first = exc.errors()[0] if exc.errors() else {}
        where = ".".join(str(x) for x in first.get("loc", ()) if x != "body")
        message = first.get("msg", "Invalid input")
        return JSONResponse(
            {"detail": f"{where}: {message}" if where else message}, status_code=422
        )
