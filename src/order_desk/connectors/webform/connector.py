"""Website order form webhook. A web form has no thread, so replies go by email."""

import hashlib
import json
from datetime import UTC, datetime

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool

from order_desk.connectors.base import ChannelError, Ingest
from order_desk.connectors.webform import _signing
from order_desk.domain import InboundMessage


def parse_time(value: object) -> datetime:
    """ISO 8601 string or unix seconds to an aware datetime; now if absent or unreadable."""
    try:
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(value, UTC)
        if isinstance(value, str) and value:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    except (ValueError, OverflowError, OSError):
        pass
    return datetime.now(UTC)


class WebformConnector:
    channel = "web"

    def __init__(
        self,
        secret: str,
        *,
        require_timestamp: bool = False,
        max_age_seconds: int = _signing.DEFAULT_MAX_AGE_SECONDS,
    ) -> None:
        self._secret = secret
        self._require_timestamp = require_timestamp
        self._max_age = max_age_seconds

    def router(self, ingest: Ingest) -> APIRouter:
        router = APIRouter()

        @router.post("")
        async def receive(request: Request) -> dict[str, str]:
            body = await request.body()
            if not _signing.verify(
                self._secret,
                body,
                request.headers.get(_signing.SIGNATURE_HEADER),
                request.headers.get(_signing.TIMESTAMP_HEADER),
                require_timestamp=self._require_timestamp,
                max_age_seconds=self._max_age,
            ):
                raise HTTPException(status_code=401, detail="invalid signature")
            try:
                data = json.loads(body)
            except ValueError:
                raise HTTPException(status_code=400, detail="body is not JSON") from None
            if not isinstance(data, dict):
                raise HTTPException(status_code=400, detail="body must be a JSON object")
            message = str(data.get("message") or "").strip()
            email = str(data.get("email") or "").strip()
            phone = str(data.get("phone") or "").strip()
            if not message:
                raise HTTPException(status_code=400, detail="message is required")
            if not (email or phone):
                raise HTTPException(status_code=400, detail="email or phone is required")
            supplied = str(data.get("reference") or "").strip()
            external_id = supplied or "web-" + hashlib.sha256(body).hexdigest()[:32]
            await run_in_threadpool(
                ingest,
                InboundMessage(
                    channel=self.channel,
                    external_id=external_id,
                    sender=email or phone,
                    text=message,
                    received_at=parse_time(data.get("submitted_at")),
                    sender_name=str(data.get("name") or "").strip(),
                    thread="",
                ),
            )
            return {"status": "ok"}

        return router

    def send(self, recipient: str, text: str, thread: str = "") -> str:
        raise ChannelError(
            "A website request has no thread to reply on. Replies to website requests go by "
            "email, through the mailbox connector."
        )
