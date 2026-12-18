"""The ERP's own total is compared with what the clerk approved."""

from decimal import Decimal

import pytest
from desk_helpers import OLIVE_TEXT, approved_request

from fakes import FakeExtractor, line
from order_desk.extraction.base import Draft
from order_desk.service import actions, handoff
from order_desk.service.deps import UpstreamFailed
from order_desk.service.views import export, request_detail


@pytest.fixture
def deps(make_deps):
    return make_deps(FakeExtractor({OLIVE_TEXT: Draft([line("BOX-750", 4)])}))


def _events(d):
    return [e["label"] for e in d["events"]]


def test_differing_total_is_flagged_and_the_confirmation_waits(deps, erp, channels):
    erp.total_delta = Decimal("-20.00")
    rid = approved_request(deps)
    handoff.handoff(deps, rid)
    d = request_detail(deps, rid)
    approved = Decimal(d["submitted_total"])
    assert d["status"] == "submitted" and d["erp_order_number"] == "SO-5001"
    assert d["erp_total"] == str(approved - 20) and d["erp_total_differs"] is True
    assert any(
        f"recorded a total of {d['erp_total']}" in e and f"approved total was {approved}" in e
        for e in _events(d)
    )
    assert d["confirmation"] == "" and channels["email"].sent == []
    assert "retry_confirmation" in d["actions"]
    assert len(erp.created) == 1
    out = export(deps, rid)
    assert out["erp_total"] == d["erp_total"] and out["erp_total_differs"] is True

    actions.retry_confirmation(deps, rid)  # the clerk checked the order and sends it
    d = request_detail(deps, rid)
    assert d["confirmation"] == "sent" and len(channels["email"].sent) == 1
    assert d["erp_total_differs"] is True  # the difference stays on record


def test_equal_total_confirms_as_before(deps, erp, channels):
    erp.total_delta = Decimal("0")
    rid = approved_request(deps)
    handoff.handoff(deps, rid)
    d = request_detail(deps, rid)
    assert d["erp_total"] == d["submitted_total"] and d["erp_total_differs"] is False
    assert d["confirmation"] == "sent" and len(channels["email"].sent) == 1
    assert not any("recorded a total" in e for e in _events(d))


def test_total_equal_to_the_cent_is_not_a_difference(deps, erp):
    erp.total_delta = Decimal("0.004")
    rid = approved_request(deps)
    handoff.handoff(deps, rid)
    assert request_detail(deps, rid)["erp_total_differs"] is False


def test_no_reported_total_behaves_as_before(deps, erp, channels):
    assert erp.total_delta is None
    rid = approved_request(deps)
    handoff.handoff(deps, rid)
    d = request_detail(deps, rid)
    assert d["erp_total"] is None and d["erp_total_differs"] is False
    assert d["confirmation"] == "sent"
    assert export(deps, rid)["erp_total"] is None


def test_an_adopted_order_is_compared_too(deps, erp, channels):
    erp.total_delta = Decimal("5.00")
    erp.raise_after_create = 1  # the order is created, then the answer is lost
    rid = approved_request(deps)
    with pytest.raises(UpstreamFailed):
        handoff.handoff(deps, rid)
    assert request_detail(deps, rid)["status"] == "error"
    handoff.handoff(deps, rid)  # the retry finds and adopts it
    d = request_detail(deps, rid)
    assert len(erp.created) == 1
    assert d["status"] == "submitted" and d["erp_total_differs"] is True
    assert any("adopted" in e for e in _events(d))
    assert d["confirmation"] == "" and channels["email"].sent == []


def test_unavailable_is_still_an_error(deps, erp):
    erp.total_delta = Decimal("1")
    erp.fail_before_create = 1
    rid = approved_request(deps)
    with pytest.raises(UpstreamFailed):
        handoff.handoff(deps, rid)
    assert request_detail(deps, rid)["erp_total"] is None
