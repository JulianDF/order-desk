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

from order_desk.connectors._limits import MAX_EXTERNAL_ID, MAX_PHONE
from order_desk.connectors.base import ChannelError, ChannelOutcomeUnknown, Ingest
from order_desk.domain import InboundMessage

log = logging.getLogger(__name__)

DEFAULT_GRAPH_VERSION = "v27.0"  # the version shown in Meta's send-messages guide
DEFAULT_TEMPLATE_LANGUAGE = "en"

# Notifications that are not something the customer wrote: a reaction to a message, a
# system notice (such as a number change) and content the platform cannot deliver.
IGNORED_TYPES = frozenset({"reaction", "system", "unsupported"})


class SendOutcomeUnknown(ChannelOutcomeUnknown):
    """Meta may have accepted the message: the request was sent but no clear answer came."""


def verify_signature(app_secret: str, body: bytes, header: str | None) -> bool:
    """X-Hub-Signature-256 is `sha256=` plus HMAC-SHA256 of the raw body keyed by the app secret."""
    if not app_secret or not header or not header.startswith("sha256="):
        return False
    try:
        given = header[len("sha256=") :].strip().encode("ascii")
    except UnicodeEncodeError:
        return False  # not a hex digest; compare_digest would raise on non-ASCII text
    expected = hmac.new(app_secret.encode(), body, hashlib.sha256).hexdigest().encode("ascii")
    return hmac.compare_digest(expected, given)


def _inner(msg: dict, key: str) -> dict:
    value = msg.get(key)
    return value if isinstance(value, dict) else {}


def _describe(msg: dict) -> str:
    """The customer's text, or a short note for content the order desk does not read."""
    kind = str(msg.get("type") or "unknown")
    if kind == "text":
        return str(_inner(msg, "text").get("body") or "")
    if kind == "button":  # a quick-reply button on a template message
        return str(_inner(msg, "button").get("text") or "[button reply received]")
    if kind == "interactive":
        inner = _inner(msg, "interactive")
        for reply in ("button_reply", "list_reply"):
            title = _inner(inner, reply).get("title")
            if title:
                return str(title)
        return "[interactive reply received]"
    if kind == "location":
        return "[location received]"
    caption = str(_inner(msg, kind).get("caption") or "").strip()
    label = f"[{kind} received]"
    return f"{label} {caption}" if caption else label


