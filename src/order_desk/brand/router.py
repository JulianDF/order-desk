"""FastAPI router for the white-label brand kit."""

from collections.abc import Callable
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, Response

from order_desk.brand.store import MAX_LOGO_BYTES, BrandError, BrandStore, render_css

# Multipart framing and field headers on top of the file itself.
_ENVELOPE_ALLOWANCE = 16 * 1024
_NO_CACHE = {"Cache-Control": "no-cache"}


def _raise(exc: BrandError) -> None:
    raise HTTPException(status_code=exc.status, detail=str(exc)) from exc


async def _read_limited_body(request: Request, limit: int) -> bytes:
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > limit:
        raise HTTPException(status_code=413, detail="Upload is too large")
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > limit:
            raise HTTPException(status_code=413, detail="Upload is too large")
        chunks.append(chunk)
    return b"".join(chunks)


def brand_router(
    data_dir: str | Path,
    require_login: Callable[..., Any],
    require_admin: Callable[..., Any] | None = None,
) -> APIRouter:
    """Reading the brand needs no login. Changing it needs `require_admin` (by default the
    same dependency as `require_login`)."""
    store = BrandStore(data_dir)
    router = APIRouter()
    protected = [Depends(require_admin or require_login)]

    @router.get("/brand.json")
    def get_brand() -> JSONResponse:
        return JSONResponse(store.current(), headers=_NO_CACHE)

    @router.get("/brand.css")
    def get_css() -> Response:
        return Response(render_css(store.current()), media_type="text/css", headers=_NO_CACHE)

    @router.get("/brand/logo")
    def get_logo() -> Response:
        logo = store.logo()
        headers = {
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox",
            "Content-Disposition": "inline",
            **_NO_CACHE,
        }
        return Response(logo.data, media_type=logo.media_type, headers=headers)

    @router.post("/api/brand", dependencies=protected)
    async def update_brand(request: Request) -> JSONResponse:
        media_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
        if media_type != "application/json":
            raise HTTPException(status_code=415, detail="Content-Type must be application/json")
        try:
            body = await request.json()
        except ValueError:
            raise HTTPException(status_code=422, detail="Body must be JSON") from None
        if not isinstance(body, dict):
            raise HTTPException(status_code=422, detail="Body must be an object")
        unknown = sorted(set(body) - {"name", "tagline", "colors"})
        if unknown:
            raise HTTPException(status_code=422, detail=f"Unknown fields: {', '.join(unknown)}")
        try:
            kit = store.update(body.get("name"), body.get("tagline"), body.get("colors"))
        except BrandError as exc:
            _raise(exc)
        return JSONResponse(kit)

    @router.post("/api/brand/logo", dependencies=protected)
    async def upload_logo(request: Request) -> JSONResponse:
        raw = await _read_limited_body(request, MAX_LOGO_BYTES + _ENVELOPE_ALLOWANCE)
        replay = Request(request.scope, receive=_replay(raw))
        try:
            form = await replay.form(max_files=1, max_fields=4)
        except Exception:
            raise HTTPException(status_code=422, detail="Expected a multipart upload") from None
        upload = form.get("file")
        if upload is None or isinstance(upload, str):
            raise HTTPException(status_code=422, detail="Missing file field 'file'")
        data = await upload.read(MAX_LOGO_BYTES + 1)
        try:
            kit = store.set_logo(data)
        except BrandError as exc:
            _raise(exc)
        return JSONResponse(kit)

    @router.delete("/api/brand", dependencies=protected)
    def reset_brand() -> JSONResponse:
        return JSONResponse(store.reset())

    return router


def _replay(body: bytes):
    sent = False

    async def receive() -> dict[str, Any]:
        nonlocal sent
        if sent:
            return {"type": "http.disconnect"}
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    return receive
