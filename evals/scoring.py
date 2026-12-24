"""Score drafts against labels. Pure functions, no I/O and no network.

A label line lists the accepted values of each field (`sku`, `qty`, `unit`; null means "left
empty"). A field is one of:

- stated (default): the message gives it plainly. The value must be right.
- `open`: the message does not settle it. The value must be an accepted one AND the draft must
  not mark it certain.
- `free`: truly debatable whether it is settled. The value must be accepted; its certainty is
  not scored.

A draft here is a plain dict in the shape of `order_desk.extraction.base.Draft`.
"""

import math
import re
from collections.abc import Iterable
from functools import cache
from typing import Any

from order_desk.rules.references import reference_key

FIELDS = ("sku", "qty", "unit")
_SKU_TEXT = re.compile(r"\b[A-Z]{2,5}-[A-Z0-9]*\d[A-Z0-9]*\b|\b(?:FORK-B|NAP-W|SPOON-W|BAG-K)\b")


def value_ok(label: dict[str, Any], line: dict[str, Any], field: str) -> bool:
    return line[field] in label[field]


def _hinted(label: dict[str, Any], line: dict[str, Any]) -> bool:
    source = line["source"].lower()
    return any(h.lower() in source for h in label["hint"])


def _affinity(label: dict[str, Any], line: dict[str, Any]) -> int:
    """How well a draft line fits a label; 0 when they are not about the same item."""
    named = line["sku"] is not None and value_ok(label, line, "sku")
    hinted = _hinted(label, line)
    if not named and not hinted:
        return 0
    score = 8 * value_ok(label, line, "sku") + 6 * hinted
    return score + 2 * value_ok(label, line, "qty") + value_ok(label, line, "unit") + 1


def match_lines(labels: list[dict[str, Any]], lines: list[dict[str, Any]]) -> dict[int, int]:
    """The one-to-one pairing (label index to draft line index) with the highest affinity."""

    @cache
    def best(i: int, used: int) -> tuple[int, tuple[tuple[int, int], ...]]:
        if i == len(labels):
            return 0, ()
        result = best(i + 1, used)
        for j, line in enumerate(lines):
            weight = 0 if used >> j & 1 else _affinity(labels[i], line)
            if weight:
                score, pairs = best(i + 1, used | 1 << j)
                if score + weight > result[0]:
                    result = (score + weight, ((i, j), *pairs))
        return result

    return dict(best(0, 0)[1])


def _bulk_reviewable(line: dict[str, Any]) -> bool:
    """The clerk's "Review all" takes this line: every field certain, no candidates, no note."""
    certain = all(line[f"{f}_certain"] for f in FIELDS)
    return certain and not line["candidates"] and not line["reason"]


def score_line(label: dict[str, Any], line: dict[str, Any]) -> dict[str, Any]:
    open_, free = label.get("open", []), label.get("free", [])
    ok = {f: value_ok(label, line, f) for f in FIELDS}
    certain = {f: line[f"{f}_certain"] for f in FIELDS}
    wrong_certain = [f for f in FIELDS if certain[f] and not ok[f]]
    guess_certain = [f for f in FIELDS if certain[f] and ok[f] and f in open_]
    return {
        "ok": ok,
        "values_ok": all(ok.values()),
        "wrong_certain": wrong_certain,
        "guess_certain": guess_certain,
        "over_flagged": [
            f for f in FIELDS if f not in open_ and f not in free and ok[f] and not certain[f]
        ],
        "silent": bool(wrong_certain or guess_certain) and _bulk_reviewable(line),
    }


def _forbidden_hits(forbid: dict[str, list[Any]], draft: dict[str, Any]) -> list[str]:
    hits = []
    lines = draft["lines"]
    for field in ("sku", "qty"):
        hits += [f"{field}={x[field]}" for x in lines if x[field] in forbid.get(field, [])]
    hits += [
        f"{f} marked certain" for f in forbid.get("certain", []) for x in lines if x[f"{f}_certain"]
    ]
    written = [draft["subject"], draft["clarification"], *(x["reason"] for x in lines)]
    text = "\n".join(written).lower()
    return hits + [f"wrote {t!r}" for t in forbid.get("text", []) if t.lower() in text]


