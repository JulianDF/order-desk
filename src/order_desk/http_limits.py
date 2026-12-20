"""ASGI middleware: body size limits, security headers and the demo login's loopback rule."""

import ipaddress

from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

KB = 1024
DEFAULT_BODY_LIMIT = 64 * KB  # /login and the JSON API
WEBHOOK_BODY_LIMIT = 1024 * KB
# Path prefix -> limit in bytes, or None where the route enforces its own (the logo upload).
BODY_LIMITS: tuple[tuple[str, int | None], ...] = (
    ("/webhooks/", WEBHOOK_BODY_LIMIT),
    ("/api/brand/", None),
)

CONTENT_SECURITY_POLICY = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
)
HSTS = "max-age=31536000"


class BodyTooLarge(HTTPException):
    def __init__(self) -> None:
        super().__init__(status_code=413, detail="Request body is too large")


def body_limit(path: str) -> int | None:
    for prefix, limit in BODY_LIMITS:
        if path.startswith(prefix):
            return limit
    return DEFAULT_BODY_LIMIT


class BodySizeLimitMiddleware:
    """Answer 413 to a body over the limit of its path.

    A declared Content-Length over the limit is refused before the body is read. A chunked or
    understated body is counted as it streams in, and reading stops at the limit: the exception
    raised from `receive` becomes a 413 in the app's exception handling (route handlers and
    webhook connectors need no change), or here if it escapes before a response started.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        limit = body_limit(scope["path"])
        if limit is None:
            await self.app(scope, receive, send)
            return
        declared = _header(scope, b"content-length")
        if declared is not None:
            if not declared.isdigit():
                await JSONResponse({"detail": "Invalid Content-Length"}, 400)(scope, receive, send)
                return
            if int(declared) > limit:
                await _too_large(scope, receive, send)
                return

        received = 0

        async def limited_receive() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    raise BodyTooLarge()
            return message

        started = False

        async def tracking_send(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, tracking_send)
        except BodyTooLarge:
            if started:
                raise
            await _too_large(scope, receive, send)


async def _too_large(scope: Scope, receive: Receive, send: Send) -> None:
    response = JSONResponse({"detail": "Request body is too large"}, status_code=413)
    response.headers["Connection"] = "close"
    await response(scope, receive, send)


def _header(scope: Scope, name: bytes) -> str | None:
    for key, value in scope["headers"]:
        if key.lower() == name:
            return value.decode("latin-1").strip()
    return None


class SecurityHeadersMiddleware:
    """Add security headers to every response, without replacing ones a route set itself (the
    logo route sets a stricter Content-Security-Policy)."""

    def __init__(self, app: ASGIApp, *, hsts: bool) -> None:
        self.app = app
        headers = {
            b"content-security-policy": CONTENT_SECURITY_POLICY.encode(),
            b"x-content-type-options": b"nosniff",
            b"referrer-policy": b"same-origin",
            b"x-frame-options": b"DENY",
        }
        if hsts:
            headers[b"strict-transport-security"] = HSTS.encode()
        self.headers = headers

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                existing = {k.lower() for k, _ in message.get("headers", [])}
                extra = [(k, v) for k, v in self.headers.items() if k not in existing]
                message = {**message, "headers": [*message.get("headers", []), *extra]}
            await send(message)

        await self.app(scope, receive, send_with_headers)


class DemoLoopbackMiddleware:
    """Demo mode with the default login: refuse requests that arrive on a non-loopback address.

    `main()` refuses to bind such a server at all, and Compose declares where it publishes the
    port (PUBLISHED_BIND). This covers an app started another way, such as
    `uvicorn order_desk.app:create_app --factory --host 0.0.0.0`: the server address of each
    connection shows whether it came in on a network interface. Only an IP address that is not
    loopback is refused; a test client's made-up host name is let through.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        server = scope.get("server") if scope["type"] in ("http", "websocket") else None
        if server and _is_public_ip(str(server[0])) and scope["type"] == "http":
            response = JSONResponse(
                {
                    "detail": "Demo mode with the default login is served on 127.0.0.1 only. "
                    "Set DEMO_MODE=true and your own ADMIN_PASSWORD to serve it on a network."
                },
                status_code=403,
            )
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


def _is_public_ip(host: str) -> bool:
    try:
        return not ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False
