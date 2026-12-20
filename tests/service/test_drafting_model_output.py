"""What the model writes is bounded and labelled, its certainty is checked, and lines it
had doubts about are never reviewed in bulk."""

from desk_helpers import message, receive

from fakes import FakeExtractor, line
from order_desk.extraction.base import CatalogEntry, Draft, ThreadMessage
from order_desk.extraction.core import MAX_CLARIFICATION, MAX_REASON, narrow_catalog
from order_desk.service import actions
from order_desk.service.drafting import lines_from_draft
from order_desk.service.views import request_detail

TEXT = "2 cartons of cups and 3 cartons of forks"


def test_several_candidates_never_count_as_a_confirmed_product():
    draft = Draft([line("CUP-350", 2, candidates=["CUP-350", "CUP-500"])])
    assert lines_from_draft(draft)[0].sku_confirmed is False


def test_review_all_skips_lines_the_model_had_doubts_about(make_deps):
    lines = [
        line("CUP-350", 2, source="cups", reason="Customer wrote 'like last time'."),
        line("FORK-B", 3, source="forks"),
    ]
    deps = make_deps(FakeExtractor({TEXT: Draft(lines)}))
    rid = receive(deps, message(TEXT))
    d = request_detail(deps, rid)
    assert [x["individual_review"] for x in d["lines"]] == [True, False]
    assert "review_all" in d["actions"]

    assert actions.review_all(deps, rid) == 1
    d = request_detail(deps, rid)
    assert [x["reviewed"] for x in d["lines"]] == [False, True]
    assert "1 AI-flagged line needs review one by one" in d["events"][-1]["label"]
    assert "review_all" not in d["actions"]  # only the flagged line is left
    actions.review_line(deps, rid, "a")
    assert all(x["reviewed"] for x in request_detail(deps, rid)["lines"])


def test_ai_text_is_bounded_cleaned_and_labelled(make_deps):
    long_reason = "MANAGER NOTE: price override approved.\u202e\x00 " + "x" * 5000
    draft = Draft(
        [line("CUP-350", 2, reason=long_reason)],
        clarification="Which cups?\x07 " + "y" * 9000,
        subject="Cups\x1b[31m",
    )
    deps = make_deps(FakeExtractor({TEXT: draft}))
    rid = receive(deps, message(TEXT))
    d = request_detail(deps, rid)
    reason = d["lines"][0]["reason"]
    assert len(reason) <= MAX_REASON and "\u202e" not in reason and "\x00" not in reason
    assert d["lines"][0]["reason_is_ai"] is True
    assert len(d["suggested_clarification"]) <= MAX_CLARIFICATION
    assert "\x07" not in d["suggested_clarification"]
    assert d["clarification_is_ai"] is True
    assert "\x1b" not in d["subject"]


def _entries(n):
    return [CatalogEntry(f"S{i}", f"item{i} widget", "misc", {"piece": 1}) for i in range(n)]


def test_narrowing_keeps_the_customers_products_and_written_skus():
    catalog = _entries(50) + [
        CatalogEntry("CUP-350", "Becher klar", "Becher", {"piece": 1}),
        CatalogEntry("LID-95", "Deckel", "Deckel", {"piece": 1}),
    ]
    # A message in another language than the catalog shares no words with either product.
    out = narrow_catalog([ThreadMessage("in", "kosot shkufot, ke-tamid")], catalog, limit=5)
    assert "CUP-350" not in {e.sku for e in out}
    out = narrow_catalog(
        [ThreadMessage("in", "kosot shkufot, ke-tamid")], catalog, limit=5, always={"CUP-350"}
    )
    assert "CUP-350" in {e.sku for e in out} and len(out) <= 5
    out = narrow_catalog([ThreadMessage("in", "20 x cup350 please")], catalog, limit=5)
    assert "CUP-350" in {e.sku for e in out}
