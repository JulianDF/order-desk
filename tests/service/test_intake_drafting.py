"""Ingest, customer recognition, replies, duplicates and the AI draft."""

import pytest
from desk_helpers import OLIVE_EMAIL, message, receive
from sqlalchemy import func, select

from fakes import FakeExtractor, line
from order_desk.contacts import phones_match
from order_desk.extraction.base import Draft
from order_desk.service import actions, intake
from order_desk.service.deps import Blocked
from order_desk.service.views import request_detail
from order_desk.store.tables import MessageRow, RequestRow

FIRST = "Two cartons of the 350 ml cups and some forks"
REPLY = "Five cartons of forks, please"


def _drafts():
    return {
        FIRST: Draft(
            [line("CUP-350", 2), line("FORK-B", None, certain=False)],
            clarification="How many forks?",
        ),
        REPLY: Draft([line("CUP-350", 2), line("FORK-B", 5)]),
    }


def test_redelivery_is_ignored(make_deps):
    deps = make_deps(FakeExtractor(_drafts()))
    msg = message(FIRST, ext="wamid.1")
    first = intake.ingest(deps, msg)
    again = intake.ingest(deps, msg)
    assert first.request_id and again.request_id is None
    with deps.session() as s:
        assert s.scalar(select(func.count()).select_from(MessageRow)) == 1
        assert s.scalar(select(func.count()).select_from(RequestRow)) == 1


def test_request_ids_are_prefix_and_running_number(make_deps):
    deps = make_deps()
    a = intake.ingest(deps, message("one", ext="1")).request_id
    b = intake.ingest(deps, message("two", sender=OLIVE_EMAIL, channel="email", ext="2")).request_id
    assert (a, b) == ("R-1001", "R-1002")


@pytest.mark.parametrize(
    "a,b,same",
    [
        ("+972555010001", "972555010001", True),
        ("+972 55-501-0001", "0555010001", True),
        ("00972555010001", "+972555010001", True),
        ("+972555010001", "+972555010002", False),
        ("1234", "991234", False),  # too short to be a whole number
    ],
)
def test_phone_formats(a, b, same):
    assert phones_match(a, b, "972") is same


def test_national_number_needs_a_country_code_to_match_an_international_one():
    assert phones_match("+972555010001", "0555010001") is False
    assert phones_match("0555010001", "055-501-0001") is True


def test_known_sender_is_recognised_in_any_phone_format(make_deps):
    deps = make_deps(FakeExtractor(_drafts()))
    deps.intake_policy = intake.IntakePolicy(phone_country_code="972")
    rid = receive(deps, message(FIRST, sender="0555010001"))
    assert request_detail(deps, rid)["customer"]["id"] == "carmel"


def test_unknown_sender_needs_customer_identification(make_deps):
    deps = make_deps(FakeExtractor(_drafts()))
    rid = receive(deps, message(FIRST, sender="+972555019999"))
    d = request_detail(deps, rid)
    assert d["customer"] is None
    assert d["checks"][0] == "Identify the customer"
    assert d["prices_basis"] == "list"


def test_model_certainty_sets_confirmation_and_nothing_is_reviewed(make_deps):
    deps = make_deps(FakeExtractor(_drafts()))
    d = request_detail(deps, receive(deps, message(FIRST)))
    cups, forks = d["lines"]
    assert cups["sku_confirmed"] and cups["qty_confirmed"] and cups["unit_confirmed"]
    assert not forks["qty_confirmed"] and not forks["unit_confirmed"]
    assert not any(x["reviewed"] for x in d["lines"]) and d["approved"] is False
    assert d["suggested_clarification"] == "How many forks?"
    assert d["stock_checked_at"] is not None
    assert cups["unit_price"] == "0.150"  # 0.16 times the customer's 0.94, from the ERP


def test_reply_attaches_to_the_waiting_request_and_redrafts(make_deps):
    deps = make_deps(FakeExtractor(_drafts()))
    rid = receive(deps, message(FIRST, ext="m1"))
    actions.review_line(deps, rid, "a")
    actions.send_clarification(deps, rid)
    assert request_detail(deps, rid)["status"] == "waiting"

    again = receive(deps, message(REPLY, sender="972555010001", ext="m2"))
    assert again == rid
    d = request_detail(deps, rid)
    assert d["status"] == "open" and d["awaiting_reply"] is False
    assert [m["direction"] for m in d["messages"]] == ["in", "out", "in"]
    cups, forks = d["lines"]
    assert cups["reviewed"] is True  # unchanged line keeps its review
    assert forks["qty"] == 5 and forks["reviewed"] is False
    assert "Waiting for customer clarification" not in d["issues"]


def test_message_from_sender_without_waiting_request_opens_a_new_one(make_deps):
    deps = make_deps(FakeExtractor(_drafts()))
    a = receive(deps, message(FIRST, ext="m1"))
    b = receive(deps, message(REPLY, ext="m2"))
    assert a != b


