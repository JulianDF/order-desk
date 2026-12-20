"""Focused edge cases for the rules engine."""

from datetime import timedelta
from decimal import Decimal

import pytest

from order_desk.domain import Line, Order, Product
from order_desk.rules import base_units as units_of
from order_desk.rules import (
    can_approve,
    checks,
    handoff_block,
    invalidate,
    is_stock_stale,
    line_amount,
    line_issues,
    offered_substitutes,
    order_issues,
    price_with_factor,
    review_line,
)

NOW_CATALOG = {
    "A": Product("A", "A", units={"box": 12, "piece": 1}, stock=100, fits=("B",)),
    "B": Product("B", "B", units={"piece": 1}, stock=100),
}


def test_price_factor_rounds_half_up_to_three_decimals():
    assert price_with_factor(Decimal("0.08"), Decimal("0.97")) == Decimal("0.078")
    assert price_with_factor(Decimal("0.16"), Decimal("0.94")) == Decimal("0.150")
    assert price_with_factor(Decimal("0.25"), Decimal("0.5")) == Decimal("0.125")
    assert price_with_factor(Decimal("0.0025"), Decimal("1")) == Decimal("0.003")
    assert price_with_factor(Decimal("0.0025"), Decimal("0.5")) == Decimal("0.001")
    assert price_with_factor(Decimal("0.10"), None) == Decimal("0.100")
    for bad in ("0", "-1", "NaN", "Infinity"):
        with pytest.raises(ValueError):
            price_with_factor(Decimal("0.10"), Decimal(bad))


def test_line_amount_rounds_half_up_to_two_decimals():
    p = Product("A", "A", units={"piece": 1})
    line = Line(id="1", sku="A", qty=5, unit="piece")
    assert line_amount(p, line, {"A": Decimal("0.105")}) == Decimal("0.53")
    assert line_amount(p, line, {}) == Decimal("0.00")
    assert line_amount(None, line, {"A": Decimal("1")}) == Decimal("0.00")


def test_unknown_unit_and_missing_quantity():
    p = NOW_CATALOG["A"]
    assert units_of(p, Line(id="1", sku="A", qty=2, unit="box")) == 24
    assert units_of(p, Line(id="1", sku="A", qty=2, unit="pallet")) == 2
    assert units_of(p, Line(id="1", sku="A", qty=None, unit="box")) == 0
    order = Order(id="o", lines=[Line(id="1", sku="A", qty=2, unit="pallet")])
    assert "Confirm selling unit" in line_issues(order, order.lines[0], NOW_CATALOG)


def test_missing_quantity_message():
    order = Order(id="o", lines=[Line(id="1", sku="A", qty=None, unit="box")])
    assert line_issues(order, order.lines[0], NOW_CATALOG) == [
        "Enter a whole quantity from 1 to 1,000"
    ]


def test_quantity_limit_is_configurable():
    order = Order(id="o", lines=[Line(id="1", sku="A", qty=11, unit="piece")])
    assert line_issues(order, order.lines[0], NOW_CATALOG, max_qty=10) == [
        "Enter a whole quantity from 1 to 10"
    ]
    assert line_issues(order, order.lines[0], NOW_CATALOG) == []


def test_whole_float_quantity_is_accepted():
    order = Order(id="o", lines=[Line(id="1", sku="A", qty=3.0, unit="piece")])
    assert line_issues(order, order.lines[0], NOW_CATALOG) == []


def test_same_sku_demand_is_combined():
    order = Order(
        id="o",
        lines=[
            Line(id="1", sku="A", qty=5, unit="box"),
            Line(id="2", sku="A", qty=5, unit="box"),
        ],
    )
    for line in order.lines:
        assert line_issues(order, line, NOW_CATALOG) == ["Short by 20 pieces"]


def test_fit_rule():
    cat = NOW_CATALOG
    ok = Order(
        id="o",
        lines=[
            Line(id="m", sku="A", qty=1, unit="piece"),
            Line(id="x", sku="B", qty=1, unit="piece", for_line="m"),
        ],
    )
    assert line_issues(ok, ok.lines[1], cat) == []
    missing = Order(id="o", lines=[Line(id="x", sku="B", qty=1, unit="piece", for_line="gone")])
    assert line_issues(missing, missing.lines[0], cat) == ["Does not fit the selected product"]
    wrong = Order(
        id="o",
        lines=[
            Line(id="m", sku="B", qty=1, unit="piece"),
            Line(id="x", sku="B", qty=1, unit="piece", for_line="m"),
        ],
    )
    assert line_issues(wrong, wrong.lines[1], cat) == ["Does not fit the selected product"]


