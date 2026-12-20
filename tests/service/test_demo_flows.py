"""Service-level flows over the demo data: seeding, reply and substitute, repeated handoff, a paused
or failing ERP with safe retry, and duplicate linking. They run through the ingest, draft, action
and handoff code."""

import pytest
from sqlalchemy import func, select

from order_desk.service import actions, connections, handoff
from order_desk.service.context import READ_ONLY
from order_desk.service.deps import Blocked, UpstreamFailed
from order_desk.service.views import request_detail
from order_desk.store.tables import CustomerRow, MessageRow, ProductRow, RequestRow


def detail(env, request_id):
    return request_detail(env.deps, request_id)


def test_seeding_gives_15_requests_75_products_10_customers(demo_env):
    with demo_env.deps.session() as s:
        assert s.scalar(select(func.count()).select_from(RequestRow)) == 15
        assert s.scalar(select(func.count()).select_from(ProductRow)) == 75
        assert s.scalar(select(func.count()).select_from(CustomerRow)) == 10


def test_seeded_senders_are_recognised(demo_env):
    """A website form's details are only a suggestion, for the clerk to confirm."""
    for raw in demo_env.demo.data.requests:
        d = detail(demo_env, raw["id"])
        found = d["suggested_customer"] if raw["channel"] == "web" else d["customer"]
        assert (found["id"] if found else None) == raw["customer"], raw["id"]
        if raw["channel"] == "web":
            assert d["customer"] is None and "Identify the customer" in d["checks"]


def test_demo_duplicate_comes_from_the_duplicate_rule(demo_env):
    with demo_env.deps.session() as s:
        row = s.get(RequestRow, "K-1039")
        assert row.quoted_references == ["K-1042"]
        assert row.duplicate_of == "K-1042"
    assert "Resolve the possible duplicate" in detail(demo_env, "K-1039")["issues"]


def test_stale_and_unknown_customer_requests_are_blocked(demo_env):
    assert "Refresh the stock snapshot" in detail(demo_env, "K-1034")["checks"]
    assert "Identify the customer" in detail(demo_env, "K-1032")["checks"]
    assert detail(demo_env, "K-1031")["checks"] == ["Line 1: No supported catalog match"]


def test_order_after_reply_and_substitute(demo_env):
    deps, rid = demo_env.deps, "K-1042"
    before = {s: demo_env.stock(s) for s in ("CUP-350", "LID-95R", "FORK-B")}
    assert before == {"CUP-350": 34000, "LID-95R": 12000, "FORK-B": 42000}

    actions.send_clarification(deps, rid)
    assert detail(demo_env, rid)["status"] == "waiting"
    assert "check_for_reply" in detail(demo_env, rid)["actions"]
    demo_env.demo.check_for_reply(deps, rid)

    d = detail(demo_env, rid)
    assert d["status"] == "open"
    assert d["checks"] == ["Line 2: Short by 1,000 pieces"]
    lid = d["lines"][1]
    assert [x["sku"] for x in lid["substitutes"]] == ["LID-95R"]

    actions.accept_substitute(deps, rid, "b", "LID-95R", agreed=True)
    # Every line of this draft carries an AI note, so "review all" leaves each one for the
    # clerk to review on its own.
    assert actions.review_all(deps, rid) == 3
    assert "approve" not in detail(demo_env, rid)["actions"]
    for line_id in ("a", "b", "c"):
        actions.review_line(deps, rid, line_id)
    actions.approve(deps, rid)
    assert detail(demo_env, rid)["total"] == "881.00"
    handoff.handoff(deps, rid)

    d = detail(demo_env, rid)
    assert d["status"] == "submitted"
    assert d["erp_order_number"] == "SO-2084"
    assert d["submitted_total"] == "881.00"
    assert demo_env.stock("CUP-350") == 32000
    assert demo_env.stock("LID-95R") == 10000
    assert demo_env.stock("FORK-B") == 37000
    assert d["confirmation"] == "sent"
    assert d["messages"][-1]["kind"] == "confirmation"
    assert "SO-2084" in d["messages"][-1]["text"]


def test_repeated_handoff_returns_same_order(demo_env):
    deps, rid = demo_env.deps, "K-1041"
    assert demo_env.stock("BOX-750") == 15000
    actions.review_all(deps, rid)
    actions.approve(deps, rid)
    handoff.handoff(deps, rid)
    first = detail(demo_env, rid)["erp_order_number"]
    assert demo_env.stock("BOX-750") == 13000
    handoff.handoff(deps, rid)
    assert detail(demo_env, rid)["erp_order_number"] == first
    assert demo_env.stock("BOX-750") == 13000
    with deps.session() as s:
        from order_desk.connectors.simulated.erp import SimOrder

        assert s.scalar(select(func.count()).select_from(SimOrder)) == 1


