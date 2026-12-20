"""Read sessions do not take the write lock; write sessions still do."""

import threading

import pytest
from desk_helpers import OLIVE_TEXT, approved_request
from sqlalchemy import select, text

from fakes import FakeExtractor, line
from order_desk.db import ReadOnlySession, read_session
from order_desk.extraction.base import Draft
from order_desk.service import handoff, views
from order_desk.store.tables import CounterRow


def _write_in_thread(deps, seconds: float = 5.0) -> bool:
    """Whether a write transaction (BEGIN IMMEDIATE) commits within `seconds`."""
    done = threading.Event()

    def write() -> None:
        with deps.session() as session:
            session.add(CounterRow(name="probe", value=1))
            session.commit()
        done.set()

    thread = threading.Thread(target=write, daemon=True)
    thread.start()
    return done.wait(seconds)


def test_an_open_read_session_does_not_block_a_writer(make_deps):
    deps = make_deps()
    if deps.engine.dialect.name != "sqlite":
        pytest.skip("the lock behaviour is SQLite's")
    with read_session(deps.session_factory) as reader:
        reader.execute(text("SELECT count(*) FROM requests")).scalar()
        assert _write_in_thread(deps)
        # the reader keeps the snapshot it started with
        assert reader.scalar(select(CounterRow).where(CounterRow.name == "probe")) is None
    with read_session(deps.session_factory) as reader:
        assert reader.scalar(select(CounterRow.value).where(CounterRow.name == "probe")) == 1


def test_write_sessions_still_serialise(make_deps):
    deps = make_deps()
    if deps.engine.dialect.name != "sqlite":
        pytest.skip("the lock behaviour is SQLite's")
    with deps.session() as holder:
        holder.execute(text("SELECT 1"))  # BEGIN IMMEDIATE: holds the write lock
        assert not _write_in_thread(deps, seconds=0.5)
        holder.rollback()


def test_a_read_session_refuses_to_write(make_deps):
    deps = make_deps()
    with read_session(deps.session_factory) as reader:
        reader.add(CounterRow(name="nope", value=1))
        with pytest.raises(ReadOnlySession):
            reader.flush()


def test_the_views_run_on_read_sessions(make_deps):
    """The polled views only read, so they can use read sessions."""
    deps = make_deps(FakeExtractor({OLIVE_TEXT: Draft([line("BOX-750", 4)])}))
    rid = approved_request(deps)
    handoff.handoff(deps, rid)
    deps.session = lambda: read_session(deps.session_factory)
    assert views.queue(deps, status="all")["items"]
    assert views.request_detail(deps, rid)["erp_order_number"]
    assert views.export(deps, rid)
    assert views.connections(deps) and views.customers(deps) and views.activity(deps)
    assert views.catalog(deps)
