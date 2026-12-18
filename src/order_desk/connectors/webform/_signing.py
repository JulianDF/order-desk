"""Shared HMAC-SHA256 verification for the generic signed webhooks (webform and mailbox).

The sender computes HMAC-SHA256 over the raw request body with the shared secret and sends
`X-Signature-256: sha256=<hex>`. If it also sends `X-Timestamp: <unix seconds>`, the signed
message is `<timestamp>.<raw body>` and requests older than `max_age_seconds` are rejected,
which stops a captured request from being replayed later.
"""

import hashlib
import hmac
import time

SIGNATURE_HEADER = "X-Signature-256"
TIMESTAMP_HEADER = "X-Timestamp"
DEFAULT_MAX_AGE_SECONDS = 300


def sign(secret: str, body: bytes, timestamp: str | None = None) -> str:
    """The header value a sender should send."""
    message = body if timestamp is None else timestamp.encode() + b"." + body
    return "sha256=" + hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()


def verify(
    secret: str,
    body: bytes,
    signature: str | None,
    timestamp: str | None = None,
    *,
    require_timestamp: bool = False,
    max_age_seconds: int = DEFAULT_MAX_AGE_SECONDS,
    now: float | None = None,
) -> bool:
    """True only for a correct signature over the raw bytes (and a fresh timestamp if used)."""
    if not secret or not signature:
        return False
    if timestamp is None and require_timestamp:
        return False
    if timestamp is not None:
        try:
            age = (time.time() if now is None else now) - int(timestamp)
        except ValueError:
            return False
        if abs(age) > max_age_seconds:
            return False
    return hmac.compare_digest(sign(secret, body, timestamp), signature.strip())
