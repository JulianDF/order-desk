"""Schema migrations (Alembic). The app brings the database to the latest revision at startup.

`upgrade_database` is the one entry point, used in demo and live mode alike. On Postgres it
holds an advisory lock while it works, so two processes starting at once migrate one after
the other; on SQLite the first statement takes the write lock (see db.py), which has the
same effect.

A database created before migrations existed has the application tables but no version
table. It is adopted only when its tables and columns are exactly those of the baseline
revision; otherwise startup stops with a ConfigError rather than guess.
"""

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import Connection, Engine, create_engine, inspect, text

from order_desk.config import ConfigError

log = logging.getLogger(__name__)

MIGRATIONS_DIR = Path(__file__).resolve().parent
BASELINE_REVISION = "0001"
VERSION_TABLE = "alembic_version"
# Tables of the simulated ERP (demo mode only), which it creates itself.
SIMULATED_PREFIX = "sim_"
# Key of the Postgres advisory lock held while migrating; any fixed 64-bit number.
LOCK_KEY = 7_270_113_506_141_955_431

Schema = dict[str, frozenset[str]]


def alembic_config(connection: Connection | None = None) -> Config:
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS_DIR))
    config.attributes["connection"] = connection
    return config


def upgrade_database(engine: Engine) -> None:
    """Bring the database to the latest revision. Safe to call on every start."""
    with engine.connect() as connection, _migration_lock(connection):
        try:
            _adopt_unversioned(connection)
            command.upgrade(alembic_config(connection), "head")
            connection.commit()
        except BaseException:
            connection.rollback()
            raise


def drop_version_table(engine: Engine) -> None:
    """Forget the revision, for a reset that drops every application table."""
    with engine.begin() as connection:
        connection.execute(text(f"DROP TABLE IF EXISTS {VERSION_TABLE}"))


def current_revision(engine: Engine) -> str | None:
    from alembic.runtime.migration import MigrationContext

    with engine.connect() as connection:
        return MigrationContext.configure(connection).get_current_revision()


@contextmanager
def _migration_lock(connection: Connection) -> Iterator[None]:
    if connection.dialect.name != "postgresql":
        yield
        return
    connection.execute(text("SELECT pg_advisory_lock(:key)"), {"key": LOCK_KEY})
    connection.commit()
    try:
        yield
    finally:
        connection.rollback()
        connection.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": LOCK_KEY})
        connection.commit()


def live_schema(connection: Connection, tables: set[str] | None = None) -> Schema:
    """Application tables and their column names (the simulated ERP's and the version
    table left out)."""
    inspector = inspect(connection)
    names = set(inspector.get_table_names()) if tables is None else tables
    return {
        name: frozenset(c["name"] for c in inspector.get_columns(name))
        for name in names
        if name != VERSION_TABLE and not name.startswith(SIMULATED_PREFIX)
    }


@lru_cache(maxsize=1)
def baseline_schema() -> Schema:
    """Tables and columns the baseline revision creates, read by applying it to a scratch
    in-memory database, so the check below can never disagree with the revision itself."""
    engine = create_engine("sqlite://")
    try:
        with engine.connect() as connection:
            command.upgrade(alembic_config(connection), BASELINE_REVISION)
            return live_schema(connection)
    finally:
        engine.dispose()


def _adopt_unversioned(connection: Connection) -> None:
    inspector = inspect(connection)
    names = set(inspector.get_table_names())
    if VERSION_TABLE in names:
        return
    if not {n for n in names if not n.startswith(SIMULATED_PREFIX)}:
        return  # a new, empty database
    expected = baseline_schema()
    present = names & set(expected)
    if not present:
        return  # a new database (tables of other software, if any, are left alone)
    live = live_schema(connection, present)
    problems = _differences(expected, live)
    if problems:
        raise ConfigError(
            "The database has order desk tables but no migration history, and they do not "
            "match the baseline schema (" + "; ".join(problems) + "). They were probably "
            "created by an older version. Back up the data, then point DATABASE_URL at an "
            "empty database (or drop these tables) and start again so the schema is created "
            "by the migrations."
        )
    command.stamp(alembic_config(connection), BASELINE_REVISION)
    log.warning("Adopted an existing database without migration history as the baseline")


def _differences(expected: Schema, live: Schema) -> list[str]:
    problems = []
    for table in sorted(expected):
        if table not in live:
            problems.append(f"table {table} missing")
            continue
        missing = sorted(expected[table] - live[table])
        extra = sorted(live[table] - expected[table])
        if missing:
            problems.append(f"{table} lacks {', '.join(missing)}")
        if extra:
            problems.append(f"{table} has unknown {', '.join(extra)}")
    return problems
