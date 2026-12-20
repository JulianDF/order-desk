"""Website order form webhook. A web form has no thread, so replies go by email."""

import json
from datetime import UTC, datetime

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool

from order_desk.connectors._limits import MAX_PHONE, short_id, single_address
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
        require_timestamp: bool = True,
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
            timestamp = request.headers.get(_signing.TIMESTAMP_HEADER)
            if not _signing.verify(
                self._secret,
                body,
                request.headers.get(_signing.SIGNATURE_HEADER),
                timestamp,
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
            if email and single_address(email) != email:
                raise HTTPException(status_code=400, detail="email must be one email address")
            if phone and (len(phone) > MAX_PHONE or not any(c.isdigit() for c in phone)):
                raise HTTPException(status_code=400, detail="phone is not a phone number")
            sender = email or phone
            # The id that recognises a redelivery. A form's reference is unique only among
            # that visitor's own submissions, so it is namespaced by the sender: one visitor
            # cannot reuse another's reference to have their order ignored. Without a
            # reference the signed timestamp and the whole body identify the submission, so
            # two identical orders sent at different times are both taken in.
            supplied = str(data.get("reference") or "").strip()
            if supplied:
                external_id = short_id("web-", "ref", sender.lower(), supplied)
            else:
                external_id = short_id(
                    "web-", "body", (timestamp or "").strip(), body.decode("utf-8", "replace")
                )
            await run_in_threadpool(
                ingest,
                InboundMessage(
                    channel=self.channel,
                    external_id=external_id,
                    sender=sender,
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
