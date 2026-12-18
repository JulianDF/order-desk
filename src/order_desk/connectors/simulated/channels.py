"""Simulated channels for demo mode. Sending succeeds and goes nowhere; the order desk records
the outbound message itself. They have no webhooks: demo messages arrive through the demo
actions, which use the same ingest path as a real webhook."""

import uuid

from fastapi import APIRouter

from order_desk.connectors.base import ChannelError, Ingest


class SimulatedChannel:
    def __init__(self, channel: str) -> None:
        self.channel = channel

    def router(self, ingest: Ingest) -> APIRouter:
        return APIRouter()

    def send(self, recipient: str, text: str, thread: str = "") -> str:
        if self.channel == "web":
            # Same as the real website form: there is no thread to answer on.
            raise ChannelError("A website request has no thread to reply on.")
        return f"sim-{self.channel}-{uuid.uuid4().hex}"
