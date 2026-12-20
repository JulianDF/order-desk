"""Sending to the customer on the request's own thread: replies, clarifications, confirmations."""

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from order_desk.connectors._limits import single_address
from order_desk.connectors.base import ChannelConnector, ChannelError
from order_desk.service.context import get_row
from order_desk.service.deps import Blocked, Deps
from order_desk.store import repo
from order_desk.store.tables import MessageRow, RequestRow

log = logging.getLogger(__name__)

# Start of the error recorded for a send whose outcome is unknown: the provider may have
# accepted it before the connection failed, so a retry may deliver it a second time.
OUTCOME_UNKNOWN = "Outcome unknown, it may already have been delivered: "

# WhatsApp allows free-form text only within 24 hours of the customer's last message. A
# few minutes are kept in hand for the time the send itself takes.
WHATSAPP_WINDOW = timedelta(hours=24) - timedelta(minutes=5)


@dataclass
class Target:
    channel: str
    connector: ChannelConnector
    recipient: str
    thread: str


def email_address(sender: str) -> str:
    """The one email address in `sender`; "" when there is none or more than one."""
    return single_address(sender)


def reply_target(session: Session, deps: Deps, row: RequestRow) -> Target:
    """Where a message to this customer goes. Raises Blocked with the reason it cannot go.

    WhatsApp and email answer on the same thread. A website form has no thread, so the
    answer goes by email when the form gave an address and the mailbox can send.
    """
    if row.channel == "web":
        recipient = email_address(row.sender)
        if not recipient:
            raise Blocked("The website form gave no email address to reply to.")
        channel, thread = "email", ""
    elif row.channel == "email":
        # Never the raw header: with several addresses in it the reply would go to all.
        recipient = email_address(row.sender)
        if not recipient:
            raise Blocked("The sender's address is not exactly one email address to reply to.")
        channel, thread = "email", row.thread
    else:
        channel, recipient, thread = row.channel, row.sender, row.thread
    connector = deps.channels.get(channel)
    label = deps.channel_labels.get(channel, channel)
    if connector is None:
        raise Blocked(f"{label} is not configured, so this customer cannot be answered.")
    if repo.is_paused(session, channel):
        raise Blocked(f"{label} is paused. Reconnect it before sending a reply.")
    return Target(channel, connector, recipient, thread)


def can_reply(session: Session, deps: Deps, row: RequestRow) -> bool:
    try:
        reply_target(session, deps, row)
    except Blocked:
        return False
    return True


def deliver(target: Target, text: str) -> tuple[str | None, str]:
    """Send on the channel. Returns (provider message id, "") or (None, the error).

    Called outside any database transaction. Any exception counts as a failed send, not
    only ChannelError: a send must never break the use case that records its outcome.
    """
    return _attempt(target, lambda: target.connector.send(target.recipient, text, target.thread))


def _attempt(target: Target, send) -> tuple[str | None, str]:
    try:
        return send(), ""
    except ChannelError as exc:
        error = str(exc) or exc.__class__.__name__
        if getattr(exc, "delivery_unknown", False):
            return None, OUTCOME_UNKNOWN + error
        return None, error
    except Exception as exc:
        log.exception("sending on %s failed unexpectedly", target.channel)
        return None, f"Unexpected error while sending: {exc or exc.__class__.__name__}"


def record(
    session: Session,
    deps: Deps,
    row: RequestRow,
    target: Target,
    text: str,
    kind: str,
    external_id: str | None,
    error: str,
) -> None:
    """Record an outbound message: sent with its provider id, or failed with the error."""
    session.add(
        MessageRow(
            request_id=row.id,
            channel=target.channel,
            external_id=external_id if not error else None,
            direction="out",
            kind=kind,
            status="failed" if error else "sent",
            error=error,
            address=target.recipient,
            text=text,
            at=deps.clock(),
            source_request_id=row.id,
        )
    )


