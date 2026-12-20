import os

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import MetaData

from order_desk.app import create_app
from order_desk.config import Settings, get_settings
from order_desk.connectors.factory import Connectors
from order_desk.service.deps import run_now

# Every setting's variable, so a value in the developer's shell never reaches a test.
ENV_VARS = sorted(
    {name.upper() for name in Settings.model_fields if name != "demo_mode_setting"} | {"DEMO_MODE"}
)

# Values long enough for the checks outside demo mode.
PROD_PASSWORD = "s3cret-pass-long"
PROD_SECRET = "k" * 32


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ENV_VARS:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def never_read_dotenv(monkeypatch: pytest.MonkeyPatch) -> None:
    """The suite never reads a local `.env`: every Settings(), including the one built by
    `create_app()` and `main()`, gets its values only from the environment the test sets."""
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    get_settings.cache_clear()


@pytest.fixture(autouse=True)
def browser_like_clients(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every TestClient sends the CSRF header and talks https, so the Secure cookie is kept.

    Tests that check the refusal remove the header: `del client.headers["X-Requested-With"]`.
    """
    original = TestClient.__init__

    def init(self, app, *args, **kwargs):
        if not args:
            kwargs.setdefault("base_url", "https://testserver")
        kwargs["headers"] = {"X-Requested-With": "order-desk", **(kwargs.get("headers") or {})}
        original(self, app, *args, **kwargs)

    monkeypatch.setattr(TestClient, "__init__", init)


@pytest.fixture(autouse=True)
def postgres_when_requested(clean_env, monkeypatch: pytest.MonkeyPatch):
    """With TEST_DATABASE_URL set, the whole suite runs on that database, emptied per test."""
    url = os.environ.get("TEST_DATABASE_URL", "").strip()
    if not url:
        yield
        return
    import order_desk.store.tables  # noqa: F401  (registers the tables)
    from order_desk.db import Base, make_engine

    monkeypatch.setenv("DATABASE_URL", url)
    engine = make_engine(Settings(_env_file=None, database_url=url))

    def empty_database() -> None:
        # Reflect rather than use Base.metadata: the simulated ERP keeps its own sim_* tables.
        Base.metadata.drop_all(engine)
        leftovers = MetaData()
        leftovers.reflect(engine)
        leftovers.drop_all(engine)

    empty_database()
    yield
    empty_database()
    engine.dispose()


@pytest.fixture
def make_settings(tmp_path):
    def build(**kwargs) -> Settings:
        return Settings(_env_file=None, data_dir=str(tmp_path), **kwargs)

    return build


@pytest.fixture
def demo_client(make_settings):
    with TestClient(create_app(make_settings())) as client:
        yield client


@pytest.fixture
def prod_client(make_settings):
    from fakes import FakeErp

    settings = make_settings(
        erp_provider="priority", admin_password=PROD_PASSWORD, secret_key=PROD_SECRET
    )
    connectors = Connectors(erp=FakeErp(), erp_name="fake")
    with TestClient(create_app(settings, connectors=connectors, runner=run_now)) as client:
        yield client
