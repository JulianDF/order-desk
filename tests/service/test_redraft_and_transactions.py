"""Re-drafting keeps the clerk's choices (E4), and no database transaction is open while the
ERP or a channel is called (A12)."""

import sqlite3

from desk_helpers import message, receive
from sqlalchemy import text

from fakes import FakeExtractor, line
from order_desk.config import Settings
from order_desk.db import database_url
from order_desk.extraction.base import Draft
from order_desk.service import actions, drafting, erp_sync, handoff
from order_desk.service.views import request_detail

FIRST = "Two cartons of cups, 2 of the lids and some forks"
SAME = "Did you get my order?"
MORE = "Make it 5 cartons of forks"


def _drafts():
    lines = [
        line("CUP-350", 2, source="cups"),
        line("LID-95", 2, source="the lids", certain=False),
        line("FORK-B", 3, source="forks"),
    ]
    more = [
        line("CUP-350", 2, source="cups"),
        line("LID-95", 2, source="the lids", certain=False),
        line("FORK-B", 5, source="forks"),
    ]
    return {FIRST: Draft(lines), SAME: Draft(lines), MORE: Draft(more)}


def _reply(deps, rid, text, ext):
    actions.send_reply(deps, rid, "Anything to change?")
    receive(deps, message(text, ext=ext))


def test_redraft_keeps_picked_product_substitute_and_added_line(make_deps):
    deps = make_deps(FakeExtractor(_drafts()))
    rid = receive(deps, message(FIRST, ext="r1"))
    actions.pick_product(deps, rid, "a", "CUP-500")  # the clerk knows better
    actions.add_line(deps, rid, "NAP-W", 1, "carton")
    actions.review_all(deps, rid)
    before = request_detail(deps, rid)
    assert [x["sku"] for x in before["lines"]] == ["CUP-500", "LID-95", "FORK-B", "NAP-W"]

    _reply(deps, rid, SAME, "r2")  # nothing new from the customer
    d = request_detail(deps, rid)
    assert [x["sku"] for x in d["lines"]] == ["CUP-500", "LID-95", "FORK-B", "NAP-W"]
    assert d["lines"][0]["reviewed"] is True and d["lines"][3]["reviewed"] is True


def test_redraft_updates_only_quantity_of_a_clerk_line_and_clears_its_review(make_deps):
    deps = make_deps(FakeExtractor(_drafts()))
    rid = receive(deps, message(FIRST, ext="q1"))
    actions.pick_product(deps, rid, "c", "SPOON-W")  # the clerk chose another product
    actions.review_all(deps, rid)
    _reply(deps, rid, MORE, "q2")
    d = request_detail(deps, rid)
    spoons = d["lines"][2]
    assert spoons["sku"] == "SPOON-W" and spoons["qty"] == 5
    assert spoons["reviewed"] is False
    assert d["lines"][0]["reviewed"] is True  # unchanged


def test_redraft_keeps_an_accepted_substitute(demo_env):
    deps, rid = demo_env.deps, "K-1042"
    actions.accept_substitute(deps, rid, "b", "LID-95R", agreed=True)
    actions.redraft(deps, rid)
    lid = request_detail(deps, rid)["lines"][1]
    assert lid["sku"] == "LID-95R" and lid["substituted_from"] == "LID-95"


class LockProbe:
    """Records every ERP or channel call made while another connection holds the
    database's write lock, which every open transaction holds on SQLite here."""

    def __init__(self, path: str) -> None:
        self.path = path
        self.held: list[str] = []

    def check(self, what: str) -> None:
        if not self.path.startswith("/"):
            return self._check_postgres(what)
        probe = sqlite3.connect(self.path, timeout=0, isolation_level=None)
        try:
            probe.execute("BEGIN IMMEDIATE")
            probe.execute("ROLLBACK")
        except sqlite3.OperationalError:
            self.held.append(what)
        finally:
            probe.close()

    def _check_postgres(self, what: str) -> None:
        """On Postgres an open transaction shows as a session that is `idle in transaction`."""
        import psycopg

        with psycopg.connect(self.path, autocommit=True) as conn:
            (open_count,) = conn.execute(
                "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                "AND pid <> pg_backend_pid() AND state LIKE 'idle in transaction%'"
            ).fetchone()
        if open_count:
            self.held.append(what)

    def wrap(self, obj, names) -> None:
        for name in names:
            real = getattr(obj, name)

            def call(*a, _real=real, _name=name, **k):
                self.check(_name)
                return _real(*a, **k)

            setattr(obj, name, call)


def test_no_transaction_is_open_during_erp_or_channel_calls(make_deps, erp, channels, tmp_path):
    deps = make_deps(FakeExtractor(_drafts()))
    path = database_url(Settings(_env_file=None, data_dir=str(tmp_path))).removeprefix("sqlite:///")
    path = path.replace("postgresql+psycopg://", "postgresql://")
    probe = LockProbe(path)
    with deps.session() as s:  # the probe does see an open transaction
        s.execute(text("SELECT 1"))
        probe.check("self-test")
    assert probe.held == ["self-test"]
    probe.held.clear()
    probe.wrap(
        erp,
        [
            "list_products",
            "list_customers",
            "get_stock",
            "get_prices",
            "find_order",
            "create_order",
        ],
    )
    for channel in channels.values():
        probe.wrap(channel, ["send"])

    erp_sync.sync_catalog(deps)
    rid = receive(deps, message(FIRST, ext="t1"))
    actions.pick_customer(deps, rid, "carmel")
    actions.pick_product(deps, rid, "a", "CUP-500")
    actions.refresh_stock(deps, rid)
    actions.send_reply(deps, rid, "Thanks, checking.")
    receive(deps, message(SAME, ext="t2"))
    drafting.draft(deps, rid)
    actions.remove_line(deps, rid, "b")
    actions.review_all(deps, rid)
    actions.approve(deps, rid)
    handoff.handoff(deps, rid)
    assert request_detail(deps, rid)["confirmation"] == "sent"
    assert probe.held == []
