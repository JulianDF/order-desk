import pytest
from fastapi.testclient import TestClient

from order_desk.app import create_app
from order_desk.auth import ConfigError


def test_demo_mode_when_nothing_configured(make_settings):
    assert make_settings().demo_mode is True


@pytest.mark.parametrize(
    "field",
    [
        "llm_provider", "llm_api_key", "erp_provider", "whatsapp_verify_token",
        "whatsapp_app_secret", "whatsapp_access_token", "whatsapp_phone_number_id",
        "webform_secret", "mailbox_webhook_secret",
    ],
)  # fmt: skip
def test_any_connector_value_leaves_demo_mode(make_settings, field):
    assert make_settings(**{field: "x"}).demo_mode is False


def test_non_connector_settings_keep_demo_mode(make_settings):
    assert make_settings(llm_model="m", priority_base_url="u", admin_password="p").demo_mode


def test_refuses_empty_admin_password_outside_demo(make_settings):
    with pytest.raises(ConfigError, match="ADMIN_PASSWORD"):
        create_app(make_settings(erp_provider="priority", secret_key="k"))


def test_refuses_default_admin_password_outside_demo(make_settings):
    with pytest.raises(ConfigError, match="ADMIN_PASSWORD"):
        create_app(make_settings(erp_provider="priority", secret_key="k", admin_password="admin"))


def test_refuses_empty_secret_key_outside_demo(make_settings):
    with pytest.raises(ConfigError, match="SECRET_KEY"):
        create_app(make_settings(erp_provider="priority", admin_password="s3cret-pass"))


def test_demo_mode_starts_without_secret_or_password(make_settings):
    assert create_app(make_settings()) is not None


def test_empty_values_from_env_example_mean_defaults(monkeypatch, make_settings):
    for name in ("SMTP_PORT", "PRIORITY_TIMEOUT", "STOCK_MAX_AGE_MINUTES", "MAX_LINE_QTY"):
        monkeypatch.setenv(name, "")
    monkeypatch.setenv("WEBFORM_REQUIRE_TIMESTAMP", "")
    s = make_settings()
    assert (s.smtp_port, s.priority_timeout, s.max_line_qty) == (587, 30.0, 1000)
    assert s.stock_max_age_minutes == 60 and s.webform_require_timestamp is False
    assert s.demo_mode


def test_values_from_env_are_parsed(monkeypatch, make_settings):
    monkeypatch.setenv("MAX_LINE_QTY", "50")
    monkeypatch.setenv("MAILBOX_REQUIRE_TIMESTAMP", "true")
    s = make_settings()
    assert s.max_line_qty == 50 and s.mailbox_require_timestamp is True


def test_currency_defaults_to_ils_in_demo_mode(make_settings):
    with TestClient(create_app(make_settings())) as client:
        client.post("/login", json={"username": "admin", "password": "admin"})
        assert client.get("/api/app").json()["currency"] == "ILS"


def test_currency_is_uppercased_and_validated(make_settings):
    with TestClient(create_app(make_settings(currency=" usd "))) as client:
        client.post("/login", json={"username": "admin", "password": "admin"})
        assert client.get("/api/app").json()["currency"] == "USD"


@pytest.mark.parametrize("value", ["US", "DOLLAR", "U$D", "12E"])
def test_bad_currency_is_a_config_error(make_settings, value):
    with pytest.raises(ConfigError, match="CURRENCY"):
        create_app(make_settings(currency=value))


def test_currency_empty_outside_demo_mode(make_settings):
    settings = make_settings(erp_provider="priority", admin_password="p", secret_key="k")
    from order_desk.auth import resolve_settings

    assert resolve_settings(settings).currency == ""


def test_a_dotenv_in_the_working_directory_is_ignored_by_the_suite(tmp_path, monkeypatch):
    lines = ["LLM_PROVIDER=anthropic", "LLM_API_KEY=not-a-real-key", "ADMIN_PASSWORD=x"]
    (tmp_path / ".env").write_text("\n".join(lines) + "\n")
    monkeypatch.chdir(tmp_path)
    from order_desk.config import Settings, get_settings

    assert Settings().llm_provider == ""
    assert Settings().demo_mode
    assert get_settings().llm_api_key == ""


def test_a_model_key_alone_is_refused_and_names_every_missing_setting(make_settings):
    with pytest.raises(ConfigError) as exc:
        create_app(make_settings(llm_provider="anthropic", llm_api_key="k"))
    message = str(exc.value)
    assert "ERP_PROVIDER" in message
    assert "ADMIN_PASSWORD" in message
    assert "SECRET_KEY" in message
