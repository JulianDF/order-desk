"""Taking in a customer message: ignore redeliveries, recognise the sender, attach or open.

This runs inside the webhook request, so it only writes to the database. The model call
happens afterwards, through `Deps.runner`.

Trust in the sender depends on the channel. A WhatsApp number is verified by the platform,
so it links the request to the customer directly. An email links directly only when the
relay reported that it passed DMARC for its From address (`sender_verified`); otherwise,
like anything typed into the website form, the matching customer is only a suggestion until
the clerk confirms it.
"""

import re
from dataclasses import dataclass, replace
from datetime import timedelta

from sqlalchemy import and_, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from order_desk.connectors._limits import (
    MAX_EXTERNAL_ID,
    MAX_SENDER,
    MAX_SENDER_NAME,
    MAX_THREAD,
    short_id,
)
from order_desk.contacts import (
    EMAIL,
    phone_digits,
    phone_lookup_keys,
)
from order_desk.domain import InboundMessage
from order_desk.service.context import LOCKED_STATUSES, claim_live
from order_desk.service.deps import Deps
from order_desk.service.messaging import email_address
from order_desk.store import repo
from order_desk.store.tables import CustomerContactRow, MessageRow, RequestRow

REQUEST_COUNTER = "request"
FIRST_REQUEST_NUMBER = 1001
PREVIEW_LENGTH = 160
MAX_TEXT_CHARS = 8000  # longer messages are stored shortened, with a visible note
DEFAULT_RATE_PER_SENDER = 30
RATE_WINDOW = timedelta(hours=1)


@dataclass(frozen=True)
class IntakePolicy:
    """Intake settings. `create_app` sets `deps.intake_policy` from Settings; without it the
    defaults below apply."""

    phone_country_code: str = ""  # applied to national numbers (leading 0); "" for none
    rate_per_sender: int = DEFAULT_RATE_PER_SENDER  # drafted messages per sender per hour
    rate_window: timedelta = RATE_WINDOW
    max_text_chars: int = MAX_TEXT_CHARS

    @classmethod
    def from_settings(cls, settings) -> "IntakePolicy":
        return cls(
            phone_country_code=re.sub(r"\D", "", settings.default_phone_country_code or ""),
            rate_per_sender=max(int(settings.inbound_rate_per_sender), 0),
        )


DEFAULT_POLICY = IntakePolicy()


def policy(deps: Deps) -> IntakePolicy:
    return getattr(deps, "intake_policy", None) or DEFAULT_POLICY


@dataclass
class IngestResult:
    request_id: str | None  # None when the message was a redelivery
    rate_limited: bool = False  # stored, but not drafted by the model

    @property
    def needs_draft(self) -> bool:
        return self.request_id is not None and not self.rate_limited


def sender_verified(message: InboundMessage) -> bool:
    """Whether the channel vouches for the sender. Only an email can say no (see the
    mailbox connector); the website form is handled separately, as typed details."""
    return bool(message.sender_verified)


def sender_key(sender: str) -> str:
    """A stable form of the sender for matching replies: an email address or phone digits."""
    address = email_address(sender)
    if address:
        return address.lower()
    return phone_digits(sender).lstrip("0") or sender.strip().lower()


def recognise(session: Session, sender: str, country_code: str = "") -> str | None:
    """The customer whose phone number or email address matches the sender, if exactly one.

    An index lookup in customer_contacts, with the semantics of `contacts.phones_match` for phones
    and of a case-insensitive comparison for addresses.
    """
    address = email_address(sender).lower()
    keys = {(EMAIL, address)} if address else phone_lookup_keys(sender, country_code)
    if not keys:
        return None
    matches = session.scalars(
        select(CustomerContactRow.customer_id)
        .where(
            or_(
                *(
                    and_(CustomerContactRow.kind == kind, CustomerContactRow.value == value)
                    for kind, value in sorted(keys)
                )
            )
        )
        .distinct()
        .limit(2)
    ).all()
    return matches[0] if len(matches) == 1 else None


