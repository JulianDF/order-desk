import os

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import MetaData

from order_desk.app import create_app
from order_desk.config import Settings, get_settings
from order_desk.connectors.factory import Connectors
from order_desk.service.deps import run_now

ENV_VARS = [
    "DATABASE_URL", "SECRET_KEY", "ADMIN_USERNAME", "ADMIN_PASSWORD", "DATA_DIR",
    "LLM_PROVIDER", "LLM_MODEL", "LLM_API_KEY", "LLM_BASE_URL", "ERP_PROVIDER",
    "PRIORITY_BASE_URL", "PRIORITY_USERNAME", "PRIORITY_PASSWORD",
    "WHATSAPP_VERIFY_TOKEN", "WHATSAPP_APP_SECRET", "WHATSAPP_ACCESS_TOKEN",
    "WHATSAPP_PHONE_NUMBER_ID", "WEBFORM_SECRET", "MAILBOX_WEBHOOK_SECRET",
    "PRIORITY_TOKEN", "PRIORITY_APP_ID", "PRIORITY_APP_KEY", "PRIORITY_TIMEOUT",
    "PRIORITY_REFERENCE_FIELD", "PRIORITY_BASE_PRICE_LIST", "PRIORITY_WAREHOUSES",
    "PRIORITY_PART_FILTER", "PRIORITY_CURRENCY", "WHATSAPP_GRAPH_VERSION",
    "WEBFORM_REQUIRE_TIMESTAMP", "MAILBOX_REQUIRE_TIMESTAMP", "SMTP_HOST", "SMTP_PORT",
    "SMTP_USERNAME", "SMTP_PASSWORD", "SMTP_FROM", "SMTP_SECURITY", "STOCK_MAX_AGE_MINUTES",
    "MAX_LINE_QTY", "REQUEST_ID_PREFIX", "CURRENCY", "COOKIE_SECURE", "PUBLISHED_BIND",
    "CATALOG_LINKS_FILE", "HANDOFF_RETRY_WAIT_SECONDS",
]  # fmt: skip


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

    settings = make_settings(erp_provider="priority", admin_password="s3cret-pass", secret_key="k")
    connectors = Connectors(erp=FakeErp(), erp_name="fake")
    with TestClient(create_app(settings, connectors=connectors, runner=run_now)) as client:
        yield client
