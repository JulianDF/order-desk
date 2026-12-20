"""A recorded extractor for demo mode: it returns the sample drafts instead of calling a model.

It recognises a thread by the text of a sample customer message. When the sample reply
to the clarification is also in the thread, the sample line updates are applied, as a model
reading the reply would. References are read from the message text, and the clarification
question is written from what is still uncertain, so duplicate detection and the question
come out of the same code paths a model's answer goes through. References are found with the
same scan the duplicate rule runs on every message (`rules.references`).
"""

import copy
from typing import Any

from order_desk.extraction.base import (
    CatalogEntry,
    Draft,
    DraftLine,
    ExtractionError,
    ExtractionInput,
)
from order_desk.rules.references import find_references, reference_key


def _join(words: list[str]) -> str:
    return words[0] if len(words) == 1 else ", ".join(words[:-1]) + " or " + words[-1]


def _question(line: DraftLine, catalog: dict[str, CatalogEntry]) -> str:
    entry = catalog.get(line.sku or "")
    words = line.source or (entry.name if entry else "this item")
    if line.sku is None and not line.candidates:
        return f'We could not find "{words}" in our catalog. Could you describe it another way?'
    parts = []
    if not line.sku_certain and line.candidates:
        names = [catalog[s].name for s in line.candidates if s in catalog]
        parts.append(f'By "{words}", do you mean {_join(names)}?')
    if line.qty is None or not line.qty_certain:
        unit = f"{line.unit}s" if line.unit and not line.unit.endswith("s") else "units"
        parts.append(f'How many {unit} of "{words}" would you like?')
    if not line.unit_certain and entry is not None:
        parts.append(f'Should "{words}" be ordered by the {_join(list(entry.units))}?')
    return " ".join(parts)


class RecordedExtractor:
    name = "recorded"

    def __init__(self, requests: list[dict[str, Any]]) -> None:
        self._by_text = {r["messages"][0]["text"]: r for r in requests}

    def draft(self, data: ExtractionInput) -> Draft:
        inbound = [m.text for m in data.messages if m.direction == "in"]
        recorded = next((self._by_text[t] for t in inbound if t in self._by_text), None)
        if recorded is None:
            raise ExtractionError("no recorded draft matches this message")
        lines = copy.deepcopy(recorded["lines"])
        reply = recorded.get("clarification")
        if reply and reply["text"] in inbound:
            for update in reply["updates"]:
                target = next(x for x in lines if x["id"] == update["id"])
                target.update({k: v for k, v in update.items() if k != "id"})
                if target.get("sku_confirmed"):
                    target["candidates"] = []  # the customer's answer settled the product
        index = {x["id"]: i for i, x in enumerate(lines)}
        drafted = [
            DraftLine(
                source=x["source"],
                sku=x["sku"],
                candidates=list(x["candidates"]),
                qty=x["qty"],
                unit=x["unit"],
                sku_certain=x["sku_confirmed"],
                qty_certain=x["qty_confirmed"],
                unit_certain=x["unit_confirmed"],
                for_line=index.get(x["for_line"]) if x["for_line"] else None,
                reason=x["reason"],
            )
            for x in lines
        ]
        catalog = {e.sku: e for e in data.catalog}
        questions = [q for q in (_question(x, catalog) for x in drafted) if q]
        own = reference_key(data.request_id)
        references = sorted({ref for text in inbound for ref in find_references(text)})
        return Draft(
            lines=drafted,
            subject=recorded["subject"],
            references=[r for r in references if reference_key(r) != own],
            clarification=("Hello. " + " ".join(questions)) if questions else "",
        )
