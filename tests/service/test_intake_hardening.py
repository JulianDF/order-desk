"""Sender trust, field lengths, message size, the per-sender limit and phone matching."""

from dataclasses import replace
from datetime import UTC, datetime

import pytest
from desk_helpers import CARMEL_PHONE, OLIVE_EMAIL, OLIVE_TEXT, message, receive
from sqlalchemy import select

from fakes import FakeExtractor, line
from order_desk.connectors._limits import MAX_SENDER_NAME
from order_desk.contacts import phones_match
from order_desk.domain import InboundMessage
from order_desk.extraction.base import Draft
from order_desk.service import actions, intake
from order_desk.service.deps import Blocked
from order_desk.service.intake import IntakePolicy
from order_desk.service.views import request_detail
from order_desk.store.tables import EventRow, MessageRow, RequestRow


def _extractor():
    return FakeExtractor({OLIVE_TEXT: Draft([line("BOX-750", 4)])})


def email(text=OLIVE_TEXT, sender=OLIVE_EMAIL, ext="e1", verified=False, thread=None):
    return InboundMessage(
        channel="email",
        external_id=ext,
        sender=sender,
        text=text,
        received_at=datetime.now(UTC),
        thread=thread or f"<{ext}@mail>",
        sender_verified=verified,
    )


def events(deps, rid):
    with deps.session() as s:
        return list(s.scalars(select(EventRow.label).where(EventRow.request_id == rid)))


# ---------- email sender trust ----------


def test_unauthenticated_email_only_suggests_the_customer(make_deps):
    deps = make_deps(_extractor())
    rid = receive(deps, email(verified=False))
    d = request_detail(deps, rid)
    assert d["customer"] is None and d["suggested_customer"]["id"] == "olive"
    assert d["prices_basis"] == "list"
    assert any("not authenticated" in e for e in events(deps, rid))
    actions.pick_customer(deps, rid, "olive")
    assert request_detail(deps, rid)["customer"]["id"] == "olive"


def test_authenticated_email_links_the_customer(make_deps):
    deps = make_deps(_extractor())
    rid = receive(deps, email(verified=True))
    assert request_detail(deps, rid)["customer"]["id"] == "olive"


def test_messages_without_the_flag_keep_linking_directly(make_deps):
    # WhatsApp numbers are verified by the platform; the demo builds plain messages too.
    deps = make_deps(_extractor())
    rid = receive(deps, message(OLIVE_TEXT, OLIVE_EMAIL, "email", ext="plain"))
    assert request_detail(deps, rid)["customer"]["id"] == "olive"
    rid = receive(deps, message(OLIVE_TEXT, CARMEL_PHONE, "whatsapp", ext="wa"))
    assert request_detail(deps, rid)["customer"]["id"] == "carmel"


def test_unauthenticated_reply_on_the_thread_is_flagged(make_deps):
    deps = make_deps(_extractor())
    rid = receive(deps, email(verified=True, ext="e1"))
    actions.send_clarification(deps, rid, "Which size?")
    with deps.session() as s:
        thread = s.get(RequestRow, rid).thread
    again = receive(deps, email(text="the big ones", ext="e2", thread=thread))
    assert again == rid
    assert any("not authenticated" in e for e in events(deps, rid))


# ---------- field lengths ----------


def test_overlong_display_fields_are_shortened_and_ids_bounded(make_deps):
    deps = make_deps()
    msg = replace(
        message("order", OLIVE_EMAIL, "web", ext="r" * 400), sender_name="N" * 500, thread=""
    )
    rid = intake.ingest(deps, msg).request_id
    with deps.session() as s:
        row = s.get(RequestRow, rid)
        assert len(row.sender_name) == MAX_SENDER_NAME
        ext = s.scalar(select(MessageRow.external_id).where(MessageRow.request_id == rid))
        assert len(ext) <= 300
    # The same over-long id again is still recognised as a redelivery.
    assert intake.ingest(deps, msg).request_id is None


def test_overlong_sender_or_thread_is_refused_before_the_database(make_deps):
    deps = make_deps()
    with pytest.raises(ValueError, match="sender"):
        intake.ingest(deps, message("x", "a" * 330 + "@example.com", "email", ext="1"))
    with pytest.raises(ValueError, match="thread"):
        intake.ingest(deps, replace(message("x", OLIVE_EMAIL, "email", ext="2"), thread="t" * 501))


