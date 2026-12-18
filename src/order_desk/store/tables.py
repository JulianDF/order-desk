"""Tables of the order desk. Created at startup with `Base.metadata.create_all`.

Catalog, customers and prices are a cache of what the ERP last answered, with the time it
answered. The ERP stays the owner of that data.
"""

from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import JSON, Boolean, Float, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from order_desk.db import Base
from order_desk.store.types import DecimalText, UtcDateTime


class RequestRow(Base):
    """One customer request: its thread, its draft order and where it is in the workflow."""

    __tablename__ = "requests"

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    channel: Mapped[str] = mapped_column(String(20))
    sender: Mapped[str] = mapped_column(String(320))
    sender_key: Mapped[str] = mapped_column(String(320), index=True)  # normalised for matching
    sender_name: Mapped[str] = mapped_column(String(200), default="")
    subject: Mapped[str] = mapped_column(String(300), default="")
    preview: Mapped[str] = mapped_column(String(300), default="")
    thread: Mapped[str] = mapped_column(String(500), default="")  # provider thread key
    received_at: Mapped[datetime] = mapped_column(UtcDateTime)

    # Rule-relevant fields of domain.Order.
    customer_id: Mapped[str | None] = mapped_column(String(100), index=True)
    # A customer recognised from details an anonymous sender typed (the website form). It
    # is only a suggestion: the clerk must confirm it before it becomes `customer_id`.
    suggested_customer_id: Mapped[str | None] = mapped_column(String(100))
    status: Mapped[str] = mapped_column(String(20), default="open", index=True)
    duplicate_of: Mapped[str | None] = mapped_column(String(40))
    duplicate_resolved: Mapped[bool] = mapped_column(Boolean, default=False)
    awaiting_reply: Mapped[bool] = mapped_column(Boolean, default=False)
    approved: Mapped[bool] = mapped_column(Boolean, default=False)
    # What the clerk approved: per line sku, qty, unit, base_qty, unit_price, amount, and
    # the total. Handoff sends exactly this or withdraws the approval.
    approved_snapshot: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    stock_checked_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    erp_order_number: Mapped[str | None] = mapped_column(String(100))

    # Drafting: "pending", "drafted", "failed" or "unavailable" (no model configured).
    drafting: Mapped[str] = mapped_column(String(20), default="pending")
    quoted_references: Mapped[list[str]] = mapped_column(JSON, default=list)
    suggested_clarification: Mapped[str] = mapped_column(Text, default="")

    owner: Mapped[str] = mapped_column(String(100), default="")
    notes: Mapped[str] = mapped_column(Text, default="")

    # Handoff. `reference` is fixed before the first attempt and sent to the ERP.
    reference: Mapped[str | None] = mapped_column(String(25), unique=True)
    handoff_attempts: Mapped[int] = mapped_column(Integer, default=0)
    # Set while one handoff talks to the ERP, so a second one cannot run at the same time.
    handoff_claimed_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    # Set when a create call to the ERP went unanswered: it may still take effect, so a
    # retry only looks the order up until HANDOFF_RETRY_WAIT_SECONDS have passed.
    create_unanswered_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    submitted_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    submitted_total: Mapped[Decimal | None] = mapped_column(DecimalText)
    # The order total the ERP reports for the order it holds (before tax), when it reports one.
    erp_total: Mapped[Decimal | None] = mapped_column(DecimalText)
    snapshot: Mapped[list[dict[str, Any]] | None] = mapped_column(JSON)
    # Confirmation to the customer: "" (not yet), "sent" or "failed".
    confirmation: Mapped[str] = mapped_column(String(20), default="")

    created_at: Mapped[datetime] = mapped_column(UtcDateTime)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime)

    lines: Mapped[list["LineRow"]] = relationship(
        order_by="LineRow.position", cascade="all, delete-orphan", lazy="selectin"
    )


class LineRow(Base):
    __tablename__ = "lines"
    __table_args__ = (UniqueConstraint("request_id", "line_id"),)

    pk: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    request_id: Mapped[str] = mapped_column(ForeignKey("requests.id", ondelete="CASCADE"))
    position: Mapped[int] = mapped_column(Integer)
    line_id: Mapped[str] = mapped_column(String(20))
    sku: Mapped[str | None] = mapped_column(String(100))
    qty: Mapped[float | None] = mapped_column(Float)
    unit: Mapped[str | None] = mapped_column(String(40))
    sku_confirmed: Mapped[bool] = mapped_column(Boolean)
    unit_confirmed: Mapped[bool] = mapped_column(Boolean)
    qty_confirmed: Mapped[bool] = mapped_column(Boolean)
    reviewed: Mapped[bool] = mapped_column(Boolean)
    source: Mapped[str] = mapped_column(Text, default="")
    reason: Mapped[str] = mapped_column(Text, default="")
    candidates: Mapped[list[str]] = mapped_column(JSON, default=list)
    for_line: Mapped[str | None] = mapped_column(String(20))
    substituted_from: Mapped[str | None] = mapped_column(String(100))
    clerk_choices: Mapped[list[str]] = mapped_column(JSON, default=list)


