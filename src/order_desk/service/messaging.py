"""Sending to the customer on the request's own thread: replies, clarifications, confirmations."""

import logging
from dataclasses import dataclass
from email.utils import parseaddr

from sqlalchemy.orm import Session

from order_desk.connectors.base import ChannelConnector, ChannelError
from order_desk.service.context import get_row
from order_desk.service.deps import Blocked, Deps
from order_desk.store import repo
from order_desk.store.tables import MessageRow, RequestRow

log = logging.getLogger(__name__)


@dataclass
class Target:
    channel: str
    connector: ChannelConnector
    recipient: str
    thread: str


def email_address(sender: str) -> str:
    address = parseaddr(sender)[1]
    return address if "@" in address else ""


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
        channel, recipient, thread = "email", email_address(row.sender) or row.sender, row.thread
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
    try:
        return target.connector.send(target.recipient, text, target.thread), ""
    except ChannelError as exc:
        return None, str(exc) or exc.__class__.__name__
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
        except Blocked as exc:
            row.confirmation = "failed"
            repo.add_event(session, deps.clock(), f"Confirmation not sent: {exc}", row.id)
            session.commit()
            return
        text = confirmation_text(row)
    external_id, error = deliver(target, text)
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
        else:
            row.confirmation = "failed"
            repo.add_event(session, now, f"Confirmation could not be sent: {error}", row.id)
        session.commit()
