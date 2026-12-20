"""Alembic environment.

At startup the app passes its own connection (see `order_desk.migrations.upgrade_database`).
From the command line (`alembic revision --autogenerate`, using alembic.ini in the
repository root) the database is the one the app's settings point at: DATABASE_URL, or the
SQLite file under DATA_DIR.
"""

from alembic import context
from sqlalchemy import Connection
from sqlalchemy.types import TypeDecorator

from order_desk.db import Base, load_models

load_models()
target_metadata = Base.metadata

# Demo mode keeps the simulated ERP's tables in the same database. They are not part of the
# application schema: the simulated ERP creates them itself.
SIMULATED_PREFIX = "sim_"


def include_object(obj, name, type_, reflected, compare_to) -> bool:
    if type_ == "table" and name and name.startswith(SIMULATED_PREFIX):
        return False
    return True


def render_item(type_, obj, autogen_context):
    """Write the app's column types (store.types) as the plain types they store, so a
    revision does not import application code that may change after it was written."""
    if type_ == "type" and isinstance(obj, TypeDecorator):
        autogen_context.imports.add("import sqlalchemy as sa")
        return f"sa.{obj.impl_instance!r}"
    return False


def run(connection: Connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        include_object=include_object,
        render_item=render_item,
        compare_type=True,
        # SQLite cannot alter most columns in place; batch mode copies the table instead.
        render_as_batch=connection.dialect.name == "sqlite",
    )
    with context.begin_transaction():
        context.run_migrations()


def run_from_command_line() -> None:
    from order_desk.config import get_settings
    from order_desk.db import make_engine

    engine = make_engine(get_settings())
    try:
        with engine.connect() as connection:
            run(connection)
            connection.commit()
    finally:
        engine.dispose()


if context.is_offline_mode():
    raise SystemExit("Offline (--sql) migrations are not supported; run against a database.")

given = context.config.attributes.get("connection")
if given is not None:
    run(given)
else:
    run_from_command_line()