class MessageRow(Base):
    """A message on a request's thread, inbound or outbound.

    (channel, external_id) is unique so a webhook redelivery is recognised. Copies made when
    a duplicate is linked, and failed sends, have no external id.
    """

    __tablename__ = "messages"
    __table_args__ = (UniqueConstraint("channel", "external_id"),)

    pk: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    request_id: Mapped[str] = mapped_column(
        ForeignKey("requests.id", ondelete="CASCADE"), index=True
    )
    channel: Mapped[str] = mapped_column(String(20))
    external_id: Mapped[str | None] = mapped_column(String(300))
    direction: Mapped[str] = mapped_column(String(3))  # "in" or "out"
    # "customer", "clarification", "reply" or "confirmation".
    kind: Mapped[str] = mapped_column(String(20), default="customer")
    status: Mapped[str] = mapped_column(String(20), default="received")  # received, sent, failed
    error: Mapped[str] = mapped_column(Text, default="")
    address: Mapped[str] = mapped_column(String(320), default="")  # sender or recipient
    subject: Mapped[str] = mapped_column(String(300), default="")
    text: Mapped[str] = mapped_column(Text)
    at: Mapped[datetime] = mapped_column(UtcDateTime)
    source_request_id: Mapped[str] = mapped_column(String(40))


class EventRow(Base):
    """Request history and the global activity feed (events without a request id)."""

    __tablename__ = "events"

    pk: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    request_id: Mapped[str | None] = mapped_column(String(40), index=True)
    at: Mapped[datetime] = mapped_column(UtcDateTime, index=True)
    label: Mapped[str] = mapped_column(Text)


class ProductRow(Base):
    __tablename__ = "products"

    sku: Mapped[str] = mapped_column(String(100), primary_key=True)
    name: Mapped[str] = mapped_column(String(300))
    category: Mapped[str] = mapped_column(String(100), default="")
    units: Mapped[dict[str, int]] = mapped_column(JSON)
    stock: Mapped[int] = mapped_column(Integer, default=0)
    list_price: Mapped[Decimal] = mapped_column(DecimalText)
    fits: Mapped[list[str]] = mapped_column(JSON, default=list)
    substitutes: Mapped[list[str]] = mapped_column(JSON, default=list)
    read_at: Mapped[datetime] = mapped_column(UtcDateTime)  # catalog read
    stock_read_at: Mapped[datetime] = mapped_column(UtcDateTime)


class CustomerRow(Base):
    __tablename__ = "customers"

    id: Mapped[str] = mapped_column(String(100), primary_key=True)
    name: Mapped[str] = mapped_column(String(300))
    contact: Mapped[str] = mapped_column(String(200), default="")
    phones: Mapped[list[str]] = mapped_column(JSON, default=list)
    emails: Mapped[list[str]] = mapped_column(JSON, default=list)
    delivery: Mapped[str] = mapped_column(String(300), default="")
    read_at: Mapped[datetime] = mapped_column(UtcDateTime)


class PriceRow(Base):
    """A customer's price per base unit for one SKU, as the ERP last answered."""

    __tablename__ = "prices"

    customer_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    sku: Mapped[str] = mapped_column(String(100), primary_key=True)
    unit_price: Mapped[Decimal] = mapped_column(DecimalText)
    read_at: Mapped[datetime] = mapped_column(UtcDateTime)


class ConnectionRow(Base):
    """Pause state of a channel or the ERP, and the last problem seen talking to it."""

    __tablename__ = "connections"

    name: Mapped[str] = mapped_column(String(20), primary_key=True)
    paused: Mapped[bool] = mapped_column(Boolean, default=False)
    last_error: Mapped[str] = mapped_column(Text, default="")
    last_error_at: Mapped[datetime | None] = mapped_column(UtcDateTime)


class CounterRow(Base):
    """Running numbers, such as the next request id."""

    __tablename__ = "counters"

    name: Mapped[str] = mapped_column(String(40), primary_key=True)
    value: Mapped[int] = mapped_column(Integer)
