"""Handoff against what can happen meanwhile: customer messages, price and unit changes,
unanswered create calls, a failing confirmation and the claim clock."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx
import pytest
from desk_helpers import OLIVE_EMAIL, OLIVE_TEXT, approved_request, message
from sqlalchemy import select

from fakes import FakeExtractor, line
from order_desk.connectors.base import ErpRejected, ErpUnavailable
from order_desk.extraction.base import Draft
from order_desk.service import actions, drafting, erp_sync, handoff, intake
from order_desk.service.deps import Blocked, UpstreamFailed
from order_desk.service.views import request_detail
from order_desk.store.tables import RequestRow

CHANGE = "Make it 6 cartons instead, please"


def _deps(make_deps):
    return make_deps(
        FakeExtractor(
            {
                OLIVE_TEXT: Draft([line("BOX-750", 4)]),
                CHANGE: Draft([line("BOX-750", 6)]),
            }
        )
    )


def _thread_of(deps, rid) -> str:
    with deps.session() as s:
        return s.get(RequestRow, rid).thread


def _customer_writes(deps, rid, text=CHANGE, ext="late-1"):
    """The customer writes on the request's own email thread, and the worker drafts."""
    msg = message(text, OLIVE_EMAIL, "email", ext=ext)
    msg.thread = _thread_of(deps, rid)
    result = intake.ingest(deps, msg)
    drafting.draft(deps, result.request_id)
    return result.request_id


# -- A2: a message during the handoff ----------------------------------------------------


def test_message_during_handoff_then_rejection_ends_unapproved_with_new_draft(make_deps, erp):
    deps = _deps(make_deps)
    rid = approved_request(deps)
    seen = {}

    def create_order(order):
        seen["rid"] = _customer_writes(deps, rid)
        raise ErpRejected("Customer is on credit hold")

    erp.create_order = create_order
    with pytest.raises(UpstreamFailed, match="credit hold"):
        handoff.handoff(deps, rid)
    assert seen["rid"] == rid  # attached to the request being handed off
    d = request_detail(deps, rid)
    assert d["approved"] is False
    assert d["lines"][0]["qty"] == 6  # the postponed draft ran after the attempt ended
    assert d["lines"][0]["reviewed"] is False
    assert d["messages"][-1]["text"] == CHANGE
    assert any("while the ERP handoff was running" in e["label"] for e in d["events"])
    with pytest.raises(Blocked, match="Review line 1"):
        handoff.handoff(deps, rid)


def test_message_during_handoff_then_interruption_also_ends_unapproved(make_deps, erp):
    deps = _deps(make_deps)
    rid = approved_request(deps)

    def create_order(order):
        _customer_writes(deps, rid)
        raise ErpUnavailable("timeout")

    erp.create_order = create_order
    clock = Clock()
    deps.clock = clock
    with pytest.raises(UpstreamFailed):
        handoff.handoff(deps, rid)
    d = request_detail(deps, rid)
    assert d["approved"] is False and not d["lines"][0]["reviewed"]
    # The ERP may hold the order as sent, so the new draft waits until that is settled.
    assert d["lines"][0]["qty"] == 4 and d["drafting"] == "pending"
    clock.now += timedelta(seconds=121)
    with pytest.raises(Blocked):
        handoff.handoff(deps, rid)  # no order after the wait: not created, approval stays off
    d = request_detail(deps, rid)
    assert d["lines"][0]["qty"] == 6 and d["status"] == "open"


def test_message_during_successful_handoff_opens_a_follow_up_request(make_deps, erp):
    deps = _deps(make_deps)
    rid = approved_request(deps)
    real_create = erp.create_order

    def create_order(order):
        _customer_writes(deps, rid)
        return real_create(order)

    erp.create_order = create_order
    handoff.handoff(deps, rid)
    d = request_detail(deps, rid)
    assert d["status"] == "submitted" and d["erp_order_number"] == "SO-5001"
    assert [x["qty"] for x in d["lines"]] == [4]  # what was sent
    assert d["messages"][-2]["text"] == CHANGE or d["messages"][-1]["text"] == CHANGE
    note = next(e["label"] for e in d["events"] if "arrived during the handoff" in e["label"])
    follow_up = note.rsplit(" ", 1)[1]
    f = request_detail(deps, follow_up)
    assert f["status"] == "open" and f["messages"][0]["text"] == CHANGE
    assert f["customer"]["id"] == "olive"
    assert f["lines"][0]["qty"] == 6 and f["drafting"] == "drafted"
    assert any(rid in e["label"] for e in f["events"])
    assert len(erp.created) == 1


