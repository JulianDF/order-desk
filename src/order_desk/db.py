"""Database engine and session factory. Postgres via DATABASE_URL, else SQLite under DATA_DIR."""

from pathlib import Path

from sqlalchemy import Engine, MetaData, create_engine, event
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from order_desk.config import Settings

# Constraint and index names are spelled out, so a migration can refer to them by name on
# every database (SQLite and Postgres would otherwise name unnamed constraints differently).
NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    """Base class for all tables."""

    metadata = MetaData(naming_convention=NAMING_CONVENTION)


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
# Execution option that marks a connection as used for reading only (see read_session).
READ_ONLY_OPTION = "order_desk_read_only"


def _real_sqlite_transactions(engine: Engine) -> None:
    """SQLAlchemy's documented pysqlite recipe. By default the driver starts a transaction
    only before a write, so a read-modify-write (claim a handoff, edit a request, take the
    next request id) reads outside any transaction and two callers can both win. Here every
    transaction starts with BEGIN IMMEDIATE, which takes the write lock up front: concurrent
    transactions run one after the other, waiting up to the busy timeout.

    A session from `read_session` begins with a plain (deferred) BEGIN instead, so polling
    views do not queue behind each other or hold the write lock. Write-ahead logging lets
    such readers and one writer proceed at the same time, each reader on a consistent
    snapshot."""

    @event.listens_for(engine, "connect")
    def _connect(dbapi_connection, _record) -> None:
        dbapi_connection.isolation_level = None  # the driver no longer emits BEGIN itself
        dbapi_connection.execute(f"PRAGMA busy_timeout = {SQLITE_BUSY_TIMEOUT_SECONDS * 1000}")
        dbapi_connection.execute("PRAGMA journal_mode = WAL")

    @event.listens_for(engine, "begin")
    def _begin(connection) -> None:
        if connection.get_execution_options().get(READ_ONLY_OPTION):
            connection.exec_driver_sql("BEGIN")
        else:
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


class ReadOnlySession(Exception):
    """A read session was asked to write."""


def read_session(session_factory: sessionmaker[Session]) -> Session:
    """A session for code that only reads, such as the queue and detail views.

    Every other session takes SQLite's write lock at BEGIN so that read-modify-write is
    safe (see `_real_sqlite_transactions`); a reader does not need that and must not wait
    for it. On Postgres the transaction is marked read only. Flushing raises
    ReadOnlySession, so a write cannot slip in without the lock that makes it safe.
    """
    session = session_factory()
    options: dict[str, object] = {READ_ONLY_OPTION: True}
    if session.get_bind().dialect.name == "postgresql":
        options["postgresql_readonly"] = True
    session.connection(execution_options=options)

    @event.listens_for(session, "before_flush")
    def _refuse(*_args) -> None:
        raise ReadOnlySession("This session is for reading only")

    return session


def load_models() -> None:
    """Import every module that defines tables, so Base.metadata knows all of them."""
    import order_desk.store.sessions  # noqa: F401
    import order_desk.store.tables  # noqa: F401
    import order_desk.store.users  # noqa: F401
    import order_desk.store.versioning  # noqa: F401


def create_tables(engine: Engine) -> None:
    """Create the schema straight from the models, without migrations. Only tests use this,
    as a fast fixture; the app migrates the database (see order_desk.migrations)."""
    load_models()
    Base.metadata.create_all(engine)
