"""The ERP order number goes back to the customer on the same thread."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from desk_helpers import OLIVE_EMAIL, OLIVE_TEXT, approved_request, message, receive
from sqlalchemy import select

from fakes import FakeChannel, FakeExtractor, line
from order_desk.connectors.base import ChannelError
from order_desk.extraction.base import Draft
from order_desk.service import actions, handoff
from order_desk.service.deps import Blocked
from order_desk.service.views import request_detail
from order_desk.store.tables import EventRow


def _extractor():
    return FakeExtractor({OLIVE_TEXT: Draft([line("BOX-750", 4)])})


def test_whatsapp_confirmation_on_the_same_thread(make_deps, channels):
    deps = make_deps(_extractor())
    rid = receive(deps, message(OLIVE_TEXT, sender="+972555010002"))
    actions.review_all(deps, rid)
    actions.approve(deps, rid)
    handoff.handoff(deps, rid)
    recipient, text, thread = channels["whatsapp"].sent[-1]
    assert recipient == thread == "+972555010002"
    assert "SO-5001" in text
    d = request_detail(deps, rid)
    assert d["confirmation"] == "sent"
    assert d["messages"][-1]["direction"] == "out" and d["messages"][-1]["status"] == "sent"


def test_email_confirmation_replies_on_the_thread(make_deps, channels):
    deps = make_deps(_extractor())
    rid = approved_request(deps)
    handoff.handoff(deps, rid)
    recipient, _, thread = channels["email"].sent[-1]
    assert recipient == OLIVE_EMAIL
    assert thread.startswith("<thread-")


def test_website_request_is_confirmed_by_email(make_deps, channels):
    deps = make_deps(_extractor())
    rid = receive(deps, message(OLIVE_TEXT, OLIVE_EMAIL, "web", ext="form-1"))
    actions.pick_customer(deps, rid, "olive")
    actions.review_all(deps, rid)
    actions.approve(deps, rid)
    handoff.handoff(deps, rid)
    assert channels["web"].sent == []
    assert channels["email"].sent[-1][0] == OLIVE_EMAIL


def test_failed_confirmation_keeps_the_order_and_can_be_retried(make_deps, channels, erp):
    deps = make_deps(_extractor())
    rid = approved_request(deps)
    channels["email"].fail = True
    handoff.handoff(deps, rid)
    d = request_detail(deps, rid)
    assert d["status"] == "submitted" and d["erp_order_number"] == "SO-5001"
    assert d["confirmation"] == "failed"
    assert d["messages"][-1]["status"] == "failed"
    assert "retry_confirmation" in d["actions"]

    channels["email"].fail = False
    actions.retry_confirmation(deps, rid)
    d = request_detail(deps, rid)
    assert d["confirmation"] == "sent"
    assert len(erp.created) == 1
    with pytest.raises(Blocked):
        actions.retry_confirmation(deps, rid)


def test_paused_channel_refuses_replies(make_deps):
    from order_desk.service import connections

    deps = make_deps(_extractor())
    rid = approved_request(deps, approve=False)
    connections.set_paused(deps, "email", True)
    with pytest.raises(Blocked, match="Email is paused"):
        actions.send_reply(deps, rid, "Hello")
    assert "send_reply" not in request_detail(deps, rid)["actions"]


# ---------- unknown send outcome, the WhatsApp 24-hour window, one recipient ----------


class _Unknown(ChannelError):
    delivery_unknown = True


class _LostAnswerChannel(FakeChannel):
    """Sends, then loses the provider's answer once."""

    def __init__(self, channel):
        super().__init__(channel)
        self.lose_answer = True

    def send(self, recipient, text, thread=""):
        self.sent.append((recipient, text, thread))
        if self.lose_answer:
            raise _Unknown("read timeout")
        return f"{self.channel}-out-{len(self.sent)}"


class _TemplateChannel(FakeChannel):
    confirmation_template = "order_number"

    def __init__(self, channel):
        super().__init__(channel)
        self.templates = []

    def send_order_number(self, recipient, order_number):
        self.templates.append((recipient, order_number))
        return "wamid.template"


def _events(deps, rid):
    with deps.session() as s:
        return list(s.scalars(select(EventRow.label).where(EventRow.request_id == rid)))


def test_send_with_unknown_outcome_says_it_may_have_been_delivered(make_deps, channels):
    channels["email"] = _LostAnswerChannel("email")
    deps = make_deps(_extractor())
    rid = approved_request(deps)
    handoff.handoff(deps, rid)
    d = request_detail(deps, rid)
    assert d["confirmation"] == "failed" and "retry_confirmation" in d["actions"]
    assert d["messages"][-1]["status"] == "failed"
    assert any("may already have been delivered" in e for e in _events(deps, rid))

    channels["email"].lose_answer = False
    actions.retry_confirmation(deps, rid)
    assert request_detail(deps, rid)["confirmation"] == "sent"
    assert any("earlier attempt may already have reached" in e for e in _events(deps, rid))


def test_failed_send_that_never_left_is_not_called_uncertain(make_deps, channels):
    deps = make_deps(_extractor())
    rid = approved_request(deps)
    channels["email"].fail = True
    handoff.handoff(deps, rid)
    assert not any("may already have been delivered" in e for e in _events(deps, rid))


def _old_whatsapp_order(deps):
    msg = replace(message(OLIVE_TEXT, sender="+972555010002", ext="wa-old"),
                  received_at=datetime.now(UTC) - timedelta(hours=30))  # fmt: skip
    rid = receive(deps, msg)
    actions.review_all(deps, rid)
    actions.approve(deps, rid)
    handoff.handoff(deps, rid)
    return rid


def test_confirmation_after_24_hours_without_template_fails_clearly(make_deps, channels):
    deps = make_deps(_extractor())
    rid = _old_whatsapp_order(deps)
    assert channels["whatsapp"].sent == []
    d = request_detail(deps, rid)
    assert d["status"] == "submitted" and d["confirmation"] == "failed"
    assert any("WHATSAPP_CONFIRMATION_TEMPLATE" in e for e in _events(deps, rid))


def test_confirmation_after_24_hours_uses_the_template(make_deps, channels):
    channels["whatsapp"] = _TemplateChannel("whatsapp")
    deps = make_deps(_extractor())
    rid = _old_whatsapp_order(deps)
    assert channels["whatsapp"].sent == []
    assert channels["whatsapp"].templates == [("+972555010002", "SO-5001")]
    assert request_detail(deps, rid)["confirmation"] == "sent"


def test_confirmation_inside_24_hours_is_free_text_even_with_a_template(make_deps, channels):
    channels["whatsapp"] = _TemplateChannel("whatsapp")
    deps = make_deps(_extractor())
    rid = receive(deps, message(OLIVE_TEXT, sender="+972555010002"))
    actions.review_all(deps, rid)
    actions.approve(deps, rid)
    handoff.handoff(deps, rid)
    assert channels["whatsapp"].templates == [] and len(channels["whatsapp"].sent) == 1


def test_confirmation_never_goes_to_several_addresses(make_deps, channels):
    deps = make_deps(_extractor())
    sender = f"{OLIVE_EMAIL}, attacker@example.net"
    rid = receive(deps, message(OLIVE_TEXT, sender, "email", ext="multi"))
    actions.pick_customer(deps, rid, "olive")
    actions.review_all(deps, rid)
    actions.approve(deps, rid)
    handoff.handoff(deps, rid)
    assert channels["email"].sent == []
    assert request_detail(deps, rid)["confirmation"] == "failed"
    assert any("exactly one email address" in e for e in _events(deps, rid))
