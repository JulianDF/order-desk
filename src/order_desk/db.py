"""Database engine and session factory. Postgres via DATABASE_URL, else SQLite under DATA_DIR."""

from pathlib import Path

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from order_desk.config import Settings


class Base(DeclarativeBase):
    """Base class for all tables."""


def database_url(settings: Settings) -> str:
    url = settings.database_url.strip()
    if not url:
        data_dir = Path(settings.data_dir)
        data_dir.mkdir(parents=True, exist_ok=True)
        return f"sqlite:///{(data_dir / 'order_desk.db').resolve()}"
    # Accept the common "postgres://" and "postgresql://" forms; use the psycopg 3 driver.
    for prefix in ("postgres://", "postgresql://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix) :]
    return url


SQLITE_BUSY_TIMEOUT_SECONDS = 30


def _real_sqlite_transactions(engine: Engine) -> None:
    """SQLAlchemy's documented pysqlite recipe. By default the driver starts a transaction
    only before a write, so a read-modify-write (claim a handoff, edit a request, take the
    next request id) reads outside any transaction and two callers can both win. Here every
    transaction starts with BEGIN IMMEDIATE, which takes the write lock up front: concurrent
    transactions run one after the other, waiting up to the busy timeout."""

    @event.listens_for(engine, "connect")
    def _connect(dbapi_connection, _record) -> None:
        dbapi_connection.isolation_level = None  # the driver no longer emits BEGIN itself
        dbapi_connection.execute(f"PRAGMA busy_timeout = {SQLITE_BUSY_TIMEOUT_SECONDS * 1000}")

    @event.listens_for(engine, "begin")
    def _begin(connection) -> None:
        connection.exec_driver_sql("BEGIN IMMEDIATE")


def make_engine(settings: Settings) -> Engine:
    url = database_url(settings)
    connect_args = {}
    if url.startswith("sqlite"):
        # Drafting runs on a worker thread, so connections cross threads, and a writer may
        # have to wait for another writer instead of failing at once.
        connect_args = {"check_same_thread": False, "timeout": SQLITE_BUSY_TIMEOUT_SECONDS}
    engine = create_engine(url, pool_pre_ping=True, connect_args=connect_args)
    if url.startswith("sqlite"):
        _real_sqlite_transactions(engine)
    return engine


def make_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(engine, expire_on_commit=False)


def create_tables(engine: Engine) -> None:
    # Import for the side effect of registering the tables on Base.metadata.
    import order_desk.store.tables  # noqa: F401

    Base.metadata.create_all(engine)
