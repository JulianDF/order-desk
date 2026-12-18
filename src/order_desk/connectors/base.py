"""Interfaces every connector implements. One module per target system lives beside this file.

Connectors are synchronous and use httpx. Credentials come from Settings and may be empty.
"""

from collections.abc import Callable
from decimal import Decimal
from typing import Protocol

from fastapi import APIRouter

from order_desk.domain import Customer, ErpOrder, ErpOrderRequest, InboundMessage, Product


class ConnectorError(Exception):
    """Base class for connector failures."""


class ErpUnavailable(ConnectorError):
    """The ERP could not be reached or did not answer (network error, timeout, 5xx).

    After this error it is unknown whether a create call took effect. The caller must
    call find_order(reference) before any retry.
    """


class ErpRejected(ConnectorError):
    """The ERP answered and refused the request (validation error, 4xx). Nothing was created."""


class ChannelError(ConnectorError):
    """A message could not be sent on a channel."""


class ErpConnector(Protocol):
    name: str

    def list_products(self) -> list[Product]:
        """Catalog with unit sizes, list price and current stock."""

    def get_stock(self, skus: list[str]) -> dict[str, int]:
        """Current available stock in base units for the given SKUs."""

    def list_customers(self) -> list[Customer]: ...

    def get_prices(self, customer_id: str, skus: list[str]) -> dict[str, Decimal]:
        """The customer's price per base unit for each SKU. Prices always come from here."""

    def find_order(self, reference: str) -> ErpOrder | None:
        """The order carrying this order desk reference, if the ERP has one."""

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
