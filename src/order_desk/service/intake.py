"""Taking in a customer message: ignore redeliveries, recognise the sender, attach or open.

This runs inside the webhook request, so it only writes to the database. The model call
happens afterwards, through `Deps.runner`.
"""

import re
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from order_desk.domain import InboundMessage
from order_desk.service.context import LOCKED_STATUSES, claim_live
from order_desk.service.deps import Deps
from order_desk.service.messaging import email_address
from order_desk.store import repo
from order_desk.store.tables import CustomerRow, MessageRow, RequestRow

REQUEST_COUNTER = "request"
FIRST_REQUEST_NUMBER = 1001
MIN_PHONE_DIGITS = 8
PREVIEW_LENGTH = 160


@dataclass
class IngestResult:
    request_id: str | None  # None when the message was a redelivery

    @property
    def needs_draft(self) -> bool:
        return self.request_id is not None


def phone_digits(value: str) -> str:
    """Digits only, without an international "00" prefix."""
    digits = re.sub(r"\D", "", value)
    return digits[2:] if digits.startswith("00") else digits


def phones_match(a: str, b: str) -> bool:
    """Same number written in different formats: +972 55-501-0001, 972555010001, 0555010001.

    Leading zeros (a national trunk prefix) are dropped, then one number must end with the
    other, which must still have enough digits to be a whole subscriber number.
    """
    da, db = phone_digits(a).lstrip("0"), phone_digits(b).lstrip("0")
    if not da or not db:
        return False
    if da == db:
        return True
    short, long = sorted((da, db), key=len)
    return len(short) >= MIN_PHONE_DIGITS and long.endswith(short)


def sender_key(sender: str) -> str:
    """A stable form of the sender for matching replies: an email address or phone digits."""
    address = email_address(sender)
    if address:
        return address.lower()
    return phone_digits(sender).lstrip("0") or sender.strip().lower()


def recognise(session: Session, sender: str) -> str | None:
    """The customer whose phone number or email address matches the sender, if exactly one."""
    address = email_address(sender).lower()
    matches = []
    for row in session.scalars(select(CustomerRow)):
        if address:
            if any(address == e.strip().lower() for e in row.emails or ()):
                matches.append(row.id)
        elif any(phones_match(sender, p) for p in row.phones or ()):
            matches.append(row.id)
    return matches[0] if len(matches) == 1 else None


def _bare_id(value: str) -> str:
    """An email Message-ID without its angle brackets, for comparing thread keys."""
    return value.strip().strip("<>").strip()


def _sent_email_ids(session: Session, request_id: str) -> set[str]:
    rows = session.scalars(
        select(MessageRow.external_id).where(
            MessageRow.request_id == request_id,
            MessageRow.direction == "out",
            MessageRow.channel == "email",
            MessageRow.external_id.is_not(None),
        )
    )
    return {_bare_id(x) for x in rows if x}


def on_thread(session: Session, row: RequestRow, message: InboundMessage, key: str) -> bool:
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
    return row.channel in ("email", "web") and thread in _sent_email_ids(session, row.id)


def _thread_requests(session: Session, message: InboundMessage, key: str) -> list[RequestRow]:
    """Requests whose thread this message continues, newest first."""
    stmt = (
        select(RequestRow)
        .where(RequestRow.sender_key == key)
        .order_by(RequestRow.received_at.desc(), RequestRow.created_at.desc())
    )
    return [r for r in session.scalars(stmt) if on_thread(session, r, message, key)]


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
        sender_name=sender_name,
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


def _attach(session: Session, deps: Deps, row: RequestRow, label: str, now) -> None:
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
    row.updated_at = now


def ingest(deps: Deps, message: InboundMessage, *, request_id: str | None = None) -> IngestResult:
    """Store an inbound message. `request_id` is for the demo seeding only, which keeps the
    sample ids; everything else gets the next running number.

    A redelivery (same channel and provider message id) is ignored. Any other database
    error is raised, so the webhook fails and the provider delivers the message again.
    """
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
    with deps.session() as session:
        if _seen(session, message):
            return IngestResult(None)
        now = deps.clock()
        key = sender_key(message.sender)
        label = deps.channel_labels.get(message.channel, message.channel)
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
            _attach(session, deps, row, label, now)
        else:
            recognised = recognise(session, message.sender)
            # A website form is filled in by anyone: what it says about who is writing is
            # only a suggestion until the clerk confirms it.
            typed = message.channel == "web"
            row = _new_request(
                session,
                deps,
                request_id=request_id or _new_request_id(session, deps),
                channel=message.channel,
                sender=message.sender,
                sender_name=message.sender_name,
                subject=message.subject,
                text=message.text,
                thread=message.thread,
                received_at=message.received_at,
                customer_id=None if typed else recognised,
                suggested_customer_id=recognised if typed else None,
                now=now,
            )
            repo.add_event(session, now, f"{label} request received", row.id)
            if recognised and typed:
                name = repo.customer(session, recognised).name
                repo.add_event(
                    session,
                    now,
                    f"Form details match {name}; confirm the customer before approving",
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
                text=message.text,
                at=message.received_at,
                source_request_id=row.id,
            )
        )
        session.commit()
        return IngestResult(row.id)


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
