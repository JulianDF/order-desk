"""Demo mode: simulated connectors loaded with the sample data in `demo/`.

Imported only when no model, ERP or channel is configured. The sample requests go through
the same ingest and draft path as real messages; only their sample ids are kept.
"""

import json
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from order_desk.connectors.simulated import SimulatedChannel, SimulatedErp
from order_desk.db import Base, create_tables
from order_desk.domain import InboundMessage
from order_desk.extraction.recorded import RecordedExtractor
from order_desk.service import drafting, erp_sync, intake
from order_desk.service.context import get_row
from order_desk.service.deps import Blocked, Deps, NotFound
from order_desk.store import repo
from order_desk.store.tables import MessageRow, RequestRow

ARRIVALS_COUNTER = "demo_arrivals"
CHANNELS = ("whatsapp", "email", "web")


def find_demo_dir() -> Path:
    """`demo/` in a source checkout, or in the working directory (the Docker image)."""
    candidates = [Path(__file__).resolve().parents[3] / "demo", Path.cwd() / "demo"]
    for path in candidates:
        if (path / "requests.json").is_file():
            return path
    raise FileNotFoundError("Demo data folder not found (looked for demo/requests.json)")


@dataclass
class DemoData:
    catalog: list[dict[str, Any]]
    customers: list[dict[str, Any]]
    requests: list[dict[str, Any]]

    @classmethod
    def load(cls, folder: Path) -> "DemoData":
        def read(name: str):
            return json.loads((folder / name).read_text(encoding="utf-8"))

        return cls(read("catalog.json"), read("customers.json"), read("requests.json"))

    @property
    def prefix(self) -> str:
        """The prefix the sample request ids share, such as "R-" in "R-1028": the ids of
        new demo requests continue it."""
        prefixes = {re.sub(r"\d+$", "", r["id"]) for r in self.requests}
        if len(prefixes) != 1:
            raise ValueError("The sample request ids in demo/requests.json need one prefix")
        return prefixes.pop()

    def request(self, request_id: str) -> dict[str, Any] | None:
        return next((r for r in self.requests if r["id"] == request_id), None)


class Demo:
    """Connectors and actions of demo mode."""

    def __init__(self, session_factory: sessionmaker[Session], data: DemoData) -> None:
        self.data = data
        self.erp = SimulatedErp(session_factory)
        self.channels = {c: SimulatedChannel(c) for c in CHANNELS}
        self.extractor = RecordedExtractor(data.requests)

    # -- seeding ---------------------------------------------------------------------------

    def seed_if_empty(self, deps: Deps) -> None:
        self.erp.create_tables(deps.engine)
        with deps.session() as session:
            if session.scalars(select(RequestRow.id)).first() is not None:
                return
        self.seed(deps)

    def seed(self, deps: Deps) -> None:
        self.erp.seed(self.data.catalog, self.data.customers)
        erp_sync.sync_catalog(deps)
        day = _demo_day(deps.clock(), [r["time"] for r in self.data.requests])
        for raw in self.data.requests:  # newest first, as in the sample data
            first = raw["messages"][0]
            result = intake.ingest(
                deps,
                InboundMessage(
                    channel=raw["channel"],
                    external_id=f"demo-{raw['id']}",
                    sender=raw["sender"],
                    text=first["text"],
                    received_at=_at(day, raw["time"]),
                    subject=raw["subject"] if raw["channel"] == "email" else "",
                    thread=raw["sender"] if raw["channel"] == "whatsapp" else f"demo-{raw['id']}",
                ),
                request_id=raw["id"],
            )
            drafting.draft(deps, result.request_id)
            if raw["stale"]:
                self._age_stock(deps, raw["id"])
            if raw["fail_once"]:
                self.erp.fail_once(raw["id"])
        with deps.session() as session:
            highest = max(int(r["id"].removeprefix(self.data.prefix)) for r in self.data.requests)
            repo.raise_counter(session, intake.REQUEST_COUNTER, highest + 1)
            repo.add_event(session, deps.clock(), "Order desk ready.")
            session.commit()

    def _age_stock(self, deps: Deps, request_id: str) -> None:
        with deps.session() as session:
            row = get_row(session, request_id, lock=True)
            row.stock_checked_at = deps.clock() - deps.stock_max_age - timedelta(hours=2)
            session.commit()

    # -- demo-only actions -----------------------------------------------------------------

    def reply_available(self, session: Session, row: RequestRow) -> bool:
        raw = self.data.request(row.id)
        if not raw or not raw.get("clarification") or not row.awaiting_reply:
            return False
        texts = session.scalars(
            select(MessageRow.text).where(
                MessageRow.request_id == row.id, MessageRow.direction == "in"
            )
        ).all()
        return raw["clarification"]["text"] not in texts

    def extra_actions(self, deps: Deps, request_id: str) -> list[str]:
        with deps.session() as session:
            row = repo.get_request(session, request_id)
            return ["check_for_reply"] if row and self.reply_available(session, row) else []

    def check_for_reply(self, deps: Deps, request_id: str) -> None:
        """Deliver the sample customer reply through the normal ingest path."""
        with deps.session() as session:
            row = get_row(session, request_id)
            if not self.reply_available(session, row):
                raise Blocked("There is no customer reply to receive for this request.")
            raw = self.data.request(request_id)
            message = InboundMessage(
                channel=row.channel,
                external_id=f"demo-reply-{request_id}-{uuid.uuid4().hex}",
                sender=row.sender,
                text=raw["clarification"]["text"],
                received_at=deps.clock(),
                subject=f"Re: {row.subject}" if row.channel == "email" else "",
                thread=row.thread,
            )
        result = intake.ingest(deps, message)
        drafting.draft(deps, result.request_id)

    def simulate_arrival(self, deps: Deps) -> str:
        """A new message from one of the routine sample requests, under a new request id."""
        routine = [
            r
            for r in self.data.requests
            if r["customer"]
            and not (r["duplicate_of"] or r["stale"] or r["fail_once"] or r["clarification"])
            and all(x["sku"] for x in r["lines"])
        ]
        with deps.session() as session:
            n = repo.next_number(session, ARRIVALS_COUNTER, 0)
            session.commit()
        raw = routine[n % len(routine)]
        result = intake.ingest(
            deps,
            InboundMessage(
                channel=raw["channel"],
                external_id=f"demo-arrival-{n}",
                sender=raw["sender"],
                text=raw["messages"][0]["text"],
                received_at=deps.clock(),
                subject=raw["subject"] if raw["channel"] == "email" else "",
                thread=raw["sender"] if raw["channel"] == "whatsapp" else f"demo-arrival-{n}",
            ),
        )
        if result.request_id is None:
            raise NotFound("The simulated message was already received")
        drafting.draft(deps, result.request_id)
        return result.request_id

    def reset(self, deps: Deps) -> None:
        """Drop every table, the simulated ERP's included, and seed again."""
        self.erp.drop_tables(deps.engine)
        Base.metadata.drop_all(deps.engine)
        create_tables(deps.engine)
        self.erp.create_tables(deps.engine)
        self.seed(deps)


def _demo_day(now: datetime, times: list[str]) -> datetime:
    """Local midnight of today, or of yesterday if the latest sample time is still ahead."""
    local = now.astimezone()
    midnight = datetime.combine(local.date(), time(0), tzinfo=local.tzinfo)
    return midnight if _at(midnight, max(times)) <= local else midnight - timedelta(days=1)


def _at(day: datetime, hhmm: str) -> datetime:
    hour, minute = (int(x) for x in hhmm.split(":"))
    return day + timedelta(hours=hour, minutes=minute)
