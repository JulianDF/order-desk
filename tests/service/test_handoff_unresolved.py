"""Handoff when the ERP may already hold the order: an unanswered create, an order found by
reference that is not what was sent, several orders with one reference, a handoff that
outlives its claim, and failures the handoff did not expect."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from desk_helpers import OLIVE_EMAIL, OLIVE_TEXT, approved_request, message, receive
from sqlalchemy import select

from fakes import FakeExtractor, line
from order_desk.connectors.base import ErpAmbiguous, ErpRejected, FoundLine, FoundOrder
from order_desk.domain import ErpOrder
from order_desk.extraction.base import Draft
from order_desk.service import actions, drafting, handoff, intake
from order_desk.service.context import HANDOFF_CLAIM_TIMEOUT, HANDOFF_DEADLINE
from order_desk.service.deps import Blocked, UpstreamFailed
from order_desk.service.views import request_detail
from order_desk.store.tables import EventRow, LineRow, RequestRow

CHANGE = "Make it 6 cartons instead, please"


class Clock:
    def __init__(self) -> None:
        self.now = datetime.now(UTC)

    def __call__(self) -> datetime:
        return self.now


def _deps(make_deps):
    return make_deps(
        FakeExtractor(
            {OLIVE_TEXT: Draft([line("BOX-750", 4)]), CHANGE: Draft([line("BOX-750", 6)])}
        )
    )


def _row(deps, rid) -> RequestRow:
    with deps.session() as s:
        return s.get(RequestRow, rid)


def _events(deps, rid) -> list[str]:
    with deps.session() as s:
        return list(
            s.scalars(
                select(EventRow.label).where(EventRow.request_id == rid).order_by(EventRow.pk)
            )
        )


def _lost_answer(deps, erp) -> str:
    """An approved request whose create call reached the ERP but whose answer was lost."""
    rid = approved_request(deps)
    erp.raise_after_create = 1
    with pytest.raises(UpstreamFailed):
        handoff.handoff(deps, rid)
    return rid


# -- 1: read-only until the create is resolved, and adoption records what was sent ------------


def test_request_is_read_only_while_the_create_is_unresolved(make_deps, erp):
    deps = _deps(make_deps)
    rid = _lost_answer(deps, erp)
    line_id = request_detail(deps, rid)["lines"][0]["id"]
    for attempt in (
        lambda: actions.set_quantity(deps, rid, line_id, 6),
        lambda: actions.redraft(deps, rid),
        lambda: actions.hold(deps, rid),
        lambda: actions.unapprove(deps, rid),
        lambda: actions.refresh_stock(deps, rid),
        lambda: actions.edit_notes(deps, rid, "x"),
    ):
        with pytest.raises(Blocked, match="may already hold this order"):
            attempt()
    assert request_detail(deps, rid)["lines"][0]["qty"] == 4


def test_retry_adopts_the_order_with_what_was_sent(make_deps, erp, channels):
    deps = _deps(make_deps)
    rid = _lost_answer(deps, erp)
    handoff.handoff(deps, rid)
    d = request_detail(deps, rid)
    assert len(erp.created) == 1 and d["erp_order_number"] == "SO-5001"
    assert d["status"] == "submitted" and d["submitted_total"] == "780.00"
    assert [x["qty"] for x in _row(deps, rid).snapshot] == [4]
    assert d["confirmation"] == "sent" and "SO-5001" in channels["email"].sent[-1][1]
    assert _row(deps, rid).create_unanswered_at is None


def test_adoption_compares_with_what_was_sent_not_the_current_lines(make_deps, erp, channels):
    """Even if the lines change behind the order desk's back (or the request predates the
    record of what was sent), the order is recorded as approved and sent."""
    deps = _deps(make_deps)
    rid = _lost_answer(deps, erp)
    with deps.session() as s:
        s.scalars(select(LineRow).where(LineRow.request_id == rid)).one().qty = 6
        s.get(RequestRow, rid).sent_order = None  # fall back to the approval record
        s.commit()
    handoff.handoff(deps, rid)
    row = _row(deps, rid)
    assert row.status == "submitted" and row.submitted_total == Decimal("780.00")
    assert [x["qty"] for x in row.snapshot] == [4]


def test_customer_message_while_unresolved_waits_and_gets_a_follow_up(make_deps, erp):
    deps = _deps(make_deps)
    rid = _lost_answer(deps, erp)
    msg = message(CHANGE, OLIVE_EMAIL, "email", ext="late-1")
    msg.thread = _row(deps, rid).thread
    result = intake.ingest(deps, msg)
    assert result.request_id == rid
    drafting.draft(deps, rid)
    assert request_detail(deps, rid)["lines"][0]["qty"] == 4  # the draft waits
    handoff.handoff(deps, rid)  # the order exists: adopted, the message gets its own request
    row = _row(deps, rid)
    assert row.status == "submitted" and [x["qty"] for x in row.snapshot] == [4]
    with deps.session() as s:
        follow_up = s.scalars(select(RequestRow).where(RequestRow.id != rid)).one()
        assert follow_up.status not in ("submitted", "linked")


def test_found_order_with_other_lines_is_not_adopted(make_deps, erp, channels):
    deps = _deps(make_deps)
    rid = _lost_answer(deps, erp)
    reference = _row(deps, rid).reference
    erp.orders[reference].lines = [FoundLine("BOX-750", Decimal(1000))]  # a partial order
    with pytest.raises(Blocked, match="reconciliation"):
        handoff.handoff(deps, rid)
    d = request_detail(deps, rid)
    assert d["status"] == "reconcile" and d["erp_order_number"] is None
    assert channels["email"].sent == [] and d["confirmation"] == ""
    assert any("holds 1000 x BOX-750, but 2000 x BOX-750 was sent" in e for e in _events(deps, rid))
    with pytest.raises(Blocked, match="reconciliation"):
        handoff.handoff(deps, rid)
    with pytest.raises(Blocked, match="reconciliation"):
        actions.hold(deps, rid)


def test_found_order_without_lines_needs_the_total_to_match(make_deps, erp):
    deps = _deps(make_deps)
    rid = _lost_answer(deps, erp)
    reference = _row(deps, rid).reference
    erp.orders[reference] = ErpOrder("SO-5001", reference, total=Decimal("520.00"))
    with pytest.raises(Blocked, match="total of 520.00, but 780.00 was sent"):
        handoff.handoff(deps, rid)
    assert _row(deps, rid).erp_order_number is None


def test_reconciliation_with_the_order_kept_in_the_erp(make_deps, erp, channels):
    deps = _deps(make_deps)
    rid = _lost_answer(deps, erp)
    erp.orders[_row(deps, rid).reference].lines = []
    with pytest.raises(Blocked):
        handoff.handoff(deps, rid)
    handoff.resolve_reconciliation(deps, rid, "SO-5001")
    row = _row(deps, rid)
    assert row.status == "submitted" and row.erp_order_number == "SO-5001" and not row.reconcile
    assert [x["qty"] for x in row.snapshot] == [4] and channels["email"].sent == []
    assert "retry_confirmation" in request_detail(deps, rid)["actions"]


def test_reconciliation_with_no_order_left_starts_again_under_a_new_reference(make_deps, erp):
    deps = _deps(make_deps)
    rid = _lost_answer(deps, erp)
    old = _row(deps, rid).reference
    erp.orders[old].lines = []
    with pytest.raises(Blocked):
        handoff.handoff(deps, rid)
    handoff.resolve_reconciliation(deps, rid, None)
    row = _row(deps, rid)
    assert row.status == "open" and not row.approved and row.reference != old
    actions.review_all(deps, rid)
    actions.approve(deps, rid)
    handoff.handoff(deps, rid)
    assert _row(deps, rid).erp_order_number == "SO-5002"


def test_resolving_needs_a_request_waiting_for_it(make_deps):
    deps = _deps(make_deps)
    rid = approved_request(deps)
    with pytest.raises(Blocked, match="not waiting"):
        handoff.resolve_reconciliation(deps, rid, "SO-1")


# -- 4: several orders with one reference ------------------------------------------------------


def test_several_orders_with_the_reference_block_for_a_person(make_deps, erp):
    deps = _deps(make_deps)
    rid = approved_request(deps)

    def ambiguous(reference):
        raise ErpAmbiguous(reference, ["SO-1", "SO-2"])

    erp.find_order = ambiguous
    with pytest.raises(Blocked, match="SO-1, SO-2"):
        handoff.handoff(deps, rid)
    row = _row(deps, rid)
    assert row.status == "reconcile" and row.handoff_claimed_at is None and erp.created == []


def test_create_after_an_unanswered_one_looks_again_for_a_late_order(make_deps, erp):
    deps = _deps(make_deps)
    rid = approved_request(deps)
    clock = Clock()
    deps.clock = clock
    actions.refresh_stock(deps, rid)
    actions.review_all(deps, rid)
    actions.approve(deps, rid)
    erp.fail_before_create = 1  # unanswered
    with pytest.raises(UpstreamFailed):
        handoff.handoff(deps, rid)
    clock.now += timedelta(seconds=121)
    answers = iter([None, FoundOrder("SO-LATE", "x", lines=[FoundLine("BOX-750", Decimal(2000))])])
    erp.find_order = lambda reference: next(answers)
    with pytest.raises(Blocked, match="SO-LATE .* as well as SO-5001"):
        handoff.handoff(deps, rid)
    row = _row(deps, rid)
    assert row.status == "reconcile" and row.erp_order_number is None


# -- 2: the claim is a lease with a token ------------------------------------------------------


def test_handoff_that_outlives_its_claim_does_not_overwrite_the_one_that_took_over(
    make_deps, erp, channels
):
    deps = _deps(make_deps)
    rid = approved_request(deps)
    clock = Clock()
    deps.clock = clock
    actions.refresh_stock(deps, rid)
    actions.review_all(deps, rid)
    actions.approve(deps, rid)
    real = erp.create_order
    calls = []

    def stalled_create(order):
        calls.append(order)
        if len(calls) == 1:
            # The first worker stalls longer than its claim; a retry takes over and finishes.
            clock.now += HANDOFF_CLAIM_TIMEOUT + timedelta(minutes=1)
            handoff.handoff(deps, rid)
        return real(order)

    erp.create_order = stalled_create
    handoff.handoff(deps, rid)
    row = _row(deps, rid)
    # The ERP holds two orders (the stalled create went through after all); the order desk
    # keeps the first one recorded and flags the second for a person.
    assert [o.number for o in erp.orders.values()] == ["SO-5002"] and len(erp.created) == 2
    assert row.erp_order_number == "SO-5001"
    assert "SO-5002" in row.reconcile and "SO-5001" in row.reconcile
    assert len(channels["email"].sent) == 1  # only the first worker confirmed


def test_handoff_stops_before_creating_when_reading_took_too_long(make_deps, erp):
    deps = _deps(make_deps)
    rid = approved_request(deps)
    clock = Clock()
    deps.clock = clock
    actions.refresh_stock(deps, rid)
    actions.review_all(deps, rid)
    actions.approve(deps, rid)
    real = erp.get_prices

    def slow_prices(customer_id, skus):
        clock.now += HANDOFF_DEADLINE
        return real(customer_id, skus)

    erp.get_prices = slow_prices
    with pytest.raises(UpstreamFailed, match="took too long"):
        handoff.handoff(deps, rid)
    row = _row(deps, rid)
    assert erp.created == [] and row.handoff_claimed_at is None and row.approved
    assert row.create_unanswered_at is None


def test_handoff_that_lost_its_claim_before_creating_sends_nothing(make_deps, erp):
    deps = _deps(make_deps)
    rid = approved_request(deps)
    real = erp.get_prices

    def stolen(customer_id, skus):
        with deps.session() as s:
            s.get(RequestRow, rid).handoff_claim_token = "someone-else"
            s.commit()
        return real(customer_id, skus)

    erp.get_prices = stolen
    with pytest.raises(Blocked, match="already running"):
        handoff.handoff(deps, rid)
    assert erp.created == [] and _row(deps, rid).create_unanswered_at is None
    assert any("another handoff took this request over" in e for e in _events(deps, rid))


# -- 5: the order desk's own orders and stock on hand ------------------------------------------


def test_own_recent_orders_count_against_stock_on_hand(make_deps, erp):
    erp.stock_drops_on_create = False  # the stock figure is on hand; orders do not lower it
    erp.order_stock_lag = timedelta(days=1)
    erp.products["BOX-750"].stock = 3000  # six cartons
    deps = _deps(make_deps)
    first = receive(deps, message(OLIVE_TEXT, OLIVE_EMAIL, "email", ext="a"))
    second = receive(deps, message(OLIVE_TEXT, OLIVE_EMAIL, "email", ext="b"))
    for rid in (first, second):
        actions.review_all(deps, rid)
        actions.approve(deps, rid)
    handoff.handoff(deps, first)
    with pytest.raises(Blocked, match="Short by 1,000 pieces"):
        handoff.handoff(deps, second)  # 3000 on hand less the 2000 just ordered
    assert len(erp.created) == 1


def test_without_a_stock_lag_nothing_is_subtracted(make_deps, erp):
    erp.stock_drops_on_create = False
    erp.products["BOX-750"].stock = 3000
    deps = _deps(make_deps)
    first = receive(deps, message(OLIVE_TEXT, OLIVE_EMAIL, "email", ext="a"))
    second = receive(deps, message(OLIVE_TEXT, OLIVE_EMAIL, "email", ext="b"))
    for rid in (first, second):
        actions.review_all(deps, rid)
        actions.approve(deps, rid)
        handoff.handoff(deps, rid)
    assert len(erp.created) == 2


# -- 8: failures the handoff did not expect, and truthful labels -------------------------------


def test_unexpected_error_releases_the_claim_and_is_recorded(make_deps, erp):
    deps = _deps(make_deps)
    rid = approved_request(deps)

    def broken(customer_id, skus):
        raise RuntimeError("driver bug")

    erp.get_prices = broken
    with pytest.raises(RuntimeError):
        handoff.handoff(deps, rid)
    row = _row(deps, rid)
    assert row.handoff_claimed_at is None and row.status == "error"
    assert row.create_unanswered_at is None
    assert any("unexpected error: RuntimeError: driver bug" in e for e in _events(deps, rid))


def test_unexpected_error_during_the_create_leaves_it_unresolved(make_deps, erp):
    deps = _deps(make_deps)
    rid = approved_request(deps)

    def broken(order):
        raise RuntimeError("connector bug")

    erp.create_order = broken
    with pytest.raises(RuntimeError):
        handoff.handoff(deps, rid)
    row = _row(deps, rid)
    assert row.handoff_claimed_at is None and row.create_unanswered_at is not None
    with pytest.raises(Blocked, match="may already hold this order"):
        actions.edit_notes(deps, rid, "x")


def test_a_refusal_before_the_create_is_not_called_a_rejected_order(make_deps, erp):
    deps = _deps(make_deps)
    rid = approved_request(deps)

    def refuse(customer_id, skus):
        raise ErpRejected("Priority has no customer olive")

    erp.get_prices = refuse
    with pytest.raises(UpstreamFailed, match="before the order was sent"):
        handoff.handoff(deps, rid)
    events = _events(deps, rid)
    assert not any("rejected the order" in e for e in events)
    assert any("refused a request made before the order was sent" in e for e in events)