def test_message_after_submission_opens_a_new_request_linked_in_events(make_deps):
    deps = _deps(make_deps)
    rid = approved_request(deps)
    handoff.handoff(deps, rid)
    new = _customer_writes(deps, rid, ext="after-1")
    assert new != rid
    assert any(rid in e["label"] for e in request_detail(deps, new)["events"])
    assert any(new in e["label"] for e in request_detail(deps, rid)["events"])


# -- A3: approval pins what was approved -------------------------------------------------


def test_price_change_after_approval_withdraws_approval_and_sends_nothing(make_deps, erp):
    deps = _deps(make_deps)
    rid = approved_request(deps)
    erp.factors["olive"] = Decimal("1.10")  # the ERP's price for this customer went up
    with pytest.raises(Blocked, match="price of BOX-750 changed since approval"):
        handoff.handoff(deps, rid)
    assert erp.created == []
    d = request_detail(deps, rid)
    assert d["approved"] is False and not d["lines"][0]["reviewed"]
    assert any("approval withdrawn" in e["label"] for e in d["events"])
    # Once the clerk reviews and approves the new price, exactly that is sent.
    actions.review_all(deps, rid)
    actions.approve(deps, rid)
    approved_total = request_detail(deps, rid)["total"]
    handoff.handoff(deps, rid)
    assert str(erp.created[0].total) == approved_total


def test_unit_size_change_from_a_catalog_sync_withdraws_approval(make_deps, erp):
    deps = _deps(make_deps)
    rid = approved_request(deps)
    erp.products["BOX-750"].units = {**erp.products["BOX-750"].units, "carton": 600}
    erp_sync.sync_catalog(deps)
    with pytest.raises(Blocked, match="different number of pieces"):
        handoff.handoff(deps, rid)
    assert erp.created == []
    assert request_detail(deps, rid)["approved"] is False


def test_what_is_sent_equals_what_was_approved(make_deps, erp):
    deps = _deps(make_deps)
    rid = approved_request(deps)
    with deps.session() as s:
        approved = s.get(RequestRow, rid).approved_snapshot
    handoff.handoff(deps, rid)
    sent = erp.created[0]
    assert [
        (x.sku, x.qty, x.unit, x.base_qty, str(x.unit_price), str(x.amount)) for x in sent.lines
    ] == [
        (x["sku"], x["qty"], x["unit"], x["base_qty"], x["unit_price"], x["amount"])
        for x in approved["lines"]
    ]
    assert str(sent.total) == approved["total"]


# -- A4: an unanswered create waits before creating again ---------------------------------


class Clock:
    def __init__(self) -> None:
        self.now = datetime.now(UTC)

    def __call__(self) -> datetime:
        return self.now


def test_retry_after_unanswered_create_only_looks_until_the_wait_is_over(make_deps, erp):
    deps = _deps(make_deps)
    rid = approved_request(deps)
    clock = Clock()
    deps.clock = clock
    actions.refresh_stock(deps, rid)  # stock time on the test clock
    actions.review_all(deps, rid)
    actions.approve(deps, rid)
    erp.fail_before_create = 1  # unanswered: the ERP may still be creating it
    with pytest.raises(UpstreamFailed):
        handoff.handoff(deps, rid)
    clock.now += timedelta(seconds=30)
    with pytest.raises(Blocked, match="in 91 seconds"):
        handoff.handoff(deps, rid)
    assert erp.created == [] and request_detail(deps, rid)["status"] == "error"

    clock.now += timedelta(seconds=91)
    handoff.handoff(deps, rid)
    assert len(erp.created) == 1
    assert request_detail(deps, rid)["status"] == "submitted"


