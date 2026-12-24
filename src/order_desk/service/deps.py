"""What every use case needs, and the errors use cases raise.

Use cases are plain functions taking `Deps` first. Each opens its own database session, so
the API, the webhook handlers and the drafting worker all call them the same way.
"""

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from order_desk.connectors.base import ChannelConnector, ErpConnector
from order_desk.db import read_session
from order_desk.extraction.base import Extractor
from order_desk.rules import DEFAULT_MAX_LINE_QTY, DEFAULT_STOCK_MAX_AGE
from order_desk.service.catalog_links import CatalogLinks

DEFAULT_HANDOFF_RETRY_WAIT = timedelta(seconds=120)

Runner = Callable[[Callable[[], None]], None]


def utc_now() -> datetime:
    return datetime.now(UTC)


def run_now(job: Callable[[], None]) -> None:
    """A runner that does the work immediately, for tests and the demo seeding."""
    job()


@dataclass
class Deps:
    engine: Engine
    session_factory: sessionmaker[Session]
    erp: ErpConnector
    erp_name: str
    channels: dict[str, ChannelConnector]  # keyed by channel: "whatsapp", "email", "web"
    extractor: Extractor | None = None
    clock: Callable[[], datetime] = utc_now
    runner: Runner = run_now  # runs drafting after the webhook has answered
    max_qty: int = DEFAULT_MAX_LINE_QTY
    stock_max_age: timedelta = DEFAULT_STOCK_MAX_AGE
    request_prefix: str = "R-"
    # Demo mode only: names of extra actions a request currently offers (see service.demo).
    extra_actions: Callable[[str], list[str]] | None = None
    demo_mode: bool = False
    currency: str = ""  # display only
    # Approved accessories and substitutes from CATALOG_LINKS_FILE, merged on every sync.
    catalog_links: CatalogLinks | None = None
    # After a create call the ERP did not answer, how long a retry only looks the order up
    # instead of creating it again (the first call may still take effect). Not used in demo
    # mode, whose simulated ERP fails only before creating.
    handoff_retry_wait: timedelta = DEFAULT_HANDOFF_RETRY_WAIT
    # Intake settings (service.intake.IntakePolicy); None means its defaults.
    intake_policy: Any = None
    channel_labels: dict[str, str] = field(
        default_factory=lambda: {"whatsapp": "WhatsApp", "email": "Email", "web": "Website"}
    )

    @property
    def draft_name(self) -> str:
        """What events call a draft. Demo mode calls no model: its drafts are samples."""
        return "Sample draft" if self.demo_mode else "AI draft"

    def session(self) -> Session:
        return self.session_factory()

    def read_session(self) -> Session:
        """A session for views that only read: see db.read_session."""
        return read_session(self.session_factory)


class ServiceError(Exception):
    """Base class. The message is shown to the clerk as is."""


class NotFound(ServiceError):
    """Unknown request, line, customer, product or connection."""


class Blocked(ServiceError):
    """The action is not allowed in the current state; the message is the rule's reason."""


class Invalid(ServiceError):
    """The input is malformed."""


class UpstreamFailed(ServiceError):
    """The ERP or a channel failed or refused. What was recorded is already committed."""


class StaleRequest(Blocked):
    """The save was made from an outdated view of the request (`expected_version`)."""
