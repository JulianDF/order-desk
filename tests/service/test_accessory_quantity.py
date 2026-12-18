"""An accessory line the customer gave no quantity for takes its parent's, unconfirmed."""

from desk_helpers import message, receive

from fakes import FakeExtractor, line
from order_desk.domain import BASE_UNIT, Product
from order_desk.extraction.base import Draft
from order_desk.service import actions
from order_desk.service.drafting import lines_from_draft
from order_desk.service.views import request_detail

TEXT = "Two cartons of the 350 ml cups and matching lids"


def _lines(deps, rid):
    return request_detail(deps, rid)["lines"]


def _request(make_deps, draft_lines):
    deps = make_deps(FakeExtractor({TEXT: Draft(draft_lines)}))
    return deps, receive(deps, message(TEXT))


def test_missing_quantity_is_proposed_from_the_parent_and_needs_confirming(make_deps):
    deps, rid = _request(
        make_deps, [line("CUP-350", 2), line("LID-95", None, unit=None, for_line=0)]
    )
    cups, lids = _lines(deps, rid)
    assert (lids["qty"], lids["unit"]) == (2, "carton")
    assert lids["qty_confirmed"] is False and lids["unit_confirmed"] is True
    assert "Confirm requested quantity" in lids["issues"]
    actions.review_all(deps, rid)
    assert request_detail(deps, rid)["approved"] is False


def test_a_stated_quantity_is_never_replaced(make_deps):
    deps, rid = _request(make_deps, [line("CUP-350", 2), line("LID-95", 5, for_line=0)])
    lids = _lines(deps, rid)[1]
    assert (lids["qty"], lids["unit"], lids["qty_confirmed"]) == (5, "carton", True)


def test_a_stated_unit_that_differs_is_left_alone(make_deps):
    deps, rid = _request(
        make_deps, [line("CUP-350", 2), line("LID-95", None, unit="sleeve", for_line=0)]
    )
    assert _lines(deps, rid)[1]["qty"] is None


def test_no_proposal_without_a_parent_quantity_or_for_line(make_deps):
    deps, rid = _request(
        make_deps,
        [
            line("CUP-350", None, unit=None),
            line("LID-95", None, unit=None, for_line=0),
            line("LID-95R", None, unit=None),
        ],
    )
    assert [x["qty"] for x in _lines(deps, rid)] == [None, None, None]


def test_unit_must_exist_on_both_products():
    parent = Product("A", "Parent", units={BASE_UNIT: 1, "carton": 1000})
    child = Product("B", "Child", units={BASE_UNIT: 1, "sleeve": 50})
    draft = Draft([line("A", 2), line("B", None, unit=None, for_line=0)])
    out = lines_from_draft(draft, {"A": parent, "B": child})
    assert out[1].qty is None and out[1].unit is None
    child.units["carton"] = 500
    out = lines_from_draft(draft, {"A": parent, "B": child})
    assert (out[1].qty, out[1].unit, out[1].qty_confirmed) == (2, "carton", False)
    assert out[1].unit_confirmed is True  # as confirmed as the parent's unit


def test_clerk_confirms_the_proposal_with_one_click(make_deps):
    deps, rid = _request(
        make_deps, [line("CUP-350", 2), line("LID-95", None, unit=None, for_line=0)]
    )
    actions.confirm_quantity(deps, rid, "b")
    lids = _lines(deps, rid)[1]
    assert (lids["qty"], lids["unit"], lids["qty_confirmed"]) == (2, "carton", True)
    assert "Confirm requested quantity" not in lids["issues"]
    assert "Confirm selling unit" not in lids["issues"]
