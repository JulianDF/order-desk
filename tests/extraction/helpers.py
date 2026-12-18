from order_desk.extraction.base import CatalogEntry, ExtractionInput, ThreadMessage

CATALOG = [
    CatalogEntry("BOX-1", "Cardboard box small", "boxes", {"piece": 1, "pack": 10}, ("TAPE-1",)),
    CatalogEntry("BOX-2", "Cardboard box large", "boxes", {"piece": 1, "carton": 50}),
    CatalogEntry("TAPE-1", "Packing tape clear", "tape", {"piece": 1, "roll": 6}),
    CatalogEntry("PEN-1", "Ballpoint pen blue", "office", {"piece": 1, "box": 12}),
]


def make_input(text: str = "Hi, 3 packs of the small boxes please") -> ExtractionInput:
    return ExtractionInput(
        request_id="R-1",
        messages=[ThreadMessage("in", text, channel="email", subject="Order")],
        catalog=list(CATALOG),
        customer_name="Acme Ltd",
    )


def good_answer() -> dict:
    return {
        "subject": "Small boxes",
        "references": ["4471"],
        "clarification": "",
        "lines": [
            {
                "source": "3 packs of the small boxes",
                "sku": "BOX-1",
                "candidates": [],
                "qty": 3,
                "unit": "pack",
                "sku_certain": True,
                "qty_certain": True,
                "unit_certain": True,
                "for_line": None,
                "reason": "",
            }
        ],
    }
