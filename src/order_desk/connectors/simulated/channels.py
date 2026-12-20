"""Simulated channels for demo mode. Sending succeeds and goes nowhere; the order desk records
the outbound message itself. They have no webhooks: demo messages arrive through the demo
actions, which use the same ingest path as a real webhook."""

import uuid

from fastapi import APIRouter

from order_desk.connectors.base import ChannelError, Ingest


class SimulatedChannel:
    def __init__(self, channel: str) -> None:
        self.channel = channel
        # WhatsApp in demo mode acts as if a confirmation template were configured.
        self.confirmation_template = "order_confirmation" if channel == "whatsapp" else ""

    def router(self, ingest: Ingest) -> APIRouter:
        return APIRouter()

    def send(self, recipient: str, text: str, thread: str = "") -> str:
        if self.channel == "web":
            # Same as the real website form: there is no thread to answer on.
            raise ChannelError("A website request has no thread to reply on.")
        return f"sim-{self.channel}-{uuid.uuid4().hex}"

    def send_order_number(self, recipient: str, order_number: str) -> str:
        """The simulated counterpart of a WhatsApp template message, which the order desk
        uses for a confirmation more than 24 hours after the customer's last message."""
        if self.channel != "whatsapp":
            raise ChannelError("Only WhatsApp sends template messages.")
        return f"sim-{self.channel}-{uuid.uuid4().hex}"