def confirmation_text(row: RequestRow) -> str:
    return f"Thank you. Your order is confirmed. Order number: {row.erp_order_number}."


def outcome_unknown(error: str) -> bool:
    return error.startswith(OUTCOME_UNKNOWN)


def _last_inbound(session: Session, row: RequestRow, channel: str) -> datetime | None:
    return session.scalar(
        select(func.max(MessageRow.at)).where(
            MessageRow.request_id == row.id,
            MessageRow.direction == "in",
            MessageRow.channel == channel,
        )
    )


def confirmation_outcome_unknown(session: Session, row: RequestRow) -> bool:
    """Whether an earlier confirmation send of this request ended with an unknown outcome."""
    errors = session.scalars(
        select(MessageRow.error).where(
            MessageRow.request_id == row.id,
            MessageRow.direction == "out",
            MessageRow.kind == "confirmation",
        )
    )
    return any(outcome_unknown(e or "") for e in errors)


def _confirmation_send(session: Session, deps: Deps, row: RequestRow, target: Target):
    """How to send the confirmation: free-form text, or WhatsApp's template message when the
    customer's last message is older than WhatsApp's 24-hour window. Raises Blocked when the
    window has closed and no template is configured."""
    text = confirmation_text(row)
    if target.channel == "whatsapp":
        last = _last_inbound(session, row, "whatsapp")
        if last is not None and deps.clock() - _aware(last) > WHATSAPP_WINDOW:
            send_template = getattr(target.connector, "send_order_number", None)
            if send_template is None or not getattr(target.connector, "confirmation_template", ""):
                raise Blocked(
                    "The customer's last WhatsApp message is more than 24 hours old, so "
                    "WhatsApp accepts only an approved template message. Set "
                    "WHATSAPP_CONFIRMATION_TEMPLATE, or give the customer the order number "
                    "another way."
                )
            number = row.erp_order_number or ""
            return text, lambda: send_template(target.recipient, number)
    return text, lambda: target.connector.send(target.recipient, text, target.thread)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def send_confirmation(deps: Deps, request_id: str) -> None:
    """Send the ERP order number to the customer. A failure is recorded and never touches the
    order; the clerk can retry the confirmation on its own. The send happens outside any
    database transaction."""
    with deps.session() as session:
        row = get_row(session, request_id)
        if not row.erp_order_number:
            raise Blocked("There is no ERP order to confirm yet.")
        if row.confirmation == "sent":
            raise Blocked("The confirmation was already sent.")
        try:
            target = reply_target(session, deps, row)
            text, send = _confirmation_send(session, deps, row, target)
        except Blocked as exc:
            row.confirmation = "failed"
            repo.add_event(session, deps.clock(), f"Confirmation not sent: {exc}", row.id)
            session.commit()
            return
        if confirmation_outcome_unknown(session, row):
            repo.add_event(
                session,
                deps.clock(),
                "Sending the confirmation again although an earlier attempt may already have "
                "reached the customer",
                row.id,
            )
            session.commit()
    external_id, error = _attempt(target, send)
    with deps.session() as session:
        row = get_row(session, request_id, lock=True)
        record(session, deps, row, target, text, "confirmation", external_id, error)
        now = deps.clock()
        label = deps.channel_labels.get(target.channel, target.channel)
        if not error:
            row.confirmation = "sent"
            repo.add_event(
                session,
                now,
                f"Order number {row.erp_order_number} sent to the customer ({label})",
                row.id,
            )
        elif outcome_unknown(error):
            row.confirmation = "failed"
            repo.add_event(
                session,
                now,
                "The confirmation may already have been delivered: the channel did not answer "
                "clearly. Check with the customer before retrying, or the order number may "
                f"arrive twice. ({error.removeprefix(OUTCOME_UNKNOWN)})",
                row.id,
            )
        else:
            row.confirmation = "failed"
            repo.add_event(session, now, f"Confirmation could not be sent: {error}", row.id)
        session.commit()