def test_stale_by_age(world):
    o = world.order("K-1041")
    now = world.now
    assert not is_stock_stale(o, now)
    o.stock_checked_at = now - timedelta(minutes=60)
    assert not is_stock_stale(o, now)
    o.stock_checked_at = now - timedelta(minutes=61)
    assert is_stock_stale(o, now)
    assert is_stock_stale(o, now, timedelta(minutes=120)) is False
    o.stock_checked_at = None
    assert is_stock_stale(o, now)
    assert "Refresh the stock snapshot" in order_issues(
        o, world.catalog, world.customers, now, prices=world.prices(o.customer_id)
    )


def test_checks_drop_review_prompts_only(world):
    o = world.order("K-1041")
    full = order_issues(
        o, world.catalog, world.customers, world.now, prices=world.prices(o.customer_id)
    )
    assert full == ["Review line 1", "Review line 2"]
    assert (
        checks(o, world.catalog, world.customers, world.now, prices=world.prices(o.customer_id))
        == []
    )


def test_review_requires_clean_line_and_clears_approval(world):
    o = world.order("K-1042")
    o.approved = True
    assert review_line(o, o.lines[0], world.catalog) is False
    assert o.approved is True and o.lines[0].reviewed is False
    o2 = world.order("K-1041")
    o2.approved = True
    assert review_line(o2, o2.lines[0], world.catalog) is True
    assert o2.approved is False and o2.lines[0].reviewed is True


def test_invalidate_all_lines_and_error_status(world):
    o = world.order("K-1041")
    world.approve(o)
    o.status = "error"
    invalidate(o)
    assert o.approved is False
    assert all(not x.reviewed for x in o.lines)
    assert o.status == "open"


def test_can_approve_requires_no_issues(world):
    o = world.order("K-1041")
    assert (
        can_approve(
            o, world.catalog, world.customers, world.now, prices=world.prices(o.customer_id)
        )
        is False
    )
    for line in o.lines:
        review_line(o, line, world.catalog)
    assert (
        can_approve(
            o, world.catalog, world.customers, world.now, prices=world.prices(o.customer_id)
        )
        is True
    )


def test_handoff_block_priority(world):
    o = world.order("K-1041")
    o.status = "held"
    assert handoff_block(
        o, world.catalog, world.customers, world.now, prices=world.prices(o.customer_id)
    ) == ("Reopen this request before submitting.")


def test_offered_substitutes_need_listing_and_stock(world):
    lid = world.catalog["LID-95"]
    line = Line(id="b", sku="LID-95", qty=2, unit="carton")
    assert [p.sku for p in offered_substitutes(lid, line, world.catalog)] == ["LID-95R"]
    world.catalog["LID-95R"].stock = 1500
    assert offered_substitutes(lid, line, world.catalog) == []
    box = world.catalog["CUP-500"]
    assert offered_substitutes(box, line, world.catalog) == []


def test_missing_price_is_part_of_the_one_approval_gate(world):
    o = world.order("K-1041")
    world.approve(o)
    prices = world.prices(o.customer_id)
    assert can_approve(o, world.catalog, world.customers, world.now, prices=prices) is True
    del prices["NAP-W"]
    full = order_issues(o, world.catalog, world.customers, world.now, prices=prices)
    assert full == ["Line 2: No price for this customer"]
    assert checks(o, world.catalog, world.customers, world.now, prices=prices) == full
    assert can_approve(o, world.catalog, world.customers, world.now, prices=prices) is False
    assert handoff_block(o, world.catalog, world.customers, world.now, prices=prices) == full[0]


def test_missing_price_is_not_asked_before_the_customer_is_known(world):
    o = world.order("K-1041")
    o.customer_id = None
    found = order_issues(o, world.catalog, world.customers, world.now, prices={})
    assert "Identify the customer" in found
    assert not any("No price" in x for x in found)
