"""Business-rule tests over the demo data that the rules alone can decide.

Repeated handoff, a paused or failing ERP and the stock deduction need a real handoff and are
tested at the service level (tests/service/test_demo_flows.py).
"""

from decimal import Decimal
from pathlib import Path

import pytest

from order_desk.rules import (
    APPROVE_FIRST,
    REOPEN_FIRST,
    base_units,
    handoff_block,
    invalidate,
    line_issues,
    order_issues,
    order_total,
    review_line,
)


def _issues(w, order):
    return order_issues(order, w.catalog, w.customers, w.now, prices=w.prices(order.customer_id))


def _block(w, order):
    return handoff_block(order, w.catalog, w.customers, w.now, prices=w.prices(order.customer_id))


def test_demo_data_inventory(world):
    assert len(world.catalog) == 75
    assert len(world.customers) == 10
    assert len(world.raw_requests) == 15
    for raw in world.raw_requests.values():
        for ln in raw["lines"]:
            assert ln["sku"] is None or ln["sku"] in world.catalog


def test_ambiguous_request_is_blocked(world):
    o = world.order("K-1042")
    o.approved = True
    assert _block(world, o) == "Line 1: Confirm product"


def test_flagship_unlocks_with_confirmed_updates_and_substitute(world):
    o = world.order("K-1042")
    assert _issues(world, o) == [
        "Line 1: Confirm product",
        "Review line 1",
        "Line 2: Confirm requested quantity",
        "Line 2: Short by 1,000 pieces",
        "Review line 2",
        "Line 3: Confirm selling unit",
        "Review line 3",
    ]
    for u in world.raw_requests["K-1042"]["clarification"]["updates"]:
        line = next(x for x in o.lines if x.id == u["id"])
        for k, v in u.items():
            setattr(line, k, v)
    o.lines[1].sku = "LID-95R"
    world.approve(o)
    assert _issues(world, o) == []
    prices = world.prices("carmel")
    assert [prices[s] for s in ("CUP-350", "LID-95R", "FORK-B")] == [
        Decimal("0.150"),
        Decimal("0.103"),
        Decimal("0.075"),
    ]
    assert order_total(o, world.catalog, prices) == Decimal("881.00")
    assert _block(world, o) is None


def test_routine_order_needs_review_and_separate_approval(world):
    o = world.order("K-1041")
    o.approved = True
    assert _block(world, o) == "Review line 1"
    o.approved = False
    for line in o.lines:
        assert review_line(o, line, world.catalog)
    assert _block(world, o) == APPROVE_FIRST
    o.approved = True
    assert _block(world, o) is None


def test_combined_duplicate_sku_lines_cannot_overdraw(world):
    o = world.order("K-1041")
    world.catalog["BOX-750"].stock = 2500
    first = o.lines[0]
    second = type(first)(**{**first.__dict__, "id": "extra"})
    o.lines = [first, second]
    world.approve(o)
    issues = _issues(world, o)
    assert "Line 1: Short by 1,500 pieces" in issues
    assert "Line 2: Short by 1,500 pieces" in issues
    assert _block(world, o) is not None


def test_other_cup_cannot_bypass_fit(world):
    o = world.order("K-1042")
    o.lines[0].sku = "CUP-500"
    o.lines[0].sku_confirmed = True
    assert "Does not fit the selected product" in line_issues(o, o.lines[1], world.catalog)


def test_units_and_customer_price(world):
    o = world.order("K-1030")
    fork = world.catalog["FORK-B"]
    prices = world.prices("market")
    assert base_units(fork, o.lines[0]) == 300
    assert prices["FORK-B"] == Decimal("0.078")
    assert order_total(o, world.catalog, prices) == Decimal("54.90")


def test_missing_negative_and_unknown_unit_stay_blocked(world):
    o = world.order("K-1036")
    world.approve(o)
    assert _block(world, o) is not None
    for qty in (None, -1, 0, 1.5, 1001):
        o.lines[0].qty = qty
        assert any("whole quantity" in x for x in line_issues(o, o.lines[0], world.catalog)), qty
    o.lines[0].qty = 1
    o.lines[0].unit = "pallet"
    assert any("selling unit" in x for x in line_issues(o, o.lines[0], world.catalog))


@pytest.mark.parametrize(
    ("request_id", "reason"),
    [("K-1032", "Identify the customer"), ("K-1034", "Refresh the stock snapshot")],
)
def test_unknown_customer_and_stale_stock_block(world, request_id, reason):
    o = world.order(request_id)
    world.approve(o)
    assert _block(world, o) == reason


def test_pending_reply_blocks(world):
    o = world.order("K-1041")
    o.awaiting_reply = True
    o.status = "waiting"  # a clarification question is open
    world.approve(o)
    assert _block(world, o) == "Waiting for customer clarification"


def test_plain_reply_without_a_question_does_not_block(world):
    o = world.order("K-1041")
    o.awaiting_reply = True  # the next message continues the thread, nothing is asked
    world.approve(o)
    assert _block(world, o) is None


@pytest.mark.parametrize(
    ("request_id", "reason"),
    [
        ("K-1031", "Line 1: No supported catalog match"),
        ("K-1039", "Resolve the possible duplicate"),
    ],
)
def test_unsupported_item_and_unresolved_duplicate_block(world, request_id, reason):
    o = world.order(request_id)
    world.approve(o)
    assert _block(world, o) == reason
    assert reason in _issues(world, o)


def test_erp_state_is_not_a_rule(world):
    # A paused ERP or a failed first attempt is not decided by the rules: an approved,
    # clean K-1029 is cleared for handoff and a retry gets the same answer.
    o = world.order("K-1029")
    world.approve(o)
    assert _block(world, o) is None
    o.status = "error"
    assert _block(world, o) is None


@pytest.mark.parametrize("status", ["held", "linked"])
def test_held_and_linked_cannot_hand_off(world, status):
    o = world.order("K-1041")
    world.approve(o)
    o.status = status
    assert _block(world, o) == REOPEN_FIRST


def test_change_invalidates_review_and_approval(world):
    o = world.order("K-1041")
    world.approve(o)
    o.lines[0].qty = 3
    invalidate(o, o.lines[0])
    assert o.approved is False
    assert o.lines[0].reviewed is False
    assert _block(world, o) == "Review line 1"


def test_sample_messages_inherit_request_time(world):
    for raw in world.raw_requests.values():
        assert raw["messages"][0]["time"] == raw["time"]
    assert world.raw_requests["K-1039"]["messages"][0]["time"] == "09:02"
    assert world.raw_requests["K-1031"]["messages"][0]["time"] == "08:14"


def test_demo_content_is_english(world):
    demo = Path(__file__).resolve().parents[2] / "demo"
    for name in ("catalog.json", "customers.json", "requests.json"):
        text = (demo / name).read_text(encoding="utf-8")
        assert not any("\u0590" <= ch <= "\u05ff" for ch in text)
    assert "five packs of white forks" in world.raw_requests["K-1042"]["messages"][0]["text"]
    assert "500 ml glass jars" in world.raw_requests["K-1031"]["lines"][0]["source"]
