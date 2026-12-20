"""Handoff "created once", approval gates and invalidation, against a fake ERP."""

from datetime import timedelta

import pytest
from desk_helpers import OLIVE_TEXT, approved_request

from fakes import FakeExtractor, line
from order_desk.extraction.base import Draft
from order_desk.service import actions, handoff
from order_desk.service.deps import Blocked, UpstreamFailed
from order_desk.service.handoff import REFERENCE_MAX_LENGTH
from order_desk.service.views import request_detail


def test_order_created_then_timeout_is_found_on_retry_not_created_twice(make_deps, erp):
    deps = make_deps(FakeExtractor({OLIVE_TEXT: Draft([line("BOX-750", 4)])}))
    rid = approved_request(deps)
    erp.raise_after_create = 1
    with pytest.raises(UpstreamFailed):
        handoff.handoff(deps, rid)
    d = request_detail(deps, rid)
    assert d["status"] == "error"
    assert len(erp.created) == 1

    handoff.handoff(deps, rid)
    d = request_detail(deps, rid)
    assert d["status"] == "submitted"
    assert d["erp_order_number"] == "SO-5001"
    assert len(erp.created) == 1
    assert erp.products["BOX-750"].stock == 13000


def test_reference_is_fixed_short_and_kept_across_attempts(make_deps, erp):
    deps = make_deps(FakeExtractor({OLIVE_TEXT: Draft([line("BOX-750", 4)])}))
    rid = approved_request(deps)
    erp.fail_before_create = 1
    with pytest.raises(UpstreamFailed):
        handoff.handoff(deps, rid)
    first = request_detail(deps, rid)["reference"]
    assert first.startswith(rid) and len(first) <= REFERENCE_MAX_LENGTH
    deps.handoff_retry_wait = timedelta(0)  # the unanswered create waits; see test below
    handoff.handoff(deps, rid)
    assert request_detail(deps, rid)["reference"] == first
    assert erp.created[0].reference == first


def test_stock_gone_short_after_approval_blocks_the_handoff(make_deps, erp):
    deps = make_deps(FakeExtractor({OLIVE_TEXT: Draft([line("BOX-750", 4)])}))
    rid = approved_request(deps)
    erp.products["BOX-750"].stock = 1500  # someone else's order took it
    with pytest.raises(Blocked, match="Line 1: Short by 500 pieces"):
        handoff.handoff(deps, rid)
    d = request_detail(deps, rid)
    assert erp.created == []
    assert d["approved"] is False
    assert d["lines"][0]["reviewed"] is False
    assert d["lines"][0]["stock"] == 1500


def test_erp_rejection_surfaces_its_message_and_creates_nothing(make_deps, erp):
    deps = make_deps(FakeExtractor({OLIVE_TEXT: Draft([line("BOX-750", 4)])}))
    rid = approved_request(deps)
    erp.reject_with = "Customer is on credit hold"
    with pytest.raises(UpstreamFailed, match="Customer is on credit hold"):
        handoff.handoff(deps, rid)
    d = request_detail(deps, rid)
    assert d["status"] == "open"
    assert d["erp_order_number"] is None
    assert erp.orders == {}


def test_approval_is_refused_while_issues_exist(make_deps):
    deps = make_deps(FakeExtractor({OLIVE_TEXT: Draft([line("BOX-750", 4)])}))
    rid = approved_request(deps, approve=False, review=False)
    with pytest.raises(Blocked, match="Review line 1"):
        actions.approve(deps, rid)
    actions.set_quantity(deps, rid, "a", 1001)
    with pytest.raises(Blocked, match="Line 1: Enter a whole quantity from 1 to 1,000"):
        actions.approve(deps, rid)
    with pytest.raises(Blocked, match="Line 1: Enter a whole quantity"):
        handoff.handoff(deps, rid)


def test_any_edit_after_approval_clears_review_and_approval(make_deps):
    deps = make_deps(FakeExtractor({OLIVE_TEXT: Draft([line("BOX-750", 4), line("NAP-W", 2)])}))
    rid = approved_request(deps)
    actions.set_quantity(deps, rid, "a", 3)
    d = request_detail(deps, rid)
    assert d["approved"] is False
    assert [x["reviewed"] for x in d["lines"]] == [False, True]
    with pytest.raises(Blocked, match="Review line 1"):
        handoff.handoff(deps, rid)


def test_line_without_customer_price_blocks_approval_and_is_not_priced_at_zero(make_deps, erp):
    erp.no_price_for = {"NAP-W"}
    deps = make_deps(FakeExtractor({OLIVE_TEXT: Draft([line("BOX-750", 4), line("NAP-W", 2)])}))
    rid = approved_request(deps, approve=False)
    d = request_detail(deps, rid)
    assert "Line 2: No price for this customer" in d["checks"]
    assert d["lines"][1]["unit_price"] is None and d["lines"][1]["amount"] is None
    with pytest.raises(Blocked, match="Line 2: No price for this customer"):
        actions.approve(deps, rid)


def test_held_request_cannot_be_handed_off_and_reopens_to_waiting(make_deps):
    deps = make_deps(FakeExtractor({OLIVE_TEXT: Draft([line("BOX-750", 4)])}))
    rid = approved_request(deps)
    actions.hold(deps, rid)
    with pytest.raises(Blocked, match="Reopen this request before submitting."):
        handoff.handoff(deps, rid)
    actions.reopen(deps, rid)
    assert request_detail(deps, rid)["status"] == "open"
    actions.send_reply(deps, rid, "Anything else?")  # a plain reply does not block
    actions.hold(deps, rid)
    actions.reopen(deps, rid)
    assert request_detail(deps, rid)["status"] == "open"
    actions.send_clarification(deps, rid, "Which colour?")  # a question does
    actions.hold(deps, rid)
    actions.reopen(deps, rid)
    assert request_detail(deps, rid)["status"] == "waiting"
