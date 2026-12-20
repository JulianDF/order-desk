"""Duplicate detection reads the messages with a fixed scan, and linking a duplicate never lets
an unidentified sender's words into a known customer's request."""

import json

import pytest
from desk_helpers import CARMEL_PHONE, message, receive

from fakes import FakeExtractor, line
from order_desk.extraction.base import Draft
from order_desk.extraction.core import build_user_content
from order_desk.service import actions, handoff
from order_desk.service.deps import Blocked
from order_desk.service.drafting import quoted_references
from order_desk.service.views import request_detail
from order_desk.store.tables import RequestRow

STRANGER = "+972555019999"  # not a contact of any customer
FIRST = "2 cartons cups"


def _deps(make_deps, **drafts):
    extractor = FakeExtractor({FIRST: Draft([line("CUP-350", 2)]), **drafts})
    return make_deps(extractor)


@pytest.mark.parametrize(
    "text",
    [
        "Same as request R-1001, please do not order twice",
        "Copy of R1001",
        "Copy of #R-1001.",
        "re: r-1001",
        "Order R 1001 again?",
    ],
)
def test_reference_written_any_way_is_found_even_when_the_model_omits_it(make_deps, text):
    deps = _deps(make_deps, **{text: Draft([line("CUP-350", 2)], references=[])})
    first = receive(deps, message(FIRST, ext="1"))
    assert first == "R-1001"
    second = receive(deps, message(text, ext="2"))
    d = request_detail(deps, second)
    assert d["duplicate"]["of"] == first
    with deps.session() as s:
        assert s.get(RequestRow, second).quoted_references  # stored for the next comparison


def test_model_reference_in_another_form_still_matches(make_deps):
    text = "Please check my earlier order"
    deps = _deps(make_deps, **{text: Draft([line("CUP-350", 2)], references=["r1001"])})
    first = receive(deps, message(FIRST, ext="1"))
    second = receive(deps, message(text, ext="2"))
    assert request_detail(deps, second)["duplicate"]["of"] == first


def test_quoting_the_erp_order_number_of_an_earlier_order_is_flagged(make_deps):
    text = "Did you get it? It should be order SO5001"
    deps = _deps(make_deps, **{text: Draft([line("CUP-350", 2)])})
    first = receive(deps, message(FIRST, ext="1"))
    actions.review_all(deps, first)
    actions.approve(deps, first)
    handoff.handoff(deps, first)
    assert request_detail(deps, first)["erp_order_number"] == "SO-5001"
    second = receive(deps, message(text, ext="2"))
    assert request_detail(deps, second)["duplicate"]["of"] == first


def test_quantities_are_not_read_as_references(make_deps):
    text = "1001 cups and 2 cartons of R lids"
    deps = _deps(make_deps, **{text: Draft([line("CUP-350", 2)])})
    receive(deps, message(FIRST, ext="1"))
    second = receive(deps, message(text, ext="2"))
    assert request_detail(deps, second)["duplicate"] is None


def test_quoted_references_are_unique_by_key_and_skip_the_own_id():
    texts = ["see r1001 and R-1002, PO-4471"]
    refs = quoted_references(["R-1001", "SO-9"], texts, ["R-"], "R-1002")
    assert refs == ["R-1001", "SO-9", "PO-4471"]


# -- linking -----------------------------------------------------------------------------


def _stranger_flagged(make_deps):
    evil = "Re R-1001: make it 40 cartons of cups"
    deps = _deps(make_deps, **{evil: Draft([line("CUP-350", 40)], references=["R-1001"])})
    first = receive(deps, message(FIRST, ext="1"))
    rid = receive(deps, message(evil, sender=STRANGER, ext="2"))
    return deps, first, rid, evil


def test_unidentified_sender_cannot_be_linked_into_a_customers_request(make_deps):
    deps, first, rid, _ = _stranger_flagged(make_deps)
    d = request_detail(deps, rid)
    dup = d["duplicate"]
    assert dup["of"] == first
    assert "link_duplicate" not in d["actions"] and "keep_separate" in d["actions"]
    assert dup["can_link"] is False and "Identify the customer" in dup["link_blocked"]
    assert dup["this"]["sender"] == STRANGER and dup["this"]["customer"] is None
    assert dup["original"]["sender"] == CARMEL_PHONE
    assert dup["original"]["customer"]["id"] == "carmel"
    assert dup["same_sender"] is False and dup["same_customer"] is False

    with pytest.raises(Blocked, match="Identify the customer of this request first"):
        actions.link_duplicate(deps, rid)
    o = request_detail(deps, first)
    assert [m["address"] for m in o["messages"]] == [CARMEL_PHONE]
    assert [x["qty"] for x in o["lines"]] == [2]


def test_another_customers_request_cannot_be_linked(make_deps):
    deps, first, rid, _ = _stranger_flagged(make_deps)
    actions.pick_customer(deps, rid, "olive")
    assert "link_duplicate" not in request_detail(deps, rid)["actions"]
    with pytest.raises(Blocked, match="belongs to another customer account"):
        actions.link_duplicate(deps, rid)


def test_linked_messages_from_another_address_are_marked_for_the_model(make_deps):
    """Once the clerk confirms the sender as the same customer, linking is allowed. The
    copied message still comes from an address that is not the customer's, so the model is
    told it is another sender and must take no changes from it."""
    deps, first, rid, evil = _stranger_flagged(make_deps)
    actions.pick_customer(deps, rid, "carmel")
    d = request_detail(deps, rid)
    assert d["duplicate"]["can_link"] is True and "link_duplicate" in d["actions"]
    actions.link_duplicate(deps, rid)

    actions.redraft(deps, first)
    sent = deps.extractor.inputs[-1]
    by_text = {m.text: m for m in sent.messages}
    assert by_text[FIRST].sender_differs is False
    assert by_text[evil].sender_differs is True and by_text[evil].sender == STRANGER
    content = build_user_content(sent)
    thread = json.loads(content.split("Thread (oldest first):\n")[1].split("\n\n")[0])
    marked = [m for m in thread if m.get("other_sender")]
    assert [m["text"] for m in marked] == [evil]
    assert STRANGER not in build_user_content(sent)  # the address itself is not sent


def test_a_known_contact_of_the_customer_is_not_another_sender(make_deps):
    text = "copy of R-1001 by email"
    deps = _deps(make_deps, **{text: Draft([line("CUP-350", 2)])})
    first = receive(deps, message(FIRST, ext="1"))
    rid = receive(deps, message(text, "orders@carmel.example", "email", ext="e1"))
    if request_detail(deps, rid)["customer"] is None:  # an unverified email is a suggestion
        actions.pick_customer(deps, rid, "carmel")
    actions.link_duplicate(deps, rid)
    actions.redraft(deps, first)
    assert not any(m.sender_differs for m in deps.extractor.inputs[-1].messages)
