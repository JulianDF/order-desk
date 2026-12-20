"""An accessory line the customer gave no quantity for gets a proposal: the parent line's
pieces in the accessory's units, rounded up, for the clerk to confirm."""

from desk_helpers import message, receive

from fakes import FakeExtractor, line
from order_desk.domain import BASE_UNIT, Product
from order_desk.extraction.base import Draft
from order_desk.rules import accessory_quantity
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
    assert (lids["qty"], lids["unit"]) == (2, "carton")  # same carton size: 2,000 pieces
    assert lids["qty_confirmed"] is False and lids["unit_confirmed"] is False
    assert "Confirm requested quantity" in lids["issues"]
    actions.review_all(deps, rid)
    assert request_detail(deps, rid)["approved"] is False


def test_a_stated_quantity_is_never_replaced(make_deps):
    deps, rid = _request(make_deps, [line("CUP-350", 2), line("LID-95", 5, for_line=0)])
    lids = _lines(deps, rid)[1]
    assert (lids["qty"], lids["unit"], lids["qty_confirmed"]) == (5, "carton", True)


def test_a_stated_unit_gets_the_same_pieces_in_that_unit(make_deps):
    deps, rid = _request(
        make_deps, [line("CUP-350", 2), line("LID-95", None, unit="sleeve", for_line=0)]
    )
    lids = _lines(deps, rid)[1]
    # 2 cartons of 1,000 cups are 2,000 pieces: 40 sleeves of 50 lids.
    assert (lids["qty"], lids["unit"], lids["qty_confirmed"]) == (40, "sleeve", False)
    assert lids["unit_confirmed"] is True  # the customer named it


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


def test_proposal_counts_pieces_not_unit_names():
    """Two cartons of a 1,000-count parent need four cartons of a 500-count accessory."""
    parent = Product("A", "Parent", units={BASE_UNIT: 1, "carton": 1000})
    child = Product("B", "Child", units={BASE_UNIT: 1, "sleeve": 50})
    draft = Draft([line("A", 2), line("B", None, unit=None, for_line=0)])
    out = lines_from_draft(draft, {"A": parent, "B": child})
    assert out[1].qty is None and out[1].unit is None  # no carton for the child
    child.units["carton"] = 500
    out = lines_from_draft(draft, {"A": parent, "B": child})
    assert (out[1].qty, out[1].unit) == (4, "carton")
    assert out[1].qty_confirmed is False and out[1].unit_confirmed is False


def test_accessory_quantity_rounds_up_and_refuses_bad_sizes():
    parent = Product("A", "Parent", units={BASE_UNIT: 1, "carton": 1000})
    child = Product("B", "Child", units={BASE_UNIT: 1, "carton": 300, "sleeve": 0})
    assert accessory_quantity(parent, 2, "carton", child) == (7, "carton")  # 2,000 / 300
    assert accessory_quantity(parent, 2, "carton", child, "piece") == (2000, "piece")
    assert accessory_quantity(parent, 2, "carton", child, "sleeve") is None
    assert accessory_quantity(parent, None, "carton", child) is None
    assert accessory_quantity(parent, 2.5, "carton", child) is None
    assert accessory_quantity(parent, 0, "carton", child) is None
    parent.units["carton"] = -10
    assert accessory_quantity(parent, 2, "carton", child) is None


def test_clerk_confirms_the_proposal(make_deps):
    deps, rid = _request(
        make_deps, [line("CUP-350", 2), line("LID-95", None, unit=None, for_line=0)]
    )
    actions.confirm_quantity(deps, rid, "b")
    actions.confirm_unit(deps, rid, "b")
    lids = _lines(deps, rid)[1]
    assert (lids["qty"], lids["unit"], lids["qty_confirmed"]) == (2, "carton", True)
    assert "Confirm requested quantity" not in lids["issues"]
    assert "Confirm selling unit" not in lids["issues"]