def _received_at(value: object) -> datetime:
    try:
        return datetime.fromtimestamp(int(str(value)), UTC)
    except (TypeError, ValueError, OverflowError, OSError):
        return datetime.now(UTC)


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
        confirmation_template: str = "",
        template_language: str = DEFAULT_TEMPLATE_LANGUAGE,
    ) -> None:
        self._verify_token = verify_token
        self._app_secret = app_secret
        self._access_token = access_token
        self._phone_number_id = phone_number_id
        self._url = f"{base_url.rstrip('/')}/{graph_version}/{phone_number_id}/messages"
        self._client = client or httpx.Client(timeout=timeout)
        self.confirmation_template = confirmation_template.strip()
        self._template_language = template_language.strip() or DEFAULT_TEMPLATE_LANGUAGE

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
        """Customer messages in a signed notification. Anything malformed is logged and
        skipped, never an error: Meta delivers a notification again for days until it gets
        a 200, so one bad entry must not hold back the rest."""
        out: list[InboundMessage] = []
        if not isinstance(payload, dict):
            return out
        entries = payload.get("entry")
        for entry in entries if isinstance(entries, list) else []:
            changes = entry.get("changes") if isinstance(entry, dict) else None
            for change in changes if isinstance(changes, list) else []:
                value = change.get("value") if isinstance(change, dict) else None
                if not isinstance(value, dict):
                    continue
                number_id = str(_inner(value, "metadata").get("phone_number_id") or "")
                if number_id != self._phone_number_id:
                    # Another number of the same business account: not this order desk's.
                    log.info("WhatsApp: skipped messages for phone number id %r", number_id)
                    continue
                contacts = value.get("contacts")
                names = {
                    c.get("wa_id"): str(_inner(c, "profile").get("name") or "")
                    for c in (contacts if isinstance(contacts, list) else [])
                    if isinstance(c, dict)
                }
                messages = value.get("messages")  # status updates live under "statuses"
                for msg in messages if isinstance(messages, list) else []:
                    try:
                        parsed = self._message(msg, names)
                    except Exception:
                        log.warning("WhatsApp: skipped a malformed message", exc_info=True)
                        continue
                    if parsed is not None:
                        out.append(parsed)
        return out

    def _message(self, msg: object, names: dict) -> InboundMessage | None:
        if not isinstance(msg, dict) or not msg.get("id"):
            return None
        if str(msg.get("type") or "") in IGNORED_TYPES:
            return None
        external_id = str(msg["id"])
        sender = str(msg.get("from") or "").strip()
        if not sender or len(external_id) > MAX_EXTERNAL_ID:
            log.warning("WhatsApp: skipped a message without a usable id or sender")
            return None
        if len(sender) > MAX_PHONE or not sender.lstrip("+").isdigit():
            log.warning("WhatsApp: skipped a message whose sender is not a phone number")
            return None
        return InboundMessage(
            channel=self.channel,
            external_id=external_id,
            sender=sender,
            text=_describe(msg),
            received_at=_received_at(msg.get("timestamp")),
            sender_name=str(names.get(sender, "")),
            thread=sender,
        )

    # -- sending ---------------------------------------------------------------------------

    def send(self, recipient: str, text: str, thread: str = "") -> str:
        """Free-form text. Meta allows it only within 24 hours of the customer's last message."""
        return self._post(
            {
                "messaging_product": "whatsapp",
                "recipient_type": "individual",
                "to": recipient,
                "type": "text",
                "text": {"body": text},
            }
        )

    def send_order_number(self, recipient: str, order_number: str) -> str:
        """The order number by the configured template message, which Meta delivers outside
        the 24-hour window. The payload follows Meta's documented message-template format:
        the template's body takes the order number as its one text parameter."""
        if not self.confirmation_template:
            raise ChannelError("No WhatsApp confirmation template is configured")
        return self._post(
            {
                "messaging_product": "whatsapp",
                "recipient_type": "individual",
                "to": recipient,
                "type": "template",
                "template": {
                    "name": self.confirmation_template,
                    "language": {"code": self._template_language},
                    "components": [
                        {"type": "body", "parameters": [{"type": "text", "text": order_number}]}
                    ],
                },
            }
        )

    def _post(self, body: dict) -> str:
        try:
            resp = self._client.post(
                self._url, json=body, headers={"Authorization": f"Bearer {self._access_token}"}
            )
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
            # The request never reached Meta: nothing was sent.
            raise ChannelError(f"WhatsApp send failed: {exc}") from exc
        except httpx.HTTPError as exc:
            # Sent, but the answer was lost (read timeout, dropped connection): Meta may
            # have accepted the message.
            raise SendOutcomeUnknown(
                f"WhatsApp did not answer; the message may already have been delivered: {exc}"
            ) from exc
        if resp.status_code >= 500:
            raise SendOutcomeUnknown(
                f"WhatsApp answered {resp.status_code}; the message may already have been delivered"
            )
        if resp.status_code >= 400:
            detail = ""
            try:
                detail = (resp.json().get("error") or {}).get("message", "")
            except (ValueError, AttributeError):
                detail = resp.text[:200]
            raise ChannelError(f"WhatsApp send rejected ({resp.status_code}): {detail}")
        try:
            return str(resp.json()["messages"][0]["id"])
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise SendOutcomeUnknown(
                "WhatsApp accepted the request but its answer was unreadable; the message may "
                "have been delivered"
            ) from exc
