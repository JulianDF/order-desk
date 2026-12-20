"""The migrations create exactly the schema the models describe, adopt or refuse a database
made before migrations existed, and are safe to run again and from two processes at once."""

import os
import threading

import pytest
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from fastapi.testclient import TestClient
from sqlalchemy import Engine, MetaData, func, inspect, select, text

from order_desk.app import create_app
from order_desk.config import ConfigError, Settings
from order_desk.db import Base, create_tables, load_models, make_engine
from order_desk.migrations import (
    BASELINE_REVISION,
    VERSION_TABLE,
    current_revision,
    upgrade_database,
)
from order_desk.store.tables import CounterRow

POSTGRES_URL = os.environ.get("TEST_DATABASE_URL", "").strip()


@pytest.fixture(params=["sqlite", "postgres"])
def engine(request, tmp_path):
    if request.param == "postgres" and not POSTGRES_URL:
        pytest.skip("TEST_DATABASE_URL is not set")
    url = POSTGRES_URL if request.param == "postgres" else ""
    built = make_engine(Settings(_env_file=None, data_dir=str(tmp_path), database_url=url))
    _drop_everything(built)
    yield built
    _drop_everything(built)
    built.dispose()


def _drop_everything(engine: Engine) -> None:
    everything = MetaData()
    everything.reflect(engine)
    everything.drop_all(engine)


def _schema(engine: Engine) -> dict:
    """Everything SQLAlchemy can see of the application tables, in comparable form."""
    inspector = inspect(engine)
    schema = {}
    for table in sorted(inspector.get_table_names()):
        if table == VERSION_TABLE or table.startswith("sim_"):
            continue
        schema[table] = {
            "columns": [
                (c["name"], str(c["type"]), c["nullable"], str(c.get("default")))
                for c in inspector.get_columns(table)
            ],
            "primary_key": inspector.get_pk_constraint(table)["constrained_columns"],
            "unique": sorted(
                (u["name"], tuple(u["column_names"]))
                for u in inspector.get_unique_constraints(table)
            ),
            "indexes": sorted(
                (i["name"], tuple(i["column_names"]), bool(i["unique"]))
                for i in inspector.get_indexes(table)
            ),
            "foreign_keys": sorted(
                (
                    f["name"],
                    tuple(f["constrained_columns"]),
                    f["referred_table"],
                    tuple(f["referred_columns"]),
                    (f.get("options") or {}).get("ondelete"),
                )
                for f in inspector.get_foreign_keys(table)
            ),
        }
    return schema


# -- the migrations match the models -------------------------------------------------------


def test_migrations_create_the_schema_of_the_models(engine):
    load_models()
    create_tables(engine)
    from_models = _schema(engine)
    _drop_everything(engine)

    upgrade_database(engine)
    from_migrations = _schema(engine)

    assert set(from_migrations) == {t.name for t in Base.metadata.sorted_tables}
    assert from_migrations == from_models
    assert current_revision(engine) == _head()


def test_autogenerate_finds_nothing_left_to_migrate(engine):
    """A model change without a revision shows up here (and in `alembic check`)."""
    load_models()
    upgrade_database(engine)
    with engine.connect() as connection:
        context = MigrationContext.configure(connection, opts={"compare_type": True})
        assert compare_metadata(context, Base.metadata) == []


def _head() -> str:
    from alembic.script import ScriptDirectory

    from order_desk.migrations import alembic_config

    return ScriptDirectory.from_config(alembic_config()).get_current_head()


# -- startup -------------------------------------------------------------------------------


def test_upgrading_twice_is_a_no_op(engine):
    upgrade_database(engine)
    before = _schema(engine)
    upgrade_database(engine)
    assert _schema(engine) == before
    with engine.connect() as connection:
        rows = connection.execute(text(f"SELECT version_num FROM {VERSION_TABLE}")).all()
    assert [r[0] for r in rows] == [_head()]


def test_two_processes_starting_at_once_migrate_once(engine):
    errors: list[BaseException] = []
    barrier = threading.Barrier(2)

    def start() -> None:
        try:
            barrier.wait()
            upgrade_database(engine)
        except BaseException as exc:  # noqa: BLE001  (reported by the assertion below)
            errors.append(exc)

    threads = [threading.Thread(target=start) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    assert current_revision(engine) == _head()


def test_the_app_starts_twice_on_the_same_database(make_settings):
    settings = make_settings()
    with TestClient(create_app(settings)) as client:
        assert client.get("/healthz").status_code == 200
    with TestClient(create_app(settings)) as client:
        assert client.post("/login", json={"username": "admin", "password": "admin"}).is_success
        assert client.get("/api/requests").status_code == 200


# -- databases created before migrations existed --------------------------------------------


def test_a_matching_database_without_history_is_adopted(engine):
    load_models()
    create_tables(engine)  # what startup did before migrations
    with engine.begin() as connection:
        connection.execute(CounterRow.__table__.insert().values(name="kept", value=7))

    upgrade_database(engine)

    assert current_revision(engine) == _head()
    with engine.connect() as connection:
        kept = connection.execute(select(CounterRow.value).where(CounterRow.name == "kept"))
        assert kept.scalar_one() == 7


def test_a_different_database_without_history_is_refused(engine):
    load_models()
    create_tables(engine)
    with engine.begin() as connection:
        connection.execute(text("ALTER TABLE events DROP COLUMN actor"))

    with pytest.raises(ConfigError, match="events lacks actor"):
        upgrade_database(engine)

    assert VERSION_TABLE not in inspect(engine).get_table_names()


def test_the_app_refuses_to_start_on_a_different_database(make_settings, tmp_path):
    engine = make_engine(make_settings())
    load_models()
    create_tables(engine)
    with engine.begin() as connection:
        connection.execute(text("ALTER TABLE events DROP COLUMN actor"))
    engine.dispose()

    with pytest.raises(ConfigError, match="no migration history"):
        with TestClient(create_app(make_settings())):
            pass


def test_other_software_tables_do_not_count_as_order_desk_tables(engine):
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE unrelated (id INTEGER PRIMARY KEY)"))
    upgrade_database(engine)
    assert current_revision(engine) == _head()
    assert "unrelated" in inspect(engine).get_table_names()


# -- demo reset --------------------------------------------------------------------------


def test_demo_reset_leaves_the_migration_history_at_head(make_settings):
    app = create_app(make_settings())
    with TestClient(app) as client:
        client.post("/login", json={"username": "admin", "password": "admin"})
        assert client.post("/api/demo/reset").status_code == 200
        engine = app.state.engine
        assert current_revision(engine) == _head()
        with engine.connect() as connection:
            versions = connection.execute(
                select(func.count()).select_from(text(VERSION_TABLE))
            ).scalar_one()
        assert versions == 1
        assert client.get("/api/requests").status_code == 200


def test_baseline_is_the_first_revision():
    from alembic.script import ScriptDirectory

    from order_desk.migrations import alembic_config

    script = ScriptDirectory.from_config(alembic_config())
    assert script.get_base() == BASELINE_REVISION
