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
        create_app(make_settings(erp_provider="priority", admin_password="s3cret-pass-long"))


def test_demo_mode_starts_without_secret_or_password(make_settings):
    assert create_app(make_settings()) is not None


def test_empty_values_from_env_example_mean_defaults(monkeypatch, make_settings):
    for name in ("SMTP_PORT", "PRIORITY_TIMEOUT", "STOCK_MAX_AGE_MINUTES", "MAX_LINE_QTY"):
        monkeypatch.setenv(name, "")
    monkeypatch.setenv("WEBFORM_REQUIRE_TIMESTAMP", "")
    s = make_settings()
    assert (s.smtp_port, s.priority_timeout, s.max_line_qty) == (587, 30.0, 1000)
    default_timestamp = type(s).model_fields["webform_require_timestamp"].default
    assert s.stock_max_age_minutes == 60 and s.webform_require_timestamp is default_timestamp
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
    settings = make_settings(
        erp_provider="priority", admin_password="p" * 12, secret_key="k" * 32
    )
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


# --- DEMO_MODE and settings that only a live installation uses -------------------------------


def test_demo_mode_setting_is_read_from_the_environment(monkeypatch, make_settings):
    monkeypatch.setenv("DEMO_MODE", "false")
    assert make_settings().demo_mode is False
    monkeypatch.setenv("DEMO_MODE", "true")
    assert make_settings(erp_provider="priority").demo_mode is True


@pytest.mark.parametrize(
    "extra",
    [
        {"priority_base_url": "https://erp.example"},
        {"priority_token": "t"},
        {"smtp_host": "smtp.example"},
        {"smtp_password": "p"},
        {"llm_model": "m"},
        {"admin_password": "a-real-password"},
        {"secret_key": "s" * 32},
    ],
)
def test_live_settings_without_a_connector_refuse_to_start(make_settings, extra):
    """A live installation whose ERP_PROVIDER is missing or misspelled must not fall back to the
    demo against its own database."""
    with pytest.raises(ConfigError, match="DEMO_MODE=true"):
        create_app(make_settings(**extra))


def test_misspelled_erp_provider_is_refused(make_settings):
    with pytest.raises(ConfigError, match="Unknown ERP_PROVIDER"):
        create_app(make_settings(erp_provider="priorty", admin_password="p" * 12,
                                 secret_key="k" * 32))


def test_unknown_llm_provider_is_refused(make_settings):
    with pytest.raises(ConfigError, match="Unknown LLM_PROVIDER"):
        create_app(make_settings(llm_provider="anthropics"))


def test_explicit_demo_accepts_login_settings(make_settings):
    app = create_app(make_settings(demo_mode_setting="true", admin_password="own-password",
                                   secret_key="s" * 32))
    assert app.state.settings.demo_mode


def test_explicit_demo_refuses_connector_settings(make_settings):
    with pytest.raises(ConfigError, match="PRIORITY_BASE_URL"):
        create_app(make_settings(demo_mode_setting="true", priority_base_url="https://erp"))
    with pytest.raises(ConfigError, match="ERP_PROVIDER"):
        create_app(make_settings(demo_mode_setting="true", erp_provider="priority"))


def test_explicit_live_mode_with_nothing_configured_is_refused(make_settings):
    with pytest.raises(ConfigError, match="ERP_PROVIDER"):
        create_app(make_settings(demo_mode_setting="false"))


def test_bad_demo_mode_value_is_refused(make_settings):
    with pytest.raises(ConfigError, match="DEMO_MODE"):
        create_app(make_settings(demo_mode_setting="yes"))


def test_compose_defaults_keep_demo_mode(make_settings):
    """What docker-compose.yml sets with no .env file."""
    settings = make_settings(
        database_url="", published_bind="127.0.0.1:8000", cookie_secure="", currency=""
    )
    assert create_app(settings).state.settings.demo_mode


# --- login strength outside demo mode ---------------------------------------------------------


def test_short_secret_key_is_refused(make_settings):
    with pytest.raises(ConfigError, match="SECRET_KEY must be at least 32"):
        create_app(make_settings(erp_provider="priority", admin_password="p" * 12,
                                 secret_key="k" * 31))


def test_short_admin_password_is_refused(make_settings):
    with pytest.raises(ConfigError, match="ADMIN_PASSWORD must be at least 12"):
        create_app(make_settings(erp_provider="priority", admin_password="x",
                                 secret_key="k" * 32))


# --- REQUEST_ID_PREFIX ------------------------------------------------------------------------


@pytest.mark.parametrize("prefix", ["TOOLONGPFX", "R/", "R 1", "ר-", "R-?"])
def test_bad_request_id_prefix_is_refused_at_startup(make_settings, prefix):
    with pytest.raises(ConfigError, match="REQUEST_ID_PREFIX"):
        create_app(make_settings(request_id_prefix=prefix))


@pytest.mark.parametrize("prefix", ["", "R-", "ORD_", "ABCDEFGH"])
def test_good_request_id_prefix_is_accepted(make_settings, prefix):
    create_app(make_settings(request_id_prefix=prefix))


# --- every setting reaches the container and is documented ------------------------------------


def _setting_names() -> set[str]:
    from order_desk.config import Settings

    names = {name.upper() for name in Settings.model_fields}
    return (names - {"DEMO_MODE_SETTING"}) | {"DEMO_MODE"}


def test_every_setting_is_passed_through_docker_compose():
    from pathlib import Path

    compose = (Path(__file__).resolve().parents[1] / "docker-compose.yml").read_text()
    missing = sorted(n for n in _setting_names() if f"\n      {n}:" not in compose)
    assert missing == []
    assert "${POSTGRES_PASSWORD:-orderdesk}" in compose
    assert "POSTGRES_PASSWORD: orderdesk" not in compose


def test_every_setting_is_in_env_example_with_an_empty_value():
    from pathlib import Path

    lines = (Path(__file__).resolve().parents[1] / ".env.example").read_text().splitlines()
    keys = {line.split("=", 1)[0]: line.split("=", 1)[1] for line in lines if "=" in line
            and not line.startswith("#")}  # fmt: skip
    # PUBLISHED_BIND is set by docker-compose.yml from APP_BIND.
    assert sorted(_setting_names() - {"PUBLISHED_BIND"} - set(keys)) == []
    assert all(value == "" for value in keys.values())
