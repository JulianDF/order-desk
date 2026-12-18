"""Simulated ERP and channels. Imported only in demo mode."""

from order_desk.connectors.simulated.channels import SimulatedChannel
from order_desk.connectors.simulated.erp import SimulatedErp

__all__ = ["SimulatedChannel", "SimulatedErp"]
