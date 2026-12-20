"""Drafting is the system's work: its events say "system" whoever is acting around it."""

from concurrent.futures import ThreadPoolExecutor

from desk_helpers import message
from sqlalchemy import select

from fakes import FakeExtractor, line
from order_desk.actor import SYSTEM, acting_as
from order_desk.extraction.base import Draft
from order_desk.service import drafting, intake
from order_desk.store.tables import EventRow

TEXT = "Two cartons of the 350 ml cups"


def _actors(deps, rid: str) -> dict[str, str | None]:
    with deps.session() as session:
        rows = session.scalars(select(EventRow).where(EventRow.request_id == rid))
        return {r.label: r.actor for r in rows}


def test_webhook_intake_and_background_draft_record_system(make_deps):
    deps = make_deps(FakeExtractor({TEXT: Draft([line("CUP-350", 2)])}))
    rid = intake.ingest(deps, message(TEXT, ext="wamid.bg")).request_id
    with ThreadPoolExecutor(max_workers=1) as worker:  # the app's drafting worker
        worker.submit(drafting.draft_in_background, deps, rid).result()

    actors = _actors(deps, rid)
    assert any(label.startswith("AI draft") for label in actors)
    assert set(actors.values()) == {SYSTEM}


def test_a_draft_run_inside_a_clerk_request_still_records_system(make_deps):
    deps = make_deps(FakeExtractor({TEXT: Draft([line("CUP-350", 2)])}))
    rid = intake.ingest(deps, message(TEXT, ext="wamid.inline")).request_id
    with acting_as("dana"):  # e.g. a test runner that drafts at once, inside the request
        drafting.draft_in_background(deps, rid)
    assert set(_actors(deps, rid).values()) == {SYSTEM}
