"""Priority ERP connector (OData REST API)."""

from order_desk.connectors.priority.client import PriorityClient
from order_desk.connectors.priority.connector import PriorityConnector

__all__ = ["PriorityClient", "PriorityConnector"]
