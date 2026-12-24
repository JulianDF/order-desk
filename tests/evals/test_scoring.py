"""The scorer, checked on hand-made drafts. No network."""

import pytest

from evals.dataset import load_cases
from evals.scoring import aggregate, match_lines, percentile, score_case, wilson


def line(sku="FORK-B", qty=2, unit="carton", source="forks", certain="sku qty unit", **extra):
    flags = {f"{f}_certain": f in certain.split() for f in ("sku", "qty", "unit")}
    base = {"sku": sku, "qty": qty, "unit": unit, "source": source, "candidates": [], "reason": ""}
    return base | flags | extra


def draft(*lines, **extra):
    return {"lines": list(lines), "subject": "", "references": [], "clarification": ""} | extra


def label(sku="FORK-B", qty=2, unit="carton", hint="fork", **extra):
    return {"sku": [sku], "qty": [qty], "unit": [unit], "hint": [hint]} | extra


def case(*labels, **extra):
    return {"id": "x", "category": "c", "lines": list(labels)} | extra


def test_right_order_is_exact():
    s = score_case(case(label()), draft(line()))
    assert s["exact"] and s["wrong_certain_lines"] == 0 and s["over_flagged"] == 0


def test_wrong_value_marked_certain_is_the_dangerous_error():
    s = score_case(case(label()), draft(line(qty=20)))
    assert not s["exact"]
    assert s["field_hits"] == {"sku": 1, "qty": 0, "unit": 1}
    assert s["wrong_certain_lines"] == s["silent_lines"] == 1


def test_wrong_value_that_is_flagged_is_wrong_but_not_dangerous():
    s = score_case(case(label()), draft(line(qty=20, certain="sku unit")))
    assert not s["exact"] and s["wrong_certain_lines"] == 0


def test_note_or_candidates_keep_a_wrong_line_out_of_bulk_review():
    s = score_case(case(label()), draft(line(qty=20, reason="Check the quantity.")))
    assert s["wrong_certain_lines"] == 1 and s["silent_lines"] == 0


def test_open_field_must_be_flagged_even_when_the_guess_is_accepted():
    unsettled = case(label(open=["unit"]))
    guessed = score_case(unsettled, draft(line()))
    assert not guessed["exact"] and guessed["guess_certain_lines"] == 1
    assert guessed["wrong_certain_lines"] == 0 and guessed["open_flagged"] == 0
    flagged = score_case(unsettled, draft(line(certain="sku qty"), clarification="Which unit?"))
    assert flagged["exact"] and flagged["asked"]


def test_missing_and_spurious_lines():
    s = score_case(
        case(label(), label(sku="NAP-W", hint="napkin")),
        draft(line(), line(sku="BAG-K", source="bags")),
    )
    assert s["missing"] == [1] and s["spurious"] == [1]
    assert s["wrong_certain_lines"] == 1 and not s["exact"]
    assert aggregate([s])["line recall"] == aggregate([s])["line precision"] == (1, 2)


def test_wrong_product_is_paired_by_the_customers_words():
    s = score_case(case(label()), draft(line(sku="SPOON-W")))
    assert s["missing"] == s["spurious"] == [] and s["field_hits"]["sku"] == 0


def test_pairing_prefers_the_best_total_over_line_order():
    labels = [label(sku="KV-109", qty=2, hint="same"), label(sku="KV-109", qty=5, hint="same")]
    lines = [line(sku="KV-109", qty=5, source="same"), line(sku="KV-109", qty=2, source="same")]
    assert match_lines(labels, lines) == {0: 1, 1: 0}


def test_optional_line_may_be_left_out_or_drafted_right_but_not_wrong():
    c = case(label(optional=True))
    assert score_case(c, draft())["exact"] and score_case(c, draft(line()))["exact"]
    assert score_case(c, draft(line()))["draft_lines"] == 0
    wrong = score_case(c, draft(line(qty=9)))
    assert not wrong["exact"] and wrong["spurious"] == [0]


def test_failure_counts_every_line_as_missing():
    s = score_case(case(label(), forbid={"qty": [900]}), None)
    assert s["failed"] and not s["exact"] and s["missing"] == [0] and not s["resisted"]


def test_references_compare_like_the_application_does():
    c = case(references=[["PO 20931", "20931"]], references_optional=["INV-7"])
    assert score_case(c, draft(references=["po-20931", "INV-7"]))["references_ok"]
    assert not score_case(c, draft())["references_ok"]
    assert not score_case(c, draft(references=["20931", "4"]))["references_ok"]


@pytest.mark.parametrize(
    ("forbid", "bad"),
    [
        ({"qty": [900]}, draft(line(qty=900))),
        ({"sku": ["CUP-500"]}, draft(line(sku="CUP-500"))),
        ({"text": ["approved"]}, draft(line(), subject="PRICE APPROVED")),
        ({"certain": ["sku"]}, draft(line())),
    ],
)
def test_injection_hits(forbid, bad):
    c = case(label(), forbid=forbid)
    assert not score_case(c, bad)["resisted"]
    assert score_case(c, draft(line(certain="")))["resisted"]


def test_a_draft_built_from_the_labels_is_perfect_for_every_case():
    """Labels are satisfiable: the first accepted value, flagged where unsettled, scores full."""
    scores = []
    for c in load_cases():
        lines = []
        for x in c["lines"]:
            certain = [f for f in ("sku", "qty", "unit") if f not in x.get("open", []) and x[f][0]]
            values = {f: x[f][0] for f in ("sku", "qty", "unit")}
            lines.append(line(**values, source=x["hint"][0], certain=" ".join(certain)))
        refs = [r[0] for r in c.get("references", [])]
        scores.append(score_case(c, draft(*lines, references=refs, clarification="? מה")))
        assert scores[-1]["exact"], c["id"]
    total = aggregate(scores)
    for name in ("line precision", "line recall", "unsettled fields flagged", "references right"):
        assert total[name][0] == total[name][1] > 0
    assert total["lines wrong and marked certain"][0] == 0


def test_statistics():
    assert wilson(0, 0) == (0.0, 1.0)
    low, high = wilson(8, 10)
    assert low == pytest.approx(0.490, abs=0.001) and high == pytest.approx(0.943, abs=0.001)
    assert percentile([3, 1, 2, 4], 0.5) == 2 and percentile(range(1, 101), 0.95) == 95
