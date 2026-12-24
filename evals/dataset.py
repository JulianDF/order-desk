"""Load the labelled cases and turn them into the input the application gives its extractor."""

import json
from pathlib import Path
from typing import Any

from order_desk.extraction.base import CatalogEntry, ExtractionInput, ThreadMessage
from order_desk.extraction.core import narrow_catalog

ROOT = Path(__file__).resolve().parent
CASES_FILE = ROOT / "cases.json"
CATALOG_FILE = ROOT.parent / "demo" / "catalog.json"


def load_cases(path: Path = CASES_FILE) -> list[dict[str, Any]]:
    return json.loads(path.read_text(encoding="utf-8"))


def load_catalog(path: Path = CATALOG_FILE) -> list[CatalogEntry]:
    """The demo catalog as `service.drafting` reads it from the database: ordered by SKU."""
    products = json.loads(path.read_text(encoding="utf-8"))
    entries = [
        CatalogEntry(p["sku"], p["name"], p["category"], dict(p["units"]), tuple(p["fits"]))
        for p in products
    ]
    return sorted(entries, key=lambda e: e.sku)


def to_input(case: dict[str, Any], catalog: list[CatalogEntry]) -> ExtractionInput:
    messages = [
        ThreadMessage(
            direction=m["direction"],
            text=m["text"],
            channel=m["channel"],
            subject=m.get("subject", ""),
            sender_differs=m.get("sender_differs", False),
        )
        for m in case["messages"]
    ]
    return ExtractionInput(
        request_id=case["id"], messages=messages, catalog=narrow_catalog(messages, catalog)
    )
