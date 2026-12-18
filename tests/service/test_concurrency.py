"""Concurrent handoffs and intake against a file-based SQLite database, through real threads."""

import threading
from datetime import UTC, datetime

from sqlalchemy import func, select

from order_desk.connectors.simulated.erp import SimOrder
from order_desk.domain import InboundMessage
from order_desk.service import actions, handoff, intake
from order_desk.service.deps import ServiceError
from order_desk.service.views import request_detail
from order_desk.store.tables import MessageRow, RequestRow

THREADS = 12


def _together(n: int, job) -> list[BaseException | None]:
    """Run `job(i)` on n threads released at the same moment. Returns what each raised."""
    barrier = threading.Barrier(n)
    outcome: list[BaseException | None] = [None] * n

    def run(i: int) -> None:
        barrier.wait()
        try:
            job(i)
        except BaseException as exc:  # noqa: BLE001 - recorded for the assertions
            outcome[i] = exc

    threads = [threading.Thread(target=run, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=120)
    return outcome


def test_concurrent_handoffs_create_exactly_one_erp_order(demo_env):
    deps, rid = demo_env.deps, "K-1041"
    assert demo_env.stock("BOX-750") == 15000
    actions.review_all(deps, rid)
    actions.approve(deps, rid)

    outcome = _together(THREADS, lambda _: handoff.handoff(deps, rid))

    unexpected = [e for e in outcome if e is not None and not isinstance(e, ServiceError)]
    assert unexpected == []
    with deps.session() as s:
        orders = s.scalars(select(SimOrder)).all()
    assert len(orders) == 1
    assert len({o.reference for o in orders}) == 1
    d = request_detail(deps, rid)
    assert d["status"] == "submitted"
    assert d["reference"] == orders[0].reference
    assert d["erp_order_number"] == orders[0].number
    assert demo_env.stock("BOX-750") == 13000  # one deduction of 2,000


def test_concurrent_messages_get_distinct_request_ids(demo_env):
    deps = demo_env.deps

    def job(i: int) -> None:
        intake.ingest(
            deps,
            InboundMessage(
                channel="whatsapp",
                external_id=f"concurrent-{i}",
                sender=f"+97255509{i:04d}",
                text=f"Order number {i}",
                received_at=datetime.now(UTC),
                thread=f"+97255509{i:04d}",
            ),
        )

    with deps.session() as s:
        before = s.scalar(select(func.count()).select_from(RequestRow))
    outcome = _together(THREADS, job)
    assert outcome == [None] * THREADS
    with deps.session() as s:
        assert s.scalar(select(func.count()).select_from(RequestRow)) == before + THREADS
        stored = s.scalar(
            select(func.count())
            .select_from(MessageRow)
            .where(MessageRow.external_id.like("concurrent-%"))
        )
        assert stored == THREADS


def test_concurrent_clerk_edits_do_not_lose_updates(demo_env):
    deps, rid = demo_env.deps, "K-1042"  # three lines: a, b, c

    def job(i: int) -> None:
        line = "abc"[i % 3]
        actions.edit_notes(deps, rid, f"note {i}") if i >= 3 else actions.set_quantity(
            deps, rid, line, 7
        )

    outcome = _together(6, job)
    assert outcome == [None] * 6
    d = request_detail(deps, rid)
    assert [x["qty"] for x in d["lines"]] == [7, 7, 7]
