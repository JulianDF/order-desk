"""A plain reply keeps the thread open without blocking approval; only a clarification
question waits for the customer. The clerk can record an answer given another way."""

import pytest
from desk_helpers import OLIVE_EMAIL, OLIVE_TEXT, approved_request, message, receive

from fakes import FakeExtractor, line
from order_desk.extraction.base import Draft
from order_desk.service import actions
from order_desk.service.deps import Blocked, Invalid
from order_desk.service.views import request_detail

LATER = "Also, deliver before noon please."


def _deps(make_deps):
    return make_deps(
        FakeExtractor({OLIVE_TEXT: Draft([line("BOX-750", 4)]), LATER: Draft([line("BOX-750", 4)])})
    )


def test_courtesy_reply_does_not_block_approval(make_deps):
    deps = _deps(make_deps)
    rid = approved_request(deps, approve=False)
    actions.send_reply(deps, rid, "Thanks, we are on it.")
    d = request_detail(deps, rid)
    assert d["status"] == "open" and d["awaiting_reply"] is True
    assert "Waiting for customer clarification" not in d["issues"]
    actions.approve(deps, rid)
    assert request_detail(deps, rid)["approved"] is True


def test_answer_to_a_plain_reply_still_continues_the_request(make_deps):
    deps = _deps(make_deps)
    rid = approved_request(deps, approve=False)
    actions.send_reply(deps, rid, "Thanks, anything else?")
    with deps.session() as s:
        from order_desk.store.tables import RequestRow

        thread = s.get(RequestRow, rid).thread
    answer = message(LATER, OLIVE_EMAIL, "email", ext="later-1")
    answer.thread = thread
    assert receive(deps, answer) == rid


def test_clarification_blocks_until_answered_another_way(make_deps):
    deps = _deps(make_deps)
    rid = approved_request(deps, approve=False)
    actions.send_clarification(deps, rid, "How many cartons exactly?")
    d = request_detail(deps, rid)
    assert d["status"] == "waiting" and "mark_answered" in d["actions"]
    assert "Waiting for customer clarification" in d["issues"]
    with pytest.raises(Blocked):
        actions.approve(deps, rid)

    with pytest.raises(Invalid):
        actions.mark_answered(deps, rid, "   ")
    with pytest.raises(Invalid):
        actions.mark_answered(deps, rid, "x" * 301)
    actions.mark_answered(deps, rid, "Called: 4 cartons is right")
    d = request_detail(deps, rid)
    assert d["status"] == "open" and d["awaiting_reply"] is False
    assert "mark_answered" not in d["actions"]
    assert d["events"][-1]["label"].endswith("outside the thread: Called: 4 cartons is right")
    actions.approve(deps, rid)
    with pytest.raises(Blocked, match="not waiting"):
        actions.mark_answered(deps, rid, "again")


def test_held_request_cannot_be_approved(make_deps):
    deps = _deps(make_deps)
    rid = approved_request(deps, approve=False)
    actions.hold(deps, rid)
    assert request_detail(deps, rid)["issues"][0] == "Reopen this request before approving"
    with pytest.raises(Blocked, match="Reopen"):
        actions.approve(deps, rid)
    assert "approve" not in request_detail(deps, rid)["actions"]


def test_whatsapp_reply_flow_still_attaches(make_deps):
    deps = _deps(make_deps)
    rid = receive(deps, message(OLIVE_TEXT, ext="w1"))
    actions.send_reply(deps, rid, "Noted.")
    assert receive(deps, message(LATER, ext="w2")) == rid