def test_order_that_lands_late_is_adopted_during_the_wait(make_deps, erp):
    deps = _deps(make_deps)
    rid = approved_request(deps)
    erp.fail_before_create = 1
    with pytest.raises(UpstreamFailed):
        handoff.handoff(deps, rid)
    reference = request_detail(deps, rid)["reference"]
    # The first create finishes in the ERP after the order desk gave up waiting for it.
    from order_desk.domain import ErpOrder

    erp.orders[reference] = ErpOrder(number="SO-LATE", reference=reference)
    handoff.handoff(deps, rid)
    d = request_detail(deps, rid)
    assert d["erp_order_number"] == "SO-LATE" and erp.created == []


def test_failure_before_the_create_was_sent_needs_no_wait(make_deps, erp):
    deps = _deps(make_deps)
    rid = approved_request(deps)
    real_create = erp.create_order
    calls = []

    def create_order(order):
        calls.append(order)
        if len(calls) == 1:
            try:
                raise httpx.ConnectError("connection refused")
            except httpx.ConnectError as exc:
                raise ErpUnavailable("Priority request failed: connection refused") from exc
        return real_create(order)

    erp.create_order = create_order
    with pytest.raises(UpstreamFailed):
        handoff.handoff(deps, rid)
    handoff.handoff(deps, rid)
    assert request_detail(deps, rid)["status"] == "submitted" and len(erp.created) == 1


# -- A7: an unexpected error while confirming ---------------------------------------------


def test_unexpected_send_error_is_a_failed_confirmation_that_can_be_retried(
    make_deps, erp, channels
):
    deps = _deps(make_deps)
    rid = approved_request(deps)

    def broken(recipient, text, thread=""):
        raise RuntimeError("SMTP library bug")

    real_send = channels["email"].send
    channels["email"].send = broken
    handoff.handoff(deps, rid)  # no 500: the order exists and is stored
    d = request_detail(deps, rid)
    assert d["status"] == "submitted" and d["confirmation"] == "failed"
    assert d["messages"][-1]["status"] == "failed"
    assert "SMTP library bug" in d["messages"][-1]["error"]
    channels["email"].send = real_send
    actions.retry_confirmation(deps, rid)
    assert request_detail(deps, rid)["confirmation"] == "sent"


def test_confirmation_never_sent_can_be_retried(make_deps):
    deps = _deps(make_deps)
    rid = approved_request(deps)
    handoff.handoff(deps, rid)
    with deps.session() as s:  # as if the process stopped between storing and sending
        s.get(RequestRow, rid).confirmation = ""
        s.commit()
    assert "retry_confirmation" in request_detail(deps, rid)["actions"]
    actions.retry_confirmation(deps, rid)
    assert request_detail(deps, rid)["confirmation"] == "sent"


# -- A11: the claim follows the order desk's clock ------------------------------------------


def test_running_handoff_blocks_edits_by_the_order_desk_clock(make_deps):
    deps = _deps(make_deps)
    rid = approved_request(deps, approve=False)
    past = datetime(2020, 1, 1, tzinfo=UTC)
    deps.clock = lambda: past
    with deps.session() as s:
        s.get(RequestRow, rid).handoff_claimed_at = past
        s.commit()
    with pytest.raises(Blocked, match="handoff of this request is running"):
        actions.edit_notes(deps, rid, "x")


def test_claim_is_a_compare_and_set(make_deps):
    """A claim taken by another process between the checks and the update is refused."""
    deps = _deps(make_deps)
    rid = approved_request(deps)
    with deps.session() as s:
        row = s.scalars(select(RequestRow).where(RequestRow.id == rid)).one()
        assert row.handoff_claimed_at is None
    from order_desk.service import context

    real = context.claim_held
    handoff_mod = handoff

    def stale_check(row, now):  # the check sees no claim, but the row has one
        return False

    with deps.session() as s:
        s.get(RequestRow, rid).handoff_claimed_at = deps.clock()
        s.commit()
    handoff_mod.claim_held = stale_check
    try:
        with pytest.raises(Blocked, match="already running"):
            handoff.handoff(deps, rid)
    finally:
        handoff_mod.claim_held = real
