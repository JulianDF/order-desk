"""The labelled set is well formed and consistent with the catalog and the prompt's rules."""

import json
from collections import Counter

import pytest

from evals.dataset import ROOT, load_cases, load_catalog, to_input
from evals.scoring import FIELDS

CATALOG = {e.sku: e for e in load_catalog()}
CASES = load_cases()
UNITS = {u for e in CATALOG.values() for u in e.units}


def test_ids_are_unique_and_categories_are_covered():
    assert len({c["id"] for c in CASES}) == len(CASES) >= 40
    assert min(Counter(c["category"] for c in CASES).values()) >= 4


@pytest.mark.parametrize("case", CASES, ids=lambda c: c["id"])
def test_labels_are_valid(case):
    thread = " ".join(m["text"] for m in case["messages"]).lower()
    for line in case["lines"]:
        skus = [s for s in line["sku"] if s]
        assert all(s in CATALOG for s in skus)
        allowed = {u for s in skus for u in CATALOG[s].units} or UNITS
        assert all(u is None or u in allowed for u in line["unit"])
        assert all(q is None or (type(q) is int and q > 0) for q in line["qty"])
        assert any(h.lower() in thread for h in line["hint"])
        open_, free = line.get("open", []), line.get("free", [])
        assert set(open_) | set(free) <= set(FIELDS) and not set(open_) & set(free)
        for f in FIELDS:
            if f in open_ or f in free:
                continue
            assert len(line[f]) == 1 and line[f][0] is not None, "a stated field has one answer"
        if free or line.get("optional") or any(len(line[f]) > 1 for f in FIELDS):
            assert line.get("why"), "more than one accepted answer needs a reason"


def test_cases_do_not_repeat_the_demo_requests():
    demo = json.loads((ROOT.parent / "demo" / "requests.json").read_text(encoding="utf-8"))
    texts = {m["text"].strip().lower() for r in demo for m in r["messages"]}
    assert not texts & {m["text"].strip().lower() for c in CASES for m in c["messages"]}


def test_input_matches_what_the_application_sends():
    case = next(c for c in CASES if c["id"] == "thread-05")
    data = to_input(case, load_catalog())
    assert [m.sender_differs for m in data.messages] == [False, True]
    assert len(data.catalog) == len(CATALOG)
