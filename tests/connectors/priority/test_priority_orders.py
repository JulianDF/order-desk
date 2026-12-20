"""Orders found by reference: lines, leftovers of rejected creates, several orders with one
reference; exact prices on the wire; stock paging and the price day."""

from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from order_desk.connectors.base import ErpAmbiguous, ErpRejected, FoundLine
from order_desk.connectors.priority.client import dumps
from order_desk.domain import ErpOrderLine

from .fake_priority import FakePriority
from .test_priority_connector import erp, make, request  # noqa: F401  (fixture)


def test_found_order_carries_its_lines_in_base_units(erp):  # noqa: F811
    connector = make(erp)
    connector.create_order(request())
    found = connector.find_order("REF-1")
    assert found.lines == [FoundLine("P-1", Decimal(24)), FoundLine("P-2", Decimal(3))]
    expand = [r for r in erp.requests if r.method == "GET" and r.url.path.endswith("/ORDERS")][-1]
    assert "PARTNAME" in expand.url.params["$expand"] and "TQUANT" in expand.url.params["$expand"]


def test_partial_leftover_of_a_rejected_create_is_cancelled(erp):  # noqa: F811
    connector = make(erp)
    erp.fail_next = "reject_partial"
    with pytest.raises(ErpRejected):
        connector.create_order(request())
    # Priority kept the header and the first line; it is cancelled although it has a line
    assert len(erp.orders[0]["ORDERITEMS_SUBFORM"]) == 1
    assert erp.orders[0]["ORDSTATUSDES"] == "Canceled"
    assert connector.find_order("REF-1") is None
    created = connector.create_order(request())
    assert connector.find_order("REF-1").number == created.number


def test_partial_leftover_that_stays_is_reported_with_the_lines_it_kept(erp):  # noqa: F811
    connector = make(erp, cancel_status="")
    erp.fail_next = "reject_partial"
    with pytest.raises(ErpRejected):
        connector.create_order(request())
    found = connector.find_order("REF-1")
    # the caller compares these lines with what it sent and refuses to adopt the order
    assert found is not None and found.lines == [FoundLine("P-1", Decimal(24))]


def test_two_live_orders_with_one_reference_are_ambiguous(erp):  # noqa: F811
    connector = make(erp)
    connector.create_order(request())
    connector.create_order(request())  # as if a lost create had landed after all
    with pytest.raises(ErpAmbiguous) as caught:
        connector.find_order("REF-1")
    assert caught.value.numbers == ["SO00000001", "SO00000002"]


def test_cancelled_orders_and_bare_headers_do_not_count(erp):  # noqa: F811
    connector = make(erp)
    connector.create_order(request())
    erp.orders[0]["ORDSTATUSDES"] = "Canceled"
    erp.fail_next = "reject_line"
    with pytest.raises(ErpRejected):
        connector.create_order(request())
    created = connector.create_order(request())
    assert connector.find_order("REF-1").number == created.number


def test_cleanup_after_rejection_leaves_cancelled_orders_alone(erp):  # noqa: F811
    connector = make(erp)
    connector.create_order(request())
    erp.orders[0]["ORDSTATUSDES"] = "Canceled"
    erp.fail_next = "reject"
    with pytest.raises(ErpRejected):
        connector.create_order(request())
    assert erp.patch_bodies == []


def test_price_is_sent_as_the_exact_decimal(erp):  # noqa: F811
    price = Decimal("0.123456789012345678")
    lines = [ErpOrderLine("P-2", 1, "ea", 1, price, Decimal("0.12"))]
    make(erp).create_order(request(lines=lines))
    post = [r for r in erp.requests if r.method == "POST"][0]
    assert b'"PRICE": 0.123456789012345678' in post.content
    assert post.headers["content-type"] == "application/json"


def test_dumps_writes_decimals_as_numbers_and_refuses_nan():
    assert dumps({"a": [Decimal("1E+2"), Decimal("8")], "b": "x"}) == '{"a": [100, 8], "b": "x"}'
    with pytest.raises(ValueError):
        dumps({"a": Decimal("NaN")})


def test_stock_pages_are_sorted_on_a_unique_key():
    fake = FakePriority()
    fake.add_part("P-1", "One")
    for n in range(5):
        fake.add_balance("P-1", 10, "Main", location=str(n))
    stock = make(fake).get_stock(["P-1"])  # page size 2: three pages
    assert stock == {"P-1": 50}
    orderby = [r for r in fake.requests if r.url.path.endswith("/PARTBAL")][0].url.params
    assert orderby["$orderby"] == "PARTNAME,WARHSNAME,LOCNAME,CUSTNAME"
    assert orderby["$select"] == "PARTNAME,WARHSNAME,LOCNAME,CUSTNAME,BALANCE"


def test_price_validity_follows_the_given_clock_and_time_zone():
    fake = FakePriority()
    fake.add_part("P-1", "One", base_price=10)
    own = {"PARTNAME": "P-1", "UNITNAME": "ea", "PRICE": Decimal("7"),
           "FROMDATE": "2026-03-02T00:00:00+02:00", "EXPIRYDATE": None}  # fmt: skip
    fake.add_customer("C1", "One", part_prices=[own])
    # 23:30 UTC on 1 March is already 2 March at UTC+2, the company's calendar day
    late = datetime(2026, 3, 1, 23, 30, tzinfo=UTC)
    in_utc = make(fake, clock=lambda: late)
    local = make(fake, clock=lambda: late, timezone=timezone(timedelta(hours=2)))
    assert in_utc.get_prices("C1", ["P-1"]) == {"P-1": Decimal("10")}
    assert local.get_prices("C1", ["P-1"]) == {"P-1": Decimal("7")}


def test_stock_lag_is_exposed_for_the_order_desk(erp):  # noqa: F811
    assert make(erp).order_stock_lag == timedelta(days=1)
    assert make(erp, order_stock_lag=timedelta(0)).order_stock_lag == timedelta(0)