def test_duplicate_rule_quoted_request_id(make_deps):
    deps = make_deps(FakeExtractor())
    first = intake.ingest(deps, message("order", ext="1")).request_id
    deps.extractor.drafts["copy of my order"] = Draft([line("CUP-350", 2)], references=[first])
    same = receive(deps, message("copy of my order", "orders@carmel.example", "email", ext="2"))
    assert request_detail(deps, same)["duplicate"]["of"] == first


def test_duplicate_rule_request_id_of_another_customer_is_not_a_duplicate(make_deps):
    deps = make_deps(FakeExtractor())
    first = intake.ingest(deps, message("order", ext="1")).request_id  # a known customer
    deps.extractor.drafts["see my order"] = Draft([line("CUP-350", 2)], references=[first])
    other = receive(deps, message("see my order", OLIVE_EMAIL, "email", ext="2"))
    assert request_detail(deps, other)["duplicate"] is None
    # An unidentified sender may be the same customer: the clerk decides.
    unknown = receive(deps, message("see my order", "+972555019999", ext="3"))
    d = request_detail(deps, unknown)
    assert d["duplicate"]["of"] == first and d["badge"]["text"] == "Possible duplicate"


def test_linking_never_copies_messages_to_another_customers_request(make_deps):
    deps = make_deps(FakeExtractor())
    first = intake.ingest(deps, message("order", ext="1")).request_id
    deps.extractor.drafts["see my order"] = Draft([line("CUP-350", 2)], references=[first])
    unknown = receive(deps, message("see my order", "+972555019999", ext="2"))
    actions.pick_customer(deps, unknown, "olive")  # turns out to be another customer
    with pytest.raises(Blocked, match="belongs to another customer"):
        actions.link_duplicate(deps, unknown)
    assert len(request_detail(deps, first)["messages"]) == 1


def test_duplicate_reference_matches_ids_in_any_case(make_deps):
    deps = make_deps(FakeExtractor())
    deps.request_prefix = "ord-"
    first = intake.ingest(deps, message("order", ext="1")).request_id
    assert first == "ord-1001"
    deps.extractor.drafts["again"] = Draft([line("CUP-350", 2)], references=["ORD-1001"])
    rid = receive(deps, message("again", ext="2"))
    assert request_detail(deps, rid)["duplicate"]["of"] == first


def test_duplicate_rule_same_customer_same_reference(make_deps):
    deps = make_deps(FakeExtractor())
    deps.extractor.drafts["po 4471"] = Draft([line("CUP-350", 2)], references=["PO-4471"])
    deps.extractor.drafts["po 4471 again"] = Draft([line("CUP-350", 2)], references=["po-4471"])
    a = receive(deps, message("po 4471", ext="1"))
    b = receive(
        deps, message("po 4471 again", channel="email", sender="orders@carmel.example", ext="2")
    )
    other = receive(deps, message("po 4471 again", OLIVE_EMAIL, "email", ext="3"))
    assert request_detail(deps, a)["duplicate"] is None
    assert request_detail(deps, b)["duplicate"]["of"] == a
    assert request_detail(deps, other)["duplicate"] is None  # another customer


def test_keep_separate_clears_the_duplicate_issue(make_deps):
    deps = make_deps(FakeExtractor())
    first = intake.ingest(deps, message("order", ext="1")).request_id
    deps.extractor.drafts["again"] = Draft([line("CUP-350", 2)], references=[first])
    rid = receive(deps, message("again", ext="2"))
    actions.keep_separate(deps, rid)
    assert "Resolve the possible duplicate" not in request_detail(deps, rid)["issues"]


def test_failed_extraction_leaves_request_without_lines_and_clerk_can_add(make_deps):
    deps = make_deps(FakeExtractor())
    rid = receive(deps, message("something the model cannot read"))
    d = request_detail(deps, rid)
    assert d["drafting"] == "failed" and d["lines"] == []
    assert "Add an order line" in d["checks"]
    assert any("AI draft failed" in e["label"] for e in d["events"])
    actions.add_line(deps, rid, "CUP-350", 2, "carton")
    actions.refresh_stock(deps, rid)
    d = request_detail(deps, rid)
    assert d["lines"][0]["sku_confirmed"] and d["checks"] == []


def test_no_model_configured_is_recorded(make_deps):
    deps = make_deps(None)
    d = request_detail(deps, receive(deps, message(FIRST)))
    assert d["drafting"] == "unavailable" and d["lines"] == []
    assert any("No model is configured" in e["label"] for e in d["events"])


def test_redraft_on_request(make_deps):
    deps = make_deps(FakeExtractor())
    rid = receive(deps, message(FIRST))
    deps.extractor.drafts.update(_drafts())
    actions.redraft(deps, rid)
    assert len(request_detail(deps, rid)["lines"]) == 2


def test_model_never_sees_prices(make_deps):
    deps = make_deps(FakeExtractor(_drafts()))
    receive(deps, message(FIRST))
    entry = deps.extractor.inputs[0].catalog[0]
    assert not hasattr(entry, "list_price") and not hasattr(entry, "stock")
