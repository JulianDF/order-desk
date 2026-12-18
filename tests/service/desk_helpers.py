"""Helpers shared by the service tests."""

from datetime import UTC, datetime

from order_desk.domain import InboundMessage
from order_desk.service import actions, drafting, intake
from order_desk.service.deps import Deps

CARMEL_PHONE = "+972555010001"  # demo customer phone numbers and addresses
OLIVE_EMAIL = "orders@olive.example"
OLIVE_TEXT = "Please send 4 cartons of the 750 ml containers."


def message(text: str, sender: str = CARMEL_PHONE, channel: str = "whatsapp", ext: str = ""):
    return InboundMessage(
        channel=channel,
        external_id=ext or f"ext-{abs(hash((text, sender, channel)))}",
        sender=sender,
        text=text,
        received_at=datetime.now(UTC),
        thread=sender if channel == "whatsapp" else f"<thread-{ext or abs(hash(text))}@mail>",
    )


def receive(deps: Deps, msg: InboundMessage) -> str:
    """Ingest and draft, as the webhook and the drafting worker do."""
    result = intake.ingest(deps, msg)
    drafting.draft(deps, result.request_id)
    return result.request_id


def approved_request(deps: Deps, *, approve: bool = True, review: bool = True) -> str:
    """An email order from a known customer, drafted, and by default reviewed and approved."""
    rid = receive(deps, message(OLIVE_TEXT, OLIVE_EMAIL, "email"))
    if review:
        actions.review_all(deps, rid)
    if approve:
        actions.approve(deps, rid)
    return rid
