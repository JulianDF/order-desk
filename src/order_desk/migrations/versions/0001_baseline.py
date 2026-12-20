"""Baseline: the full schema of the order desk.

Revision ID: 0001
Revises:
Create Date: 2026-12-18
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Column types as the models store them: store.types.UtcDateTime is a naive UTC DateTime,
# store.types.DecimalText is exact decimal text in a String(40).
UTC_DATETIME = sa.DateTime()
DECIMAL_TEXT = sa.String(40)


def upgrade() -> None:
    op.create_table(
        "requests",
        sa.Column("id", sa.String(40), nullable=False),
        sa.Column("channel", sa.String(20), nullable=False),
        sa.Column("sender", sa.String(320), nullable=False),
        sa.Column("sender_key", sa.String(320), nullable=False),
        sa.Column("sender_name", sa.String(200), nullable=False),
        sa.Column("subject", sa.String(300), nullable=False),
        sa.Column("preview", sa.String(300), nullable=False),
        sa.Column("thread", sa.String(500), nullable=False),
        sa.Column("received_at", UTC_DATETIME, nullable=False),
        sa.Column("customer_id", sa.String(100), nullable=True),
        sa.Column("suggested_customer_id", sa.String(100), nullable=True),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("duplicate_of", sa.String(40), nullable=True),
        sa.Column("duplicate_resolved", sa.Boolean(), nullable=False),
        sa.Column("awaiting_reply", sa.Boolean(), nullable=False),
        sa.Column("approved", sa.Boolean(), nullable=False),
        sa.Column("approved_snapshot", sa.JSON(), nullable=True),
        sa.Column("stock_checked_at", UTC_DATETIME, nullable=True),
        sa.Column("erp_order_number", sa.String(100), nullable=True),
        sa.Column("drafting", sa.String(20), nullable=False),
        sa.Column("quoted_references", sa.JSON(), nullable=False),
        sa.Column("suggested_clarification", sa.Text(), nullable=False),
        sa.Column("owner", sa.String(100), nullable=False),
        sa.Column("notes", sa.Text(), nullable=False),
        sa.Column("reference", sa.String(25), nullable=True),
        sa.Column("handoff_attempts", sa.Integer(), nullable=False),
        sa.Column("handoff_claimed_at", UTC_DATETIME, nullable=True),
        sa.Column("handoff_claim_token", sa.String(32), nullable=True),
        sa.Column("create_unanswered_at", UTC_DATETIME, nullable=True),
        sa.Column("sent_order", sa.JSON(), nullable=True),
        sa.Column("reconcile", sa.Text(), nullable=False),
        sa.Column("submitted_at", UTC_DATETIME, nullable=True),
        sa.Column("submitted_total", DECIMAL_TEXT, nullable=True),
        sa.Column("erp_total", DECIMAL_TEXT, nullable=True),
        sa.Column("snapshot", sa.JSON(), nullable=True),
        sa.Column("confirmation", sa.String(20), nullable=False),
        sa.Column("created_at", UTC_DATETIME, nullable=False),
        sa.Column("updated_at", UTC_DATETIME, nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_requests")),
        sa.UniqueConstraint("reference", name=op.f("uq_requests_reference")),
    )
    op.create_index(op.f("ix_requests_sender_key"), "requests", ["sender_key"])
    op.create_index(op.f("ix_requests_customer_id"), "requests", ["customer_id"])
    op.create_index(op.f("ix_requests_status"), "requests", ["status"])

    op.create_table(
        "lines",
        sa.Column("pk", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("request_id", sa.String(40), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("line_id", sa.String(20), nullable=False),
        sa.Column("sku", sa.String(100), nullable=True),
        sa.Column("qty", sa.Float(), nullable=True),
        sa.Column("unit", sa.String(40), nullable=True),
        sa.Column("sku_confirmed", sa.Boolean(), nullable=False),
        sa.Column("unit_confirmed", sa.Boolean(), nullable=False),
        sa.Column("qty_confirmed", sa.Boolean(), nullable=False),
        sa.Column("reviewed", sa.Boolean(), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("candidates", sa.JSON(), nullable=False),
        sa.Column("for_line", sa.String(20), nullable=True),
        sa.Column("substituted_from", sa.String(100), nullable=True),
        sa.Column("clerk_choices", sa.JSON(), nullable=False),
        sa.ForeignKeyConstraint(
            ["request_id"],
            ["requests.id"],
            name=op.f("fk_lines_request_id_requests"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("pk", name=op.f("pk_lines")),
        sa.UniqueConstraint("request_id", "line_id", name=op.f("uq_lines_request_id_line_id")),
    )

    op.create_table(
        "messages",
        sa.Column("pk", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("request_id", sa.String(40), nullable=False),
        sa.Column("channel", sa.String(20), nullable=False),
        sa.Column("external_id", sa.String(300), nullable=True),
        sa.Column("direction", sa.String(3), nullable=False),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("error", sa.Text(), nullable=False),
        sa.Column("address", sa.String(320), nullable=False),
        sa.Column("subject", sa.String(300), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("at", UTC_DATETIME, nullable=False),
        sa.Column("source_request_id", sa.String(40), nullable=False),
        sa.ForeignKeyConstraint(
            ["request_id"],
            ["requests.id"],
            name=op.f("fk_messages_request_id_requests"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("pk", name=op.f("pk_messages")),
        sa.UniqueConstraint("channel", "external_id", name=op.f("uq_messages_channel_external_id")),
    )
    op.create_index(op.f("ix_messages_request_id"), "messages", ["request_id"])

    op.create_table(
        "events",
        sa.Column("pk", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("request_id", sa.String(40), nullable=True),
        sa.Column("at", UTC_DATETIME, nullable=False),
        sa.Column("label", sa.Text(), nullable=False),
        sa.Column("actor", sa.String(200), nullable=True),
        sa.PrimaryKeyConstraint("pk", name=op.f("pk_events")),
    )
    op.create_index(op.f("ix_events_request_id"), "events", ["request_id"])
    op.create_index(op.f("ix_events_at"), "events", ["at"])

    op.create_table(
        "products",
        sa.Column("sku", sa.String(100), nullable=False),
        sa.Column("name", sa.String(300), nullable=False),
        sa.Column("category", sa.String(100), nullable=False),
        sa.Column("units", sa.JSON(), nullable=False),
        sa.Column("stock", sa.Integer(), nullable=False),
        sa.Column("list_price", DECIMAL_TEXT, nullable=False),
        sa.Column("fits", sa.JSON(), nullable=False),
        sa.Column("substitutes", sa.JSON(), nullable=False),
        sa.Column("read_at", UTC_DATETIME, nullable=False),
        sa.Column("stock_read_at", UTC_DATETIME, nullable=False),
        sa.PrimaryKeyConstraint("sku", name=op.f("pk_products")),
    )

    op.create_table(
        "customers",
        sa.Column("id", sa.String(100), nullable=False),
        sa.Column("name", sa.String(300), nullable=False),
        sa.Column("contact", sa.String(200), nullable=False),
        sa.Column("phones", sa.JSON(), nullable=False),
        sa.Column("emails", sa.JSON(), nullable=False),
        sa.Column("delivery", sa.String(300), nullable=False),
        sa.Column("read_at", UTC_DATETIME, nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_customers")),
    )

    op.create_table(
        "customer_contacts",
        sa.Column("pk", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("customer_id", sa.String(100), nullable=False),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("value", sa.String(320), nullable=False),
        sa.ForeignKeyConstraint(
            ["customer_id"],
            ["customers.id"],
            name=op.f("fk_customer_contacts_customer_id_customers"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("pk", name=op.f("pk_customer_contacts")),
        sa.UniqueConstraint(
            "kind",
            "value",
            "customer_id",
            name=op.f("uq_customer_contacts_kind_value_customer_id"),
        ),
    )
    op.create_index(op.f("ix_customer_contacts_customer_id"), "customer_contacts", ["customer_id"])

    op.create_table(
        "prices",
        sa.Column("customer_id", sa.String(100), nullable=False),
        sa.Column("sku", sa.String(100), nullable=False),
        sa.Column("unit_price", DECIMAL_TEXT, nullable=False),
        sa.Column("read_at", UTC_DATETIME, nullable=False),
        sa.PrimaryKeyConstraint("customer_id", "sku", name=op.f("pk_prices")),
    )

    op.create_table(
        "connections",
        sa.Column("name", sa.String(20), nullable=False),
        sa.Column("paused", sa.Boolean(), nullable=False),
        sa.Column("last_error", sa.Text(), nullable=False),
        sa.Column("last_error_at", UTC_DATETIME, nullable=True),
        sa.PrimaryKeyConstraint("name", name=op.f("pk_connections")),
    )

    op.create_table(
        "counters",
        sa.Column("name", sa.String(40), nullable=False),
        sa.Column("value", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("name", name=op.f("pk_counters")),
    )

    op.create_table(
        "revoked_sessions",
        sa.Column("sid", sa.String(64), nullable=False),
        sa.Column("expires_at", sa.Float(), nullable=False),
        sa.PrimaryKeyConstraint("sid", name=op.f("pk_revoked_sessions")),
    )
    op.create_index(op.f("ix_revoked_sessions_expires_at"), "revoked_sessions", ["expires_at"])


def downgrade() -> None:
    op.drop_table("revoked_sessions")
    op.drop_table("counters")
    op.drop_table("connections")
    op.drop_table("prices")
    op.drop_table("customer_contacts")
    op.drop_table("customers")
    op.drop_table("products")
    op.drop_table("events")
    op.drop_table("messages")
    op.drop_table("lines")
    op.drop_table("requests")
