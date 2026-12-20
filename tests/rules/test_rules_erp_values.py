"""The rules check what the ERP supplies, block a held or waiting request, distrust stock
times in the future, and find references in any common spelling."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from order_desk.domain import Line, Order, Product
from order_desk.rules import (
    INVALID_PRICE,
    INVALID_UNIT_SIZE,
    ON_HOLD,
    find_references,
    is_stock_stale,
    line_amount,
    line_issues,
    mentions,
    offered_substitutes,
    order_issues,
    order_total,
    reference_key,
    round_half_up,
    valid_price,
    valid_unit_size,
)

NOW = datetime(2026, 12, 17, 10, 0).astimezone()


def _order(unit_size=12, **kw):
    catalog = {"A": Product("A", "A", units={"piece": 1, "box": unit_size}, stock=10**9)}
    line = Line(id="a", sku="A", qty=2, unit="box", reviewed=True)
    order = Order(id="o", customer_id="c", lines=[line], stock_checked_at=NOW, **kw)
    return order, catalog


@pytest.mark.parametrize("price", ["0", "-5", "NaN", "Infinity", "1E+30", "-0"])
def test_untrustworthy_prices_block_and_add_nothing(price):
    order, catalog = _order()
    prices = {"A": Decimal(price)}
    found = order_issues(order, catalog, {"c"}, NOW, prices=prices)
    assert f"Line 1: {INVALID_PRICE}" in found
    assert line_amount(catalog["A"], order.lines[0], prices) == Decimal("0.00")
    assert order_total(order, catalog, prices) == Decimal("0.00")


def test_a_good_price_passes():
    order, catalog = _order()
    assert order_issues(order, catalog, {"c"}, NOW, prices={"A": Decimal("0.5")}) == []
    assert line_amount(catalog["A"], order.lines[0], {"A": Decimal("0.5")}) == Decimal("12.00")


@pytest.mark.parametrize("size", [0, -10, 2.5, True, 10**10])
def test_untrustworthy_unit_sizes_block(size):
    order, catalog = _order(unit_size=size)
    assert INVALID_UNIT_SIZE in line_issues(order, order.lines[0], catalog)
    assert line_amount(catalog["A"], order.lines[0], {"A": Decimal("1")}) == Decimal("0.00")


def test_validity_helpers():
    assert valid_unit_size(12) and valid_unit_size(12.0) and not valid_unit_size("12")
    assert valid_price(Decimal("0.001")) and not valid_price(None) and not valid_price("x")


def test_rounding_never_raises_on_large_values():
    assert round_half_up(Decimal("1E+40"), Decimal("0.01")) == Decimal("1E+40")
    assert round_half_up(Decimal("NaN"), Decimal("0.01")).is_nan()


def test_held_and_waiting_requests_cannot_be_approved():
    order, catalog = _order(status="held")
    prices = {"A": Decimal("1")}
    assert order_issues(order, catalog, {"c"}, NOW, prices=prices)[0] == ON_HOLD
    order.status = "waiting"
    assert order_issues(order, catalog, {"c"}, NOW, prices=prices) == [
        "Waiting for customer clarification"
    ]
    order.status, order.awaiting_reply = "open", True  # after a plain reply
    assert order_issues(order, catalog, {"c"}, NOW, prices=prices) == []


def test_stock_time_in_the_future_is_stale_and_naive_times_do_not_raise():
    order, _ = _order()
    order.stock_checked_at = NOW + timedelta(minutes=2)
    assert is_stock_stale(order, NOW) is False  # clock skew
    order.stock_checked_at = NOW + timedelta(days=30)
    assert is_stock_stale(order, NOW) is True
    naive_utc = datetime.now(UTC).replace(tzinfo=None)
    order.stock_checked_at = naive_utc  # naive, taken as UTC
    assert is_stock_stale(order, datetime.now().astimezone()) is False
    assert is_stock_stale(order, naive_utc + timedelta(hours=2)) is True


def test_substitute_stock_counts_other_lines_using_it():
    catalog = {
        "L": Product("L", "Lid", units={"piece": 1}, stock=0, substitutes=("R",)),
        "R": Product("R", "Other lid", units={"piece": 1}, stock=1500),
    }
    short = Line(id="a", sku="L", qty=1000, unit="piece")
    already = Line(id="b", sku="R", qty=1000, unit="piece")
    order = Order(id="o", lines=[short, already])
    assert offered_substitutes(catalog["L"], short, catalog) != []  # this line alone fits
    assert offered_substitutes(catalog["L"], short, catalog, order) == []  # 2000 > 1500


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("request R-1001", ["R-1001"]),
        ("R1001 and #R-1002.", ["R1001", "R-1002"]),
        ("as in SO-2084 / r 1003", ["SO-2084", "r 1003"]),
        ("1001 cups, Room 12", []),
        ("PR-1001", ["PR-1001"]),  # the written form, not request R-1001
    ],
)
def test_find_references(text, expected):
    assert find_references(text, ["R-"]) == expected


def test_reference_keys_and_mentions():
    assert reference_key("#r-1001.") == "R1001"
    assert mentions("is it order so 2084?", "SO-2084")
    assert not mentions("SO-20845", "SO-2084")
    assert not mentions("send 4471 cups", "4471")  # too short to tell from a quantity
    assert mentions("ref 0044712", "0044712")
