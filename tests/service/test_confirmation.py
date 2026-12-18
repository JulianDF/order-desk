"""The ERP order number goes back to the customer on the same thread."""

import pytest
from desk_helpers import OLIVE_EMAIL, OLIVE_TEXT, approved_request, message, receive

from fakes import FakeExtractor, line
from order_desk.extraction.base import Draft
from order_desk.service import actions, handoff
from order_desk.service.deps import Blocked
from order_desk.service.views import request_detail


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
