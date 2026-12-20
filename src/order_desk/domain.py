"""Domain types shared by the rules engine, the connectors and the extraction step.

These are plain data. They hold no database or HTTP code. Money is Decimal. Stock and
unit sizes are whole numbers of the base unit.
"""

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal

BASE_UNIT = "piece"


@dataclass
class Product:
    """A catalog item as read from the ERP."""

    sku: str
    name: str
    category: str = ""
    # Selling unit name -> number of base units it contains. Always includes BASE_UNIT: 1.
    units: dict[str, int] = field(default_factory=lambda: {BASE_UNIT: 1})
    stock: int = 0  # available base units
    list_price: Decimal = Decimal("0")  # per base unit, before any customer price
    # SKUs approved to be ordered as an accessory of this product (for example a lid for a cup).
    fits: tuple[str, ...] = ()
    # SKUs on the approved substitute list for this product.
    substitutes: tuple[str, ...] = ()


@dataclass
class Customer:
    """A customer account as read from the ERP."""

    id: str
    name: str
    contact: str = ""
    phones: tuple[str, ...] = ()  # used to recognise the sender of a message
    emails: tuple[str, ...] = ()
    delivery: str = ""  # free text, display only


@dataclass
class Line:
    """One draft order line. The model proposes it, the clerk confirms it."""

    id: str
    sku: str | None = None
    qty: int | float | None = None  # in `unit`; None means the message gave no quantity
    unit: str | None = None
    sku_confirmed: bool = True
    unit_confirmed: bool = True
    qty_confirmed: bool = True
    reviewed: bool = False
    source: str = ""  # the customer's own words for this line
    reason: str = ""  # the model's explanation, never a blocking reason
    candidates: tuple[str, ...] = ()  # SKUs to choose from when the product is unclear
    for_line: str | None = None  # id of the line this one must fit (accessory)
    substituted_from: str | None = None  # original SKU when a substitute was accepted
    # What the clerk decided on this line, kept when the AI re-drafts: "product" (the clerk
    # picked the product), "added" (the clerk added the line), "unlinked" (the clerk took an
    # accessory line off its parent).
    clerk_choices: tuple[str, ...] = ()


@dataclass
class Order:
    """The rule-relevant state of one request and its draft order."""

    id: str
    customer_id: str | None = None
    status: str = "open"  # open, waiting, held, error, submitted, linked
    lines: list[Line] = field(default_factory=list)
    duplicate_of: str | None = None
    duplicate_resolved: bool = False
    awaiting_reply: bool = False
    approved: bool = False
    stock_checked_at: datetime | None = None  # when stock and prices were last read from the ERP
    erp_order_number: str | None = None


@dataclass
class InboundMessage:
    """A customer message as delivered by a channel connector."""

    channel: str  # "whatsapp", "email" or "web"
    external_id: str  # the provider's message id; used to ignore redeliveries
    sender: str  # phone number or email address
    text: str
    received_at: datetime
    sender_name: str = ""
    subject: str = ""
    thread: str = ""  # provider thread key; replies are sent back on it
    # Whether the channel vouches for the sender. An email says no unless the relay reports
    # that it passed DMARC for its From address (see the mailbox connector); then the
    # matching customer is only a suggestion that the clerk confirms.
    sender_verified: bool = True


@dataclass
class ErpOrderLine:
    sku: str
    qty: int  # in `unit`
    unit: str
    base_qty: int  # qty converted to base units
    unit_price: Decimal  # customer price per base unit
    amount: Decimal  # base_qty * unit_price, rounded to 2 decimals


@dataclass
class ErpOrderRequest:
    """What the order desk asks the ERP to create."""

    reference: str  # unique order desk reference; the ERP stores it so the order can be found again
    customer_id: str
    lines: list[ErpOrderLine]
    total: Decimal
    note: str = ""


@dataclass
class ErpOrder:
    """An order that exists in the ERP."""

    number: str  # the ERP's own order number
    reference: str  # the order desk reference stored on it
    # The order total as the ERP holds it, before tax, when the ERP reports one. The order
    # desk compares it with the approved total: an ERP may apply its own discounts.
    total: Decimal | None = None
