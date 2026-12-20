"""The queue reads its data in a fixed number of queries, and values from the ERP that the
rules cannot trust block approval instead of breaking the view."""

from decimal import Decimal

from desk_helpers import OLIVE_TEXT, approved_request, message, receive
from sqlalchemy import event, update

from fakes import FakeExtractor, line
from order_desk.extraction.base import Draft
from order_desk.rules import INVALID_PRICE
from order_desk.service import actions
from order_desk.service.views import queue, request_detail
from order_desk.store.tables import PriceRow


def _count_queries(deps, fn):
    seen = []

    def before(conn, cursor, statement, *args):
        seen.append(statement)

    event.listen(deps.engine, "before_cursor_execute", before)
    try:
        fn()
    finally:
        event.remove(deps.engine, "before_cursor_execute", before)
    return len(seen)


def _requests(deps, n, start):
    for i in range(n):
        receive(deps, message(OLIVE_TEXT, sender=f"+97255501{start + i:04d}", ext=f"q{start + i}"))


def test_queue_queries_do_not_grow_with_the_number_of_requests(make_deps):
    deps = make_deps(FakeExtractor({OLIVE_TEXT: Draft([line("BOX-750", 4)])}))
    receive(deps, message(OLIVE_TEXT, ext="known"))  # a known customer, with prices
    _requests(deps, 3, 0)
    few = _count_queries(deps, lambda: queue(deps, status="all"))
    _requests(deps, 6, 100)
    many = _count_queries(deps, lambda: queue(deps, status="all"))
    assert many == few


def test_queue_agrees_with_the_request_view(make_deps):
    deps = make_deps(FakeExtractor({OLIVE_TEXT: Draft([line("BOX-750", 4)])}))
    receive(deps, message(OLIVE_TEXT, ext="known"))
    _requests(deps, 2, 0)
    rid = approved_request(deps, approve=False)
    actions.hold(deps, rid)
    items = queue(deps, status="all")["items"]
    assert len(items) == 4
    for item in items:
        d = request_detail(deps, item["id"])
        assert item["checks_count"] == len(d["checks"]), item["id"]
        assert item["badge"] == d["badge"]
        assert item["preview"] == d["messages"][0]["text"]
        assert (item["customer"] or {}).get("id") == (d["customer"] or {}).get("id")


def _set_price(deps, rid, value):
    with deps.session() as s:
        s.execute(update(PriceRow).values(unit_price=value))
        s.commit()


def test_absurd_or_zero_erp_prices_block_and_never_break_the_view(make_deps):
    deps = make_deps(FakeExtractor({OLIVE_TEXT: Draft([line("BOX-750", 4)])}))
    rid = approved_request(deps, approve=False)
    for value in (Decimal("1E+30"), Decimal("0"), Decimal("-5")):
        _set_price(deps, rid, value)
        d = request_detail(deps, rid)  # no exception
        assert f"Line 1: {INVALID_PRICE}" in d["issues"]
        assert d["total"] == "0.00"
        assert "approve" not in d["actions"]
        queue(deps, status="all")
