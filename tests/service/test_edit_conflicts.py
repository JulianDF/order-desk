"""Edit-conflict detection: a save made from an outdated view is refused and changes nothing."""

import threading

import pytest
from desk_helpers import message
from sqlalchemy import func, select

from fakes import FakeExtractor, line
from order_desk.actor import acting_as
from order_desk.extraction.base import Draft
from order_desk.service import actions, drafting, handoff, intake
from order_desk.service.deps import StaleRequest
from order_desk.service.views import request_detail
from order_desk.store.tables import EventRow, RequestRow

REQUEST = "K-1042"  # three lines: a, b, c
APPROVABLE = "K-1041"


def version(deps, rid: str) -> int:
    return request_detail(deps, rid)["version"]


def events(deps, rid: str) -> int:
    with deps.session() as s:
        return s.scalar(
            select(func.count()).select_from(EventRow).where(EventRow.request_id == rid)
        )


def qtys(deps, rid: str) -> list:
    return [x["qty"] for x in request_detail(deps, rid)["lines"]]


def test_a_fresh_edit_is_accepted_and_raises_the_version(demo_env):
    deps = demo_env.deps
    v = version(deps, REQUEST)
    actions.set_quantity(deps, REQUEST, "a", 7, expected_version=v)
    assert version(deps, REQUEST) > v
    assert qtys(deps, REQUEST)[0] == 7


def test_a_stale_edit_is_refused_and_changes_nothing(demo_env):
    deps = demo_env.deps
    seen = version(deps, REQUEST)
    with acting_as("dana"):
        actions.set_quantity(deps, REQUEST, "a", 7)  # a colleague, after the view was loaded
    now, before, count = version(deps, REQUEST), qtys(deps, REQUEST), events(deps, REQUEST)

    with pytest.raises(StaleRequest, match="changed by dana a moment ago"):
        actions.set_quantity(deps, REQUEST, "a", 99, expected_version=seen)

    assert qtys(deps, REQUEST) == before
    assert version(deps, REQUEST) == now
    assert events(deps, REQUEST) == count


def test_the_message_does_not_name_the_system(demo_env):
    deps = demo_env.deps
    seen = version(deps, REQUEST)
    actions.set_quantity(deps, REQUEST, "a", 7)  # no clerk behind it: recorded as "system"
    with pytest.raises(StaleRequest, match="updated automatically") as caught:
        actions.set_quantity(deps, REQUEST, "a", 8, expected_version=seen)
    assert "system" not in str(caught.value)


def test_different_customers_picked_at_once_do_not_overwrite_each_other(demo_env):
    deps = demo_env.deps
    seen = version(deps, REQUEST)
    actions.pick_customer(deps, REQUEST, "carmel")
    with pytest.raises(StaleRequest):
        actions.pick_customer(deps, REQUEST, "olive", expected_version=seen)
    assert request_detail(deps, REQUEST)["customer"]["id"] == "carmel"


def test_calls_without_expected_version_behave_as_before(demo_env):
    deps = demo_env.deps
    actions.set_quantity(deps, REQUEST, "a", 5)
    actions.set_quantity(deps, REQUEST, "a", 6)
    assert qtys(deps, REQUEST)[0] == 6


def test_one_clerk_editing_in_sequence_never_conflicts_with_themselves(demo_env):
    deps = demo_env.deps
    v = version(deps, REQUEST)
    for n in (3, 4, 5, 6):
        actions.set_quantity(deps, REQUEST, "a", n, expected_version=v)
        v = version(deps, REQUEST)
    actions.edit_notes(deps, REQUEST, "checked", expected_version=v)
    assert qtys(deps, REQUEST)[0] == 6


def test_approving_from_an_outdated_view_is_refused(demo_env):
    deps = demo_env.deps
    actions.review_all(deps, APPROVABLE)
    seen = version(deps, APPROVABLE)
    with acting_as("dana"):
        actions.set_quantity(
            deps, APPROVABLE, request_detail(deps, APPROVABLE)["lines"][0]["id"], 3
        )
    with pytest.raises(StaleRequest):
        actions.approve(deps, APPROVABLE, expected_version=seen)
    assert request_detail(deps, APPROVABLE)["approved"] is False


