"""Interfaces every connector implements. One module per target system lives beside this file.

Connectors are synchronous and use httpx. Credentials come from Settings and may be empty.
"""

from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Protocol

from fastapi import APIRouter

from order_desk.domain import Customer, ErpOrder, ErpOrderRequest, InboundMessage, Product


@dataclass
class FoundLine:
    """One line of an order as the ERP holds it, in base units."""

    sku: str
    base_qty: Decimal


@dataclass
class FoundOrder(ErpOrder):
    """An order `find_order` found, with its lines when the ERP reports them.

    An order found by reference may be one a lost create call made, or the partial
    leftover of a rejected one, so the order desk compares it with what it sent before it
    adopts it. `lines` None means the connector cannot read lines; then only the total is
    compared.
    """

    lines: list[FoundLine] | None = None


class ConnectorError(Exception):
    """Base class for connector failures."""


class ErpUnavailable(ConnectorError):
    """The ERP could not be reached or did not answer (network error, timeout, 5xx).

    After this error it is unknown whether a create call took effect. The caller must
    call find_order(reference) before any retry.
    """


class ErpRejected(ConnectorError):
    """The ERP answered and refused the request (validation error, 4xx). Nothing was created."""


class ErpAmbiguous(ConnectorError):
    """The ERP holds more than one live order carrying the same reference. Nothing may be
    adopted or created until a person has looked at them in the ERP."""

    def __init__(self, reference: str, numbers: list[str]) -> None:
        self.reference = reference
        self.numbers = numbers
        listed = ", ".join(numbers)
        super().__init__(f"The ERP holds {len(numbers)} orders for {reference}: {listed}")


class ChannelError(ConnectorError):
    """A message could not be sent on a channel."""


class ChannelOutcomeUnknown(ChannelError):
    """The send was attempted but no clear answer came: the message may have been delivered.
    Sending again may give the customer a second copy."""

    delivery_unknown = True


class ErpConnector(Protocol):
    name: str
    # Optional attribute `order_stock_lag` (a timedelta): how long an order created through
    # the API can be missing from the stock figures this connector reports, as in an ERP that
    # lowers stock only when the goods are issued. The order desk subtracts its own orders of
    # that period (see erp_sync.own_recent_quantities). Missing or zero: creating an order
    # lowers the stock at once.

    def list_products(self) -> list[Product]:
        """Catalog with unit sizes, list price and current stock."""

    def get_stock(self, skus: list[str]) -> dict[str, int]:
        """Current available stock in base units for the given SKUs."""

    def list_customers(self) -> list[Customer]: ...

    def get_prices(self, customer_id: str, skus: list[str]) -> dict[str, Decimal]:
        """The customer's price per base unit for each SKU. Prices always come from here."""

    def find_order(self, reference: str) -> ErpOrder | None:
        """The live order carrying this order desk reference, if the ERP has one. Return a
        FoundOrder with its lines where the ERP can report them. Raises ErpAmbiguous when
        more than one live order carries the reference."""

    def create_order(self, order: ErpOrderRequest) -> ErpOrder:
        """Create a sales order. Raises ErpUnavailable or ErpRejected."""


# Called by a channel connector for each verified inbound message.
Ingest = Callable[[InboundMessage], None]


class ChannelConnector(Protocol):
    channel: str  # "whatsapp", "email" or "web"

    def router(self, ingest: Ingest) -> APIRouter:
        """Webhook routes, mounted under /webhooks/<channel>. Each route verifies the
        provider's signature on the raw body before calling ingest, and answers 401/403
        without calling it when verification fails."""

    def send(self, recipient: str, text: str, thread: str = "") -> str:
        """Send a text message to the customer. Returns the provider's message id.
        Raises ChannelError."""