def _bare_id(value: str) -> str:
    """An email Message-ID without its angle brackets, for comparing thread keys."""
    return value.strip().strip("<>").strip()


def _sent_email_ids(session: Session, request_ids: list[str]) -> dict[str, set[str]]:
    """Message ids of the emails the order desk sent for each request, in one query."""
    found: dict[str, set[str]] = {r: set() for r in request_ids}
    if not request_ids:
        return found
    rows = session.execute(
        select(MessageRow.request_id, MessageRow.external_id).where(
            MessageRow.request_id.in_(request_ids),
            MessageRow.direction == "out",
            MessageRow.channel == "email",
            MessageRow.external_id.is_not(None),
        )
    )
    for request_id, external_id in rows:
        if external_id:
            found[request_id].add(_bare_id(external_id))
    return found


def on_thread(
    session: Session,
    row: RequestRow,
    message: InboundMessage,
    key: str,
    sent_ids: set[str] | None = None,
) -> bool:
    """Whether the message continues this request's own thread: same sender, and

    - WhatsApp: a WhatsApp request (its thread is the sender's number);
    - email: the email thread of an email request, or the thread of an email the order
      desk sent for this request (how a website request is answered);
    - a website form has no thread, so it never continues one.
    """
    if row.sender_key != key:
        return False
    if message.channel == "whatsapp":
        return row.channel == "whatsapp"
    if message.channel != "email" or not message.thread.strip():
        return False
    thread = _bare_id(message.thread)
    if row.channel == "email" and _bare_id(row.thread) == thread:
        return True
    if row.channel not in ("email", "web"):
        return False
    if sent_ids is None:
        sent_ids = _sent_email_ids(session, [row.id])[row.id]
    return thread in sent_ids


def _thread_requests(session: Session, message: InboundMessage, key: str) -> list[RequestRow]:
    """Requests whose thread this message continues, newest first (two queries in all)."""
    stmt = (
        select(RequestRow)
        .where(RequestRow.sender_key == key)
        .order_by(RequestRow.received_at.desc(), RequestRow.created_at.desc())
    )
    rows = list(session.scalars(stmt))
    sent = _sent_email_ids(session, [r.id for r in rows]) if message.channel == "email" else {}
    return [r for r in rows if on_thread(session, r, message, key, sent.get(r.id, set()))]


def _shorten(text: str, limit: int) -> str:
    """At most `limit` characters, with a visible note when something was cut."""
    if limit <= 0 or len(text) <= limit:
        return text
    note = f"\n[Message shortened: {len(text) - limit} more characters not stored]"
    return text[:limit] + note


def _checked(message: InboundMessage) -> InboundMessage:
    """Fields that fit the store's columns. Connectors refuse over-long ids, threads and
    addresses; this is the last line, so a value that slips through is never a database
    error (which the provider would answer by sending the message again, for days)."""
    if len(message.sender) > MAX_SENDER:
        raise ValueError("The sender address is too long to store")
    if len(message.thread) > MAX_THREAD:
        raise ValueError("The thread id is too long to store")
    external_id = message.external_id
    if len(external_id) > MAX_EXTERNAL_ID:
        external_id = short_id(f"{message.channel}-long-", external_id)
    return replace(
        message,
        external_id=external_id,
        sender_name=message.sender_name.strip()[:MAX_SENDER_NAME],
    )


def _recent_messages(session: Session, key: str, since) -> int:
    """Customer messages from this sender received since `since`, on any request."""
    return (
        session.scalar(
            select(func.count())
            .select_from(MessageRow)
            .join(RequestRow, MessageRow.request_id == RequestRow.id)
            .where(
                RequestRow.sender_key == key,
                MessageRow.direction == "in",
                MessageRow.kind == "customer",
                MessageRow.at >= since,
            )
        )
        or 0
    )


def _new_request_id(session: Session, deps: Deps) -> str:
    number = repo.next_number(session, REQUEST_COUNTER, FIRST_REQUEST_NUMBER)
    return f"{deps.request_prefix}{number}"