def test_a_stale_edit_does_not_withdraw_a_colleagues_approval(demo_env):
    deps = demo_env.deps
    actions.review_all(deps, APPROVABLE)
    seen = version(deps, APPROVABLE)
    with acting_as("dana"):
        actions.approve(deps, APPROVABLE, expected_version=seen)
    first = request_detail(deps, APPROVABLE)["lines"][0]["id"]

    with pytest.raises(StaleRequest):
        actions.set_quantity(deps, APPROVABLE, first, 9, expected_version=seen)

    assert request_detail(deps, APPROVABLE)["approved"] is True
    # Without the check the same edit still withdraws the approval, as before.
    actions.set_quantity(deps, APPROVABLE, first, 9)
    assert request_detail(deps, APPROVABLE)["approved"] is False


def test_unapprove_and_hold_check_the_version(demo_env):
    deps = demo_env.deps
    actions.review_all(deps, APPROVABLE)
    actions.approve(deps, APPROVABLE)
    seen = version(deps, APPROVABLE)
    with acting_as("dana"):
        actions.edit_notes(deps, APPROVABLE, "x")
    for stale in (actions.unapprove, actions.hold):
        with pytest.raises(StaleRequest):
            stale(deps, APPROVABLE, expected_version=seen)
    assert request_detail(deps, APPROVABLE)["approved"] is True


def test_handoff_from_an_outdated_view_is_refused(demo_env):
    deps = demo_env.deps
    actions.review_all(deps, APPROVABLE)
    actions.approve(deps, APPROVABLE)
    seen = version(deps, APPROVABLE)
    with acting_as("dana"):
        actions.edit_notes(deps, APPROVABLE, "ring the customer first")

    with pytest.raises(StaleRequest, match="dana"):
        handoff.handoff(deps, APPROVABLE, expected_version=seen)

    d = request_detail(deps, APPROVABLE)
    assert d["status"] != "submitted" and d["erp_order_number"] is None
    handoff.handoff(deps, APPROVABLE, expected_version=d["version"])
    assert request_detail(deps, APPROVABLE)["status"] == "submitted"


def test_handoff_steps_raise_the_version(demo_env):
    deps = demo_env.deps
    actions.review_all(deps, APPROVABLE)
    actions.approve(deps, APPROVABLE)
    before = version(deps, APPROVABLE)
    handoff.handoff(deps, APPROVABLE)
    assert version(deps, APPROVABLE) > before


def test_background_drafting_and_an_inbound_message_raise_the_version(make_deps):
    text = "Two cartons of the 350 ml cups"
    more = "And three of the forks"
    deps = make_deps(
        FakeExtractor(
            {
                text: Draft([line("CUP-350", 2)], clarification="How many cartons?"),
                more: Draft([line("CUP-350", 2), line("FORK-B", 3)]),
            }
        )
    )
    first = message(text, ext="w1")
    rid = intake.ingest(deps, first).request_id
    with deps.session() as s:
        assert s.get(RequestRow, rid).version == 1  # created in one transaction

    drafting.draft(deps, rid)
    drafted = version(deps, rid)
    assert drafted > 1

    # The customer answers a question on the same thread: the answer joins this request.
    actions.send_clarification(deps, rid)
    asked = version(deps, rid)
    assert asked > drafted
    assert intake.ingest(deps, message(more, ext="w2")).request_id == rid
    assert version(deps, rid) > asked


def _two_clerks(deps, seen: int) -> list:
    barrier = threading.Barrier(2)
    outcome: list = [None, None]

    def clerk(i: int) -> None:
        barrier.wait()
        try:
            with acting_as(f"clerk{i}"):
                actions.set_quantity(deps, REQUEST, "a", 10 + i, expected_version=seen)
        except StaleRequest as exc:
            outcome[i] = exc

    threads = [threading.Thread(target=clerk, args=(i,)) for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    return outcome


def test_two_clerks_with_the_same_view_get_exactly_one_edit(demo_env):
    deps = demo_env.deps
    for round_ in range(10):
        outcome = _two_clerks(deps, version(deps, REQUEST))
        assert len([o for o in outcome if o is not None]) == 1, round_
        assert qtys(deps, REQUEST)[0] in (10, 11)