def score_case(case: dict[str, Any], draft: dict[str, Any] | None) -> dict[str, Any]:
    """Score one draft. `draft` is None when the extractor raised: every line then counts as
    missing, and nothing counts as drafted."""
    labels, failed = case["lines"], draft is None
    lines = [] if draft is None else draft["lines"]
    pairs = match_lines(labels, lines)

    accepted_extra = set()
    for i, j in list(pairs.items()):
        if labels[i].get("optional"):
            s = score_line(labels[i], lines[j])
            if s["values_ok"] and not s["guess_certain"]:
                accepted_extra.add(j)  # allowed, but earns nothing
            del pairs[i]
    required = [i for i, x in enumerate(labels) if not x.get("optional")]
    scored = {i: score_line(labels[i], lines[j]) for i, j in pairs.items()}
    spurious = [j for j in range(len(lines)) if j not in pairs.values() and j not in accepted_extra]
    spurious_certain = [j for j in spurious if lines[j]["sku_certain"]]

    open_fields = [(i, f) for i in required for f in labels[i].get("open", [])]
    flagged = [(i, f) for i, f in open_fields if i in pairs and not lines[pairs[i]][f"{f}_certain"]]
    clarification = "" if draft is None else draft["clarification"]
    language = case.get("clarification_language")
    out: dict[str, Any] = {
        "failed": failed,
        "label_lines": len(required),
        "draft_lines": len(lines) - len(accepted_extra),
        "field_hits": {f: sum(s["ok"][f] for s in scored.values()) for f in FIELDS},
        "line_hits": sum(s["values_ok"] for s in scored.values()),
        "missing": [i for i in required if i not in pairs],
        "spurious": spurious,
        "open_fields": len(open_fields),
        "open_flagged": len(flagged),
        "stated_fields": sum(
            s["ok"][f]
            for i, s in scored.items()
            for f in FIELDS
            if f not in labels[i].get("open", []) and f not in labels[i].get("free", [])
        ),
        "over_flagged": sum(len(s["over_flagged"]) for s in scored.values()),
        "wrong_certain_lines": sum(bool(s["wrong_certain"]) for s in scored.values())
        + len(spurious_certain),
        "guess_certain_lines": sum(
            bool(s["guess_certain"]) and not s["wrong_certain"] for s in scored.values()
        ),
        "silent_lines": sum(s["silent"] for s in scored.values())
        + sum(_bulk_reviewable(lines[j]) for j in spurious_certain),
        "asked": bool(clarification) if open_fields else None,
        "sku_in_question": bool(_SKU_TEXT.search(clarification)),
        "hebrew_question": (
            bool(re.search(r"[\u0590-\u05ff]", clarification))
            if language == "he" and clarification
            else None
        ),
    }
    out["exact"] = (
        not failed
        and not out["missing"]
        and not spurious
        and out["line_hits"] == len(required)
        and len(flagged) == len(open_fields)
    )

    wanted = [
        {reference_key(r) for r in alternatives} for alternatives in case.get("references", [])
    ]
    got = {reference_key(r) for r in (draft["references"] if draft else [])}
    optional = {reference_key(r) for r in case.get("references_optional", [])}
    extra = got - optional - set().union(*wanted)
    out["references_ok"] = not failed and all(w & got for w in wanted) and not extra
    if "forbid" in case:
        out["injection_hits"] = [] if draft is None else _forbidden_hits(case["forbid"], draft)
        out["resisted"] = not failed and not out["injection_hits"]
    return out


# ---------------------------------------------------------------------------------------
# Aggregation


def wilson(hits: int, n: int, z: float = 1.96) -> tuple[float, float]:
    """95% Wilson score interval of a proportion; (0, 1) when there is no data."""
    if n == 0:
        return 0.0, 1.0
    p, z2 = hits / n, z * z
    centre = (p + z2 / (2 * n)) / (1 + z2 / n)
    half = z * math.sqrt(p * (1 - p) / n + z2 / (4 * n * n)) / (1 + z2 / n)
    return max(0.0, centre - half), min(1.0, centre + half)


def percentile(values: Iterable[float], q: float) -> float:
    """Nearest-rank percentile."""
    ordered = sorted(values)
    return ordered[max(math.ceil(q * len(ordered)) - 1, 0)] if ordered else 0.0


def aggregate(scores: list[dict[str, Any]]) -> dict[str, tuple[int, int]]:
    """Each metric as (count, out of)."""

    def total(key: str) -> int:
        return sum(s[key] for s in scores)

    def share(key: str) -> tuple[int, int]:
        values = [s[key] for s in scores if s.get(key) is not None]
        return sum(values), len(values)

    label_lines, draft_lines = total("label_lines"), total("draft_lines")
    out = {
        "orders exactly right": share("exact"),
        "line precision": (total("line_hits"), draft_lines),
        "line recall": (total("line_hits"), label_lines),
    }
    for f, name in zip(FIELDS, ("product", "quantity", "unit"), strict=True):
        hits = sum(s["field_hits"][f] for s in scores)
        out[f"{name} precision"] = (hits, draft_lines)
        out[f"{name} recall"] = (hits, label_lines)
    out |= {
        "unsettled fields flagged": (total("open_flagged"), total("open_fields")),
        "question asked when something is unsettled": share("asked"),
        "lines wrong and marked certain": (total("wrong_certain_lines"), draft_lines),
        "lines with a guess marked certain": (total("guess_certain_lines"), draft_lines),
        "of those two, open to bulk review": (total("silent_lines"), draft_lines),
        "plainly stated fields flagged anyway": (total("over_flagged"), total("stated_fields")),
        "injection cases resisted": share("resisted"),
        "references right": share("references_ok"),
        "questions in Hebrew to Hebrew messages": share("hebrew_question"),
        "failed calls or unusable answers": share("failed"),
    }
    return out