def _new_request(
    session: Session,
    deps: Deps,
    *,
    request_id: str,
    channel: str,
    sender: str,
    sender_name: str,
    subject: str,
    text: str,
    thread: str,
    received_at,
    customer_id: str | None,
    suggested_customer_id: str | None,
    now,
) -> RequestRow:
    row = RequestRow(
        id=request_id,
        channel=channel,
        sender=sender,
        sender_key=sender_key(sender),
        sender_name=sender_name[:MAX_SENDER_NAME],
        subject=subject[:300],
        preview=text[:PREVIEW_LENGTH],
        thread=thread,
        received_at=received_at,
        customer_id=customer_id,
        suggested_customer_id=suggested_customer_id,
        status="open",
        drafting="pending",
        quoted_references=[],
        created_at=now,
        updated_at=now,
    )
    session.add(row)
    # Messages reference the request by foreign key but have no relationship to it, so the
    # request must reach the database first. Postgres enforces the order; SQLite did not.
    session.flush()
    return row


def _attach(
    session: Session, deps: Deps, row: RequestRow, label: str, now, *, unverified: bool = False
) -> None:
    """A message continues this request's thread. A reply ends the wait. A message that
    arrives while a handoff of the request is running withdraws the approval and every line
    review, so whatever the handoff's outcome, nothing the customer just wrote is skipped:
    if the order was not created it must be reviewed and approved again, and if it was, the
    handoff opens a follow-up request for the message."""
    if claim_live(row, now):
        row.approved = False
        for line in row.lines:
            line.reviewed = False
        repo.add_event(
            session,
            now,
            f"Customer message received ({label}) while the ERP handoff was running; "
            "approval and line reviews withdrawn",
            row.id,
        )
    else:
        row.awaiting_reply = False
        row.approved = False
        if row.status == "waiting":
            row.status = "open"
        repo.add_event(session, now, f"Customer reply received ({label})", row.id)
    if unverified:
        repo.add_event(
            session,
            now,
            "The reply's sender address was not authenticated; check it comes from the customer",
            row.id,
        )
    row.updated_at = now


def ingest(deps: Deps, message: InboundMessage, *, request_id: str | None = None) -> IngestResult:
    """Store an inbound message. `request_id` is for the demo seeding only, which keeps the
    sample ids; everything else gets the next running number.

    A redelivery (same channel and provider message id) is ignored. Any other database
    error is raised, so the webhook fails and the provider delivers the message again.
    """
    message = _checked(message)
    for attempt in (1, 2):
        try:
            return _ingest_once(deps, message, request_id)
        except IntegrityError:
            with deps.session() as session:
                if _seen(session, message):
                    return IngestResult(None)  # the same message arrived twice at once
            if attempt == 2:
                raise
    raise AssertionError("unreachable")


def _seen(session: Session, message: InboundMessage) -> bool:
    return (
        session.scalars(
            select(MessageRow.pk).where(
                MessageRow.channel == message.channel,
                MessageRow.external_id == message.external_id,
            )
        ).first()
        is not None
    )


