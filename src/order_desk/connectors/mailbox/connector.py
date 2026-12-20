"""Orders sent by email. Inbound is a signed webhook; outbound is SMTP."""

import json
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import make_msgid

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool

from order_desk.connectors._limits import (
    MAX_EXTERNAL_ID,
    MAX_THREAD,
    is_loopback,
    single_address,
)
from order_desk.connectors.base import ChannelError, ChannelOutcomeUnknown, Ingest
from order_desk.connectors.webform import _signing
from order_desk.connectors.webform.connector import parse_time
from order_desk.domain import InboundMessage


def sender_authenticated(data: dict) -> bool:
    """True when the relay's payload says the From address was authenticated.

    Accepted: `"authenticated": true`, or `"auth": {"dmarc": "pass"}`. DMARC is the check
    that ties the visible From domain to SPF or DKIM; a bare SPF or DKIM pass does not.
    """
    if data.get("authenticated") is True:
        return True
    auth = data.get("auth")
    if isinstance(auth, dict):
        return str(auth.get("dmarc") or "").strip().lower() == "pass"
    return False


class SendOutcomeUnknown(ChannelOutcomeUnknown):
    """The server may have accepted the message before the connection failed."""


def _unknown(message: str, exc: BaseException) -> ChannelError:
    err = SendOutcomeUnknown(message)
    err.__cause__ = exc
    return err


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
        require_timestamp: bool = True,
        max_age_seconds: int = _signing.DEFAULT_MAX_AGE_SECONDS,
        trust_sender: bool = False,
        smtp_factory: type[smtplib.SMTP] | None = None,
        ssl_context: ssl.SSLContext | None = None,
        timeout: float = 15.0,
    ) -> None:
        if security not in ("starttls", "ssl", "none"):
            raise ValueError("security must be starttls, ssl or none")
        if security == "none" and smtp_username and smtp_host and not is_loopback(smtp_host):
            raise ValueError(
                "SMTP security 'none' with a login would send the password in clear text; "
                "use starttls or ssl, or a relay on this machine (localhost)"
            )
        self._secret = webhook_secret
        self._host = smtp_host
        self._port = smtp_port
        self._user = smtp_username
        self._password = smtp_password
        self._from = from_address
        self._security = security
        self._require_timestamp = require_timestamp
        self._max_age = max_age_seconds
        self._trust_sender = trust_sender
        self._smtp_factory = smtp_factory
        self._ssl_context = ssl_context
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
            message = self._parse(data)
            await run_in_threadpool(ingest, message)
            return {"status": "ok"}

        return router

    def _parse(self, data: dict) -> InboundMessage:
        message_id = str(data.get("message_id") or "").strip()
        raw_from = str(data.get("from") or "").strip()
        if not message_id or not raw_from:
            raise HTTPException(status_code=400, detail="message_id and from are required")
        if len(message_id) > MAX_EXTERNAL_ID:
            raise HTTPException(status_code=400, detail="message_id is too long")
        sender = single_address(raw_from)
        if not sender:
            # Several addresses (or none) in From: a reply could reach someone other than
            # the one sender, so the message is refused.
            raise HTTPException(status_code=400, detail="from must be exactly one email address")
        thread = str(data.get("thread_id") or "").strip()
        if not thread:
            refs = data.get("references")
            if isinstance(refs, str):
                refs = refs.split()
            first = refs[0] if isinstance(refs, list) and refs else ""
            thread = str(first or data.get("in_reply_to") or message_id).strip()
        if len(thread) > MAX_THREAD:
            raise HTTPException(status_code=400, detail="thread id is too long")
        # Anyone can write any From address: the sender counts as the customer only when the
        # relay reports that it was authenticated, or the mailbox trusts its relay.
        return InboundMessage(
            channel=self.channel,
            external_id=message_id,
            sender=sender,
            text=str(data.get("text") or ""),
            received_at=parse_time(data.get("received_at")),
            sender_name=str(data.get("from_name") or "").strip(),
            subject=str(data.get("subject") or "").strip(),
            thread=thread,
            sender_verified=self._trust_sender or sender_authenticated(data),
        )

    def _context(self) -> ssl.SSLContext:
        """Certificates and host names are verified against the system's trusted CAs."""
        return self._ssl_context or ssl.create_default_context()

    def send(self, recipient: str, text: str, thread: str = "") -> str:
        if not (self._host and self._from):
            raise ChannelError("SMTP host and from address are not configured")
        to = single_address(recipient)
        if not to:
            raise ChannelError("The recipient is not exactly one email address")
        if self._security == "none" and self._user and not is_loopback(self._host):
            raise ChannelError("Refusing to send the SMTP password without TLS")
        msg = EmailMessage()
        msg["From"] = self._from
        msg["To"] = to
        msg["Subject"] = "Your order"
        message_id = make_msgid(domain=self._from.rpartition("@")[2] or None)
        msg["Message-ID"] = message_id
        if thread:
            ref = thread if thread.startswith("<") else f"<{thread}>"
            msg["In-Reply-To"] = ref
            msg["References"] = ref
        msg.set_content(text)
        if self._smtp_factory is not None:
            factory = self._smtp_factory
        else:
            factory = smtplib.SMTP_SSL if self._security == "ssl" else smtplib.SMTP
        kwargs: dict = {"timeout": self._timeout}
        if self._security == "ssl":
            kwargs["context"] = self._context()
        sending = False
        try:
            with factory(self._host, self._port, **kwargs) as smtp:
                if self._security == "starttls":
                    smtp.starttls(context=self._context())
                if self._user:
                    smtp.login(self._user, self._password)
                sending = True
                smtp.send_message(msg)
        except (smtplib.SMTPServerDisconnected, TimeoutError) as exc:
            if sending:
                raise _unknown(
                    f"SMTP connection lost while sending; the message may already have been "
                    f"delivered: {exc}",
                    exc,
                ) from exc
            raise ChannelError(f"SMTP send failed: {exc}") from exc
        except (smtplib.SMTPException, OSError) as exc:
            raise ChannelError(f"SMTP send failed: {exc}") from exc
        return message_id
