"""Interface of the extraction step: a model reads the customer's messages and proposes a draft.

The model picks products, units and quantities and says what is unclear. It never sets a
price, a stock figure or an approval; the result types have no field for them.
"""

from dataclasses import dataclass, field
from typing import Protocol


class ExtractionError(Exception):
    """The model call failed or returned something unusable."""


@dataclass
class CatalogEntry:
    """What the model is shown about a product."""

    sku: str
    name: str
    category: str
    units: dict[str, int]
    fits: tuple[str, ...] = ()


@dataclass
class ThreadMessage:
    direction: str  # "in" from the customer, "out" from the order desk
    text: str
    channel: str = ""
    subject: str = ""
    sender: str = ""  # phone number or email address of an inbound message; not sent to the model
    # True for an inbound message from an address that is neither this request's sender nor
    # a known contact of its customer (for example one copied in by linking a duplicate). The
    # model is told to take no order lines or changes from such a message.
    sender_differs: bool = False


@dataclass
class ExtractionInput:
    request_id: str
    messages: list[ThreadMessage]
    catalog: list[CatalogEntry]
    customer_name: str = ""  # empty when the sender is not recognised


@dataclass
class DraftLine:
    source: str  # the customer's own words for this line
    sku: str | None = None  # None when nothing in the catalog matches
    candidates: list[str] = field(default_factory=list)  # when more than one product fits
    qty: int | None = None  # None when the message gives no quantity
    unit: str | None = None  # None when the message gives no unit
    sku_certain: bool = False
    qty_certain: bool = False
    unit_certain: bool = False
    for_line: int | None = None  # index of the line this one is an accessory of
    reason: str = ""  # short explanation for the clerk


@dataclass
class Draft:
    lines: list[DraftLine]
    subject: str = ""  # short title for the queue
    references: list[str] = field(default_factory=list)  # order or request references quoted
    clarification: str = ""  # suggested question to the customer, empty when nothing is unclear


class Extractor(Protocol):
    name: str

    def draft(self, data: ExtractionInput) -> Draft:
        """Raises ExtractionError."""