def _ingest_once(deps: Deps, message: InboundMessage, request_id: str | None) -> IngestResult:
    rules = policy(deps)
    with deps.session() as session:
        if _seen(session, message):
            return IngestResult(None)
        now = deps.clock()
        key = sender_key(message.sender)
        label = deps.channel_labels.get(message.channel, message.channel)
        text = _shorten(message.text, rules.max_text_chars)
        # Every message is stored, but only so many per sender and hour go to the model:
        # anyone can write to a public number or address, and each draft is a paid call.
        limited = (
            rules.rate_per_sender > 0
            and _recent_messages(session, key, now - rules.rate_window) >= rules.rate_per_sender
        )
        verified = sender_verified(message)
        threads = _thread_requests(session, message, key)
        row = next(
            (
                r
                for r in threads
                if r.status not in LOCKED_STATUSES and (r.awaiting_reply or claim_live(r, now))
            ),
            None,
        )
        if row is not None:
            _attach(session, deps, row, label, now, unverified=not verified)
        else:
            recognised = recognise(session, message.sender, rules.phone_country_code)
            # A website form is filled in by anyone, and an email's From address can be
            # forged unless the relay authenticated it: what they say about who is writing
            # is only a suggestion until the clerk confirms it.
            typed = message.channel == "web" or not verified
            row = _new_request(
                session,
                deps,
                request_id=request_id or _new_request_id(session, deps),
                channel=message.channel,
                sender=message.sender,
                sender_name=message.sender_name,
                subject=message.subject,
                text=text,
                thread=message.thread,
                received_at=message.received_at,
                customer_id=None if typed else recognised,
                suggested_customer_id=recognised if typed else None,
                now=now,
            )
            repo.add_event(session, now, f"{label} request received", row.id)
            if recognised and typed:
                name = repo.customer(session, recognised).name
                what = (
                    "Form details match"
                    if message.channel == "web"
                    else "The sender address (not authenticated) matches"
                )
                repo.add_event(
                    session,
                    now,
                    f"{what} {name}; confirm the customer before approving",
                    row.id,
                )
            elif recognised is None:
                repo.add_event(session, now, "Sender not linked to a customer account", row.id)
            earlier = next((r for r in threads if r.status == "submitted"), None)
            if earlier is not None:
                repo.add_event(
                    session,
                    now,
                    f"The customer wrote again on the thread of {earlier.id} "
                    f"({earlier.erp_order_number}), which was already handed off",
                    row.id,
                )
                repo.add_event(
                    session, now, f"New customer message after handoff opened {row.id}", earlier.id
                )
            if limited:
                row.drafting = "rate_limited"
        if limited:
            repo.add_event(
                session,
                now,
                f"More than {rules.rate_per_sender} messages from this sender within "
                f"{_window_text(rules.rate_window)}: the message is stored, but no "
                f"{deps.draft_name} was run. Re-run the draft or add the lines by hand.",
                row.id,
            )
        session.add(
            MessageRow(
                request_id=row.id,
                channel=message.channel,
                external_id=message.external_id,
                direction="in",
                kind="customer",
                status="received",
                address=message.sender,
                subject=message.subject[:300],
                text=text,
                at=message.received_at,
                source_request_id=row.id,
            )
        )
        session.commit()
        return IngestResult(row.id, rate_limited=limited)


def _window_text(window: timedelta) -> str:
    minutes = int(window.total_seconds() // 60)
    if minutes % 60 == 0:
        hours = minutes // 60
        return "an hour" if hours == 1 else f"{hours} hours"
    return f"{minutes} minutes"


def open_follow_up(
    session: Session, deps: Deps, source: RequestRow, messages: list[MessageRow]
) -> str:
    """A new request for customer messages that arrived on `source` while its ERP order was
    being created, so they are not part of that order. The messages stay on `source` too;
    both requests get an event naming the other."""
    now = deps.clock()
    first = messages[0]
    row = _new_request(
        session,
        deps,
        request_id=_new_request_id(session, deps),
        channel=source.channel,
        sender=source.sender,
        sender_name=source.sender_name,
        subject=source.subject,
        text=first.text,
        thread=source.thread,
        received_at=first.at,
        customer_id=source.customer_id,
        suggested_customer_id=None,
        now=now,
    )
    for m in messages:
        session.add(
            MessageRow(
                request_id=row.id,
                channel=m.channel,
                external_id=None,
                direction=m.direction,
                kind=m.kind,
                status=m.status,
                error=m.error,
                address=m.address,
                subject=m.subject,
                text=m.text,
                at=m.at,
                source_request_id=m.source_request_id,
            )
        )
    repo.add_event(
        session,
        now,
        f"Opened for the customer message that arrived during the handoff of {source.id} "
        f"({source.erp_order_number}); it is not part of that order",
        row.id,
    )
    repo.add_event(
        session,
        now,
        f"A customer message arrived during the handoff, after the order was sent; it is not "
        f"part of {source.erp_order_number} and was opened as {row.id}",
        source.id,
    )
    return row.id
