"""What the request detail offers while the ERP may hold the order, and drafts that are no
longer needed."""

import pytest
from desk_helpers import OLIVE_EMAIL, OLIVE_TEXT, approved_request, message, receive

from fakes import FakeExtractor, line
from order_desk.extraction.base import Draft
from order_desk.service import actions, drafting, handoff, intake
from order_desk.service.deps import Blocked, UpstreamFailed
from order_desk.service.views import queue, request_detail
from order_desk.store.tables import RequestRow

CHANGE = "Make it 6 cartons instead, please"


def _deps(make_deps):
    return make_deps(
        FakeExtractor(
            {OLIVE_TEXT: Draft([line("BOX-750", 4)]), CHANGE: Draft([line("BOX-750", 6)])}
        )
    )


def _lost_answer(deps, erp) -> str:
    rid = approved_request(deps)
    erp.raise_after_create = 1
    with pytest.raises(UpstreamFailed):
        handoff.handoff(deps, rid)
    return rid


def test_unresolved_create_offers_only_the_retry(make_deps, erp):
    deps = _deps(make_deps)
    rid = _lost_answer(deps, erp)
    d = request_detail(deps, rid)
    assert d["create_unresolved"] is True and d["reconcile"] is None
    assert d["actions"] == ["handoff"] and d["handoff_label"] == "Retry handoff"


def test_retry_is_offered_even_after_a_customer_message_withdrew_the_approval(make_deps, erp):
    deps = _deps(make_deps)
    rid = _lost_answer(deps, erp)
    with deps.session() as s:
        thread = s.get(RequestRow, rid).thread
    msg = message(CHANGE, OLIVE_EMAIL, "email", ext="late-1")
    msg.thread = thread
    intake.ingest(deps, msg)
    d = request_detail(deps, rid)
    assert d["actions"] == ["handoff"]
    handoff.handoff(deps, rid)  # looks the order up and adopts it
    assert request_detail(deps, rid)["status"] == "submitted"


def test_reconcile_offers_only_its_resolution_and_shows_in_the_queue(make_deps, erp):
    deps = _deps(make_deps)
    rid = _lost_answer(deps, erp)
    with deps.session() as s:
        erp.orders[s.get(RequestRow, rid).reference].lines = []
    with pytest.raises(Blocked):
        handoff.handoff(deps, rid)
    d = request_detail(deps, rid)
    assert d["actions"] == ["resolve_reconciliation"]
    assert d["badge"] == {"text": "Check ERP order", "tone": "red"} and d["reconcile"]
    row = next(x for x in queue(deps)["items"] if x["id"] == rid)
    assert row["badge"]["tone"] == "red"


def test_mark_answered_needs_a_waiting_request(make_deps):
    deps = _deps(make_deps)
    rid = approved_request(deps)
    with pytest.raises(Blocked, match="not waiting"):
        actions.mark_answered(deps, rid, "called")


def test_draft_of_a_request_handed_off_meanwhile_ends_as_skipped(make_deps):
    deps = _deps(make_deps)
    rid = receive(deps, message(OLIVE_TEXT, OLIVE_EMAIL, "email"))
    with deps.session() as s:
        row = s.get(RequestRow, rid)
        row.status = "linked"
        row.drafting = "pending"
        s.commit()
    drafting.draft(deps, rid)
    assert request_detail(deps, rid)["drafting"] == "skipped"
