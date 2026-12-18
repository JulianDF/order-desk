"""WhatsApp Business Platform (Cloud API): webhook receiver and text sender."""

import hashlib
import hmac
import json
import logging
from datetime import UTC, datetime

import httpx
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import PlainTextResponse

from order_desk.connectors.base import ChannelError, Ingest
from order_desk.domain import InboundMessage

log = logging.getLogger(__name__)

DEFAULT_GRAPH_VERSION = "v27.0"  # the version shown in Meta's send-messages guide


def verify_signature(app_secret: str, body: bytes, header: str | None) -> bool:
    """X-Hub-Signature-256 is `sha256=` plus HMAC-SHA256 of the raw body keyed by the app secret."""
    if not app_secret or not header or not header.startswith("sha256="):
        return False
    expected = hmac.new(app_secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header[len("sha256=") :].strip())


def _describe(msg: dict) -> str:
    kind = str(msg.get("type") or "unknown")
    if kind == "text":
        return str((msg.get("text") or {}).get("body") or "")
    inner = msg.get(kind) if isinstance(msg.get(kind), dict) else {}
    caption = str(inner.get("caption") or "").strip()
    if kind == "location":
        return "[location received]"
    label = f"[{kind} received]"
    return f"{label} {caption}" if caption else label


class WhatsAppConnector:
    channel = "whatsapp"

    def __init__(
        self,
        verify_token: str,
        app_secret: str,
        access_token: str,
        phone_number_id: str,
        *,
        graph_version: str = DEFAULT_GRAPH_VERSION,
        base_url: str = "https://graph.facebook.com",
        client: httpx.Client | None = None,
        timeout: float = 15.0,
    ) -> None:
        self._verify_token = verify_token
        self._app_secret = app_secret
        self._access_token = access_token
        self._phone_number_id = phone_number_id
        self._url = f"{base_url.rstrip('/')}/{graph_version}/{phone_number_id}/messages"
        self._client = client or httpx.Client(timeout=timeout)

    def router(self, ingest: Ingest) -> APIRouter:
        router = APIRouter()

        @router.get("")
        def handshake(
            mode: str = Query("", alias="hub.mode"),
            token: str = Query("", alias="hub.verify_token"),
            challenge: str = Query("", alias="hub.challenge"),
        ) -> PlainTextResponse:
            ok = (
                mode == "subscribe"
                and bool(self._verify_token)
                and hmac.compare_digest(token.encode(), self._verify_token.encode())
            )
            if not ok:
                raise HTTPException(status_code=403, detail="verification failed")
            return PlainTextResponse(challenge)

        @router.post("")
        async def receive(request: Request) -> dict[str, str]:
            body = await request.body()
            if not verify_signature(
                self._app_secret, body, request.headers.get("X-Hub-Signature-256")
            ):
                raise HTTPException(status_code=401, detail="invalid signature")
            try:
                payload = json.loads(body)
            except ValueError:
                return {"status": "ignored"}  # signed but unreadable: do not trigger retries
            for message in self._messages(payload):
                await run_in_threadpool(ingest, message)
            return {"status": "ok"}

        return router

    def _messages(self, payload: object) -> list[InboundMessage]:
        out: list[InboundMessage] = []
        if not isinstance(payload, dict):
            return out
        for entry in payload.get("entry") or []:
            for change in (entry or {}).get("changes") or []:
                value = (change or {}).get("value") or {}
                names = {
                    c.get("wa_id"): (c.get("profile") or {}).get("name", "")
                    for c in value.get("contacts") or []
                    if isinstance(c, dict)
                }
                for msg in value.get("messages") or []:  # status updates live under "statuses"
                    if not isinstance(msg, dict) or not msg.get("id"):
                        continue
                    sender = str(msg.get("from") or "")
                    if not sender:
                        continue
                    try:
                        received = datetime.fromtimestamp(int(msg.get("timestamp")), UTC)
                    except (TypeError, ValueError):
                        received = datetime.now(UTC)
                    out.append(
                        InboundMessage(
                            channel=self.channel,
                            external_id=str(msg["id"]),
                            sender=sender,
                            text=_describe(msg),
                            received_at=received,
                            sender_name=str(names.get(sender, "")),
                            thread=sender,
                        )
                    )
        return out

    def send(self, recipient: str, text: str, thread: str = "") -> str:
        body = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": recipient,
            "type": "text",
            "text": {"body": text},
        }
        try:
            resp = self._client.post(
                self._url, json=body, headers={"Authorization": f"Bearer {self._access_token}"}
            )
        except httpx.HTTPError as exc:
            raise ChannelError(f"WhatsApp send failed: {exc}") from exc
        if resp.status_code >= 400:
            detail = ""
            try:
                detail = (resp.json().get("error") or {}).get("message", "")
            except ValueError:
                detail = resp.text[:200]
            raise ChannelError(f"WhatsApp send rejected ({resp.status_code}): {detail}")
        try:
            return str(resp.json()["messages"][0]["id"])
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise ChannelError("WhatsApp send: unexpected response") from exc