# ---------- message size and the per-sender limit ----------


def test_long_message_is_stored_shortened_with_a_note(make_deps):
    deps = make_deps()
    rid = intake.ingest(deps, message("x" * 20000, ext="big")).request_id
    with deps.session() as s:
        text = s.scalar(select(MessageRow.text).where(MessageRow.request_id == rid))
    assert text.startswith("x" * intake.MAX_TEXT_CHARS)
    assert "12000 more characters not stored" in text
    assert len(text) < intake.MAX_TEXT_CHARS + 100


def test_messages_over_the_hourly_limit_are_stored_but_not_drafted(make_deps):
    deps = make_deps()
    deps.intake_policy = IntakePolicy(rate_per_sender=2)
    results = [intake.ingest(deps, message(f"order {i}", ext=f"m{i}")) for i in range(3)]
    assert [r.needs_draft for r in results] == [True, True, False]
    limited = results[2]
    assert limited.rate_limited and limited.request_id
    d = request_detail(deps, limited.request_id)
    assert d["drafting"] == "rate_limited"
    assert any("no AI draft was run" in e for e in events(deps, limited.request_id))
    with deps.session() as s:
        stored = s.scalars(select(MessageRow.text).where(MessageRow.direction == "in")).all()
    assert "order 2" in stored
    # Another sender is not affected.
    assert intake.ingest(deps, message("hi", OLIVE_EMAIL, "email", ext="o1")).needs_draft


def test_limit_zero_turns_it_off(make_deps):
    deps = make_deps()
    deps.intake_policy = IntakePolicy(rate_per_sender=0)
    assert all(intake.ingest(deps, message(f"o{i}", ext=f"z{i}")).needs_draft for i in range(5))


def test_policy_from_settings():
    from order_desk.config import Settings

    s = Settings(_env_file=None, default_phone_country_code="+972", inbound_rate_per_sender=5)
    p = IntakePolicy.from_settings(s)
    assert (p.phone_country_code, p.rate_per_sender) == ("972", 5)
    assert IntakePolicy.from_settings(Settings(_env_file=None)).rate_per_sender == 30


# ---------- phone numbers ----------


@pytest.mark.parametrize(
    "a,b,cc,same",
    [
        ("+1 655 501 0001", "055-501-0001", "", False),  # another country, same digits
        ("+1 655 501 0001", "055-501-0001", "972", False),
        ("+44 3 1234567", "03-1234567", "", False),
        ("+972 55-501-0001", "0555010001", "972", True),
        ("972555010001", "055-501-0001", "972", True),
        ("+972 55-501-0001", "0555010001", "", False),  # country unknown: no match
        ("055-501-0001", "0555010001", "", True),  # both national, same digits
        ("+972555010001", "972555010001", "", True),
        ("00972555010001", "+972555010001", "", True),
        ("+972555010001", "+972555010002", "", False),
        ("1234", "991234", "", False),
    ],
)
def test_phone_matching_is_exact_after_normalising(a, b, cc, same):
    assert phones_match(a, b, cc) is same


def test_national_number_is_recognised_with_a_country_code(make_deps):
    deps = make_deps()
    rid = intake.ingest(deps, message("hi", "0555010001", ext="n1")).request_id
    assert request_detail(deps, rid)["customer"] is None
    deps.intake_policy = IntakePolicy(phone_country_code="972")
    rid = intake.ingest(deps, message("hi", "0555010001", ext="n2")).request_id
    assert request_detail(deps, rid)["customer"]["id"] == "carmel"


def test_foreign_number_with_the_same_digits_is_not_recognised(make_deps):
    deps = make_deps()
    rid = intake.ingest(deps, message("hi", "+16555010001", ext="f1")).request_id
    assert request_detail(deps, rid)["customer"] is None


# ---------- replies go to exactly one address ----------


def test_reply_to_a_multi_address_sender_is_blocked(make_deps, channels):
    deps = make_deps()
    sender = f"Olive <{OLIVE_EMAIL}>, attacker@example.net"
    rid = intake.ingest(deps, message("hi", sender, "email", ext="multi")).request_id
    with pytest.raises(Blocked, match="exactly one email address"):
        actions.send_reply(deps, rid, "Hello")
    assert channels["email"].sent == []
