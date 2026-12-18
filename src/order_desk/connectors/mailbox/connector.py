"""Orders sent by email. Inbound is a signed webhook; outbound is SMTP."""

import json
import smtplib
from email.message import EmailMessage
from email.utils import make_msgid

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool

from order_desk.connectors.base import ChannelError, Ingest
from order_desk.connectors.webform import _signing
from order_desk.connectors.webform.connector import parse_time
from order_desk.domain import InboundMessage


class MailboxConnector:
    channel = "email"

    def __init__(
        self,
        webhook_secret: str,
        *,
        smtp_host: str = "",
        smtp_port: int = 587,
        smtp_username: str = "",
        smtp_password: str = "",
        from_address: str = "",
        security: str = "starttls",  # "starttls", "ssl" or "none"
        require_timestamp: bool = False,
        max_age_seconds: int = _signing.DEFAULT_MAX_AGE_SECONDS,
        smtp_factory: type[smtplib.SMTP] | None = None,
        timeout: float = 15.0,
    ) -> None:
        if security not in ("starttls", "ssl", "none"):
            raise ValueError("security must be starttls, ssl or none")
        self._secret = webhook_secret
        self._host = smtp_host
        self._port = smtp_port
        self._user = smtp_username
        self._password = smtp_password
        self._from = from_address
        self._security = security
        self._require_timestamp = require_timestamp
        self._max_age = max_age_seconds
        self._smtp_factory = smtp_factory
        self._timeout = timeout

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
            message_id = str(data.get("message_id") or "").strip()
            sender = str(data.get("from") or "").strip()
            if not message_id or not sender:
                raise HTTPException(status_code=400, detail="message_id and from are required")
            thread = str(data.get("thread_id") or "").strip()
            if not thread:
                refs = data.get("references")
                if isinstance(refs, str):
                    refs = refs.split()
                first = refs[0] if isinstance(refs, list) and refs else ""
                thread = str(first or data.get("in_reply_to") or message_id).strip()
            await run_in_threadpool(
                ingest,
                InboundMessage(
                    channel=self.channel,
                    external_id=message_id,
                    sender=sender,
                    text=str(data.get("text") or ""),
                    received_at=parse_time(data.get("received_at")),
                    sender_name=str(data.get("from_name") or "").strip(),
                    subject=str(data.get("subject") or "").strip(),
                    thread=thread,
                ),
            )
            return {"status": "ok"}

        return router

    def send(self, recipient: str, text: str, thread: str = "") -> str:
        if not (self._host and self._from):
            raise ChannelError("SMTP host and from address are not configured")
        msg = EmailMessage()
        msg["From"] = self._from
        msg["To"] = recipient
        msg["Subject"] = "Your order"
        message_id = make_msgid(domain=self._from.rpartition("@")[2] or None)
        msg["Message-ID"] = message_id
        if thread:
            ref = thread if thread.startswith("<") else f"<{thread}>"
            msg["In-Reply-To"] = ref
            msg["References"] = ref
        msg.set_content(text)
        default = smtplib.SMTP_SSL if self._security == "ssl" else smtplib.SMTP
        factory = self._smtp_factory or default
        try:
            with factory(self._host, self._port, timeout=self._timeout) as smtp:
                if self._security == "starttls":
                    smtp.starttls()
                if self._user:
                    smtp.login(self._user, self._password)
                smtp.send_message(msg)
        except (smtplib.SMTPException, OSError) as exc:
            raise ChannelError(f"SMTP send failed: {exc}") from exc
        return message_id