def test_paused_erp_and_one_failure_then_safe_retry(demo_env):
    deps, rid = demo_env.deps, "K-1029"
    actions.review_all(deps, rid)
    actions.approve(deps, rid)
    assert demo_env.stock("CUP-500") == 22000

    connections.set_paused(deps, "erp", True)
    with pytest.raises(Blocked, match="ERP is paused"):
        handoff.handoff(deps, rid)
    assert demo_env.stock("CUP-500") == 22000
    assert detail(demo_env, rid)["status"] == "open"

    connections.set_paused(deps, "erp", False)
    with pytest.raises(UpstreamFailed, match="ERP connection interrupted"):
        handoff.handoff(deps, rid)
    d = detail(demo_env, rid)
    assert d["status"] == "error"
    assert d["erp_order_number"] is None
    assert d["handoff_label"] == "Retry handoff"
    assert demo_env.demo.erp.find_order(d["reference"]) is None
    assert demo_env.stock("CUP-500") == 22000

    handoff.handoff(deps, rid)
    d = detail(demo_env, rid)
    assert d["status"] == "submitted"
    assert d["erp_order_number"] == "SO-2084"
    assert demo_env.stock("CUP-500") == 21000

    # An existing ERP number wins, even with the ERP paused.
    connections.set_paused(deps, "erp", True)
    handoff.handoff(deps, rid)
    assert detail(demo_env, rid)["erp_order_number"] == "SO-2084"


def test_linked_email_keeps_its_time_before_later_replies(demo_env):
    deps = demo_env.deps
    actions.link_duplicate(deps, "K-1039")
    assert detail(demo_env, "K-1039")["status"] == "linked"
    messages = detail(demo_env, "K-1042")["messages"]
    assert messages[0]["source_request_id"] == "K-1039"
    assert messages[0]["channel"] == "email"
    assert [m["at"] for m in messages] == sorted(m["at"] for m in messages)
    with deps.session() as s:
        copies = s.scalars(select(MessageRow).where(MessageRow.request_id == "K-1042")).all()
        assert sum(1 for m in copies if m.external_id is None) == 1


def test_submitted_and_linked_requests_are_read_only(demo_env):
    deps = demo_env.deps
    actions.review_all(deps, "K-1041")
    actions.approve(deps, "K-1041")
    handoff.handoff(deps, "K-1041")
    actions.link_duplicate(deps, "K-1039")
    for rid in ("K-1041", "K-1039"):
        for act in (
            lambda r: actions.set_quantity(deps, r, "a", 1),
            lambda r: actions.hold(deps, r),
            lambda r: actions.edit_notes(deps, r, "x"),
            lambda r: actions.pick_customer(deps, r, "olive"),
        ):
            with pytest.raises(Blocked, match=READ_ONLY):
                act(rid)
    assert detail(demo_env, "K-1041")["actions"] == ["export"]
    assert detail(demo_env, "K-1039")["actions"] == []


def test_identifying_the_customer_reads_prices(demo_env):
    deps = demo_env.deps
    actions.pick_customer(deps, "K-1032", "garden")
    d = detail(demo_env, "K-1032")
    assert d["customer"]["id"] == "garden"
    assert d["checks"] == []
    assert d["prices_basis"] == "customer"


def test_reset_restores_the_seed(demo_env):
    deps = demo_env.deps
    actions.review_all(deps, "K-1041")
    actions.approve(deps, "K-1041")
    handoff.handoff(deps, "K-1041")
    demo_env.demo.reset(deps)
    assert detail(demo_env, "K-1041")["status"] == "open"
    assert demo_env.stock("BOX-750") == 15000


def test_simulated_arrival_opens_a_new_drafted_request(demo_env):
    rid = demo_env.demo.simulate_arrival(demo_env.deps)
    assert rid == "K-1043"
    d = detail(demo_env, rid)
    assert d["drafting"] == "drafted"
    assert d["lines"]


def test_demo_numbers_typed_in_national_form_are_recognised(demo_env):
    from order_desk.service.intake import recognise

    deps = demo_env.deps
    assert demo_env.demo.data.phone_country_code == "972"
    assert deps.intake_policy.phone_country_code == "972"
    with deps.session() as s:
        assert recognise(s, "055-501-0001", deps.intake_policy.phone_country_code)
