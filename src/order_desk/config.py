"""Settings read from environment variables. Every value is optional and empty by default."""

import ipaddress
import re
from datetime import timedelta
from functools import lru_cache
from typing import Any
from urllib.parse import urlsplit

from pydantic import AliasChoices, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class ConfigError(Exception):
    """The configuration is not safe to start with."""


_DEFAULTS = {
    "smtp_port": 587,
    "stock_max_age_minutes": 60,
    "max_line_qty": 1000,
    "webform_require_timestamp": True,
    "mailbox_require_timestamp": True,
    "mailbox_trust_sender": False,
    "inbound_rate_per_sender": 30,
    "priority_timeout": 30.0,
    "priority_order_stock_lag_hours": 24.0,
    "handoff_retry_wait_seconds": 120,
}


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", case_sensitive=False)

    database_url: str = ""
    secret_key: str = ""
    admin_username: str = ""
    admin_password: str = ""
    data_dir: str = "./data"
    currency: str = ""  # ISO 4217 code, display only
    cookie_secure: str = ""  # "", "true" or "false"; empty is automatic (off in demo mode)
    published_bind: str = ""  # host side of the Docker port mapping, set by docker-compose.yml
    # DEMO_MODE: "", "true" or "false". Empty: demo mode when no model, ERP or channel is set.
    demo_mode_setting: str = Field(
        default="", validation_alias=AliasChoices("demo_mode", "demo_mode_setting")
    )
    # Proxy addresses whose X-Forwarded-For / X-Forwarded-Proto are trusted. Empty: none.
    forwarded_allow_ips: str = ""
    # The address users open, such as https://orders.example.com. Empty: the Host header.
    public_origin: str = ""

    llm_provider: str = ""
    llm_model: str = ""
    llm_api_key: str = ""
    llm_base_url: str = ""
    # openai_compatible only: "max_tokens" or "max_completion_tokens". Empty: automatic.
    llm_token_limit_param: str = ""

    erp_provider: str = ""
    priority_base_url: str = ""
    priority_username: str = ""
    priority_password: str = ""
    priority_token: str = ""
    priority_app_id: str = ""
    priority_app_key: str = ""
    priority_timeout: float = 30.0
    priority_reference_field: str = ""
    priority_base_price_list: str = ""
    priority_warehouses: str = ""  # comma separated
    priority_part_filter: str = ""
    priority_currency: str = ""
    # How long an order can be missing from Priority's stock figures (stock on hand drops at
    # shipment); the order desk subtracts its own orders of this period.
    priority_order_stock_lag_hours: float = 24.0
    # The company's time zone (IANA name) for price validity dates. Empty: UTC.
    priority_timezone: str = ""
    # PARTBAL fields that with PARTNAME identify one stock row, comma separated. Empty: the
    # connector's default.
    priority_stock_key: str = ""

    whatsapp_verify_token: str = ""
    whatsapp_app_secret: str = ""
    whatsapp_access_token: str = ""
    whatsapp_phone_number_id: str = ""
    whatsapp_graph_version: str = ""
    # Template sent with the order number when the customer's last message is over 24 h old.
    whatsapp_confirmation_template: str = ""
    whatsapp_template_language: str = ""  # empty: en
    webform_secret: str = ""
    webform_require_timestamp: bool = True
    mailbox_webhook_secret: str = ""
    mailbox_require_timestamp: bool = True
    # True only when the mail relay itself accepts nothing but DMARC-authenticated mail.
    mailbox_trust_sender: bool = False
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_username: str = ""
    smtp_password: str = ""
    smtp_from: str = ""
    smtp_security: str = ""

    stock_max_age_minutes: int = 60
    max_line_qty: int = 1000
    request_id_prefix: str = ""
    # Country calling code for phone numbers written in national form (leading 0), e.g. 972.
    default_phone_country_code: str = ""
    # Inbound messages per sender per hour that are drafted by the model; 0 turns it off.
    inbound_rate_per_sender: int = 30
    # After an unanswered create call, a retry only looks the order up for this long.
    handoff_retry_wait_seconds: int = 120
    # JSON file of approved accessories and substitutes (see catalog-links.example.json).
    catalog_links_file: str = ""

    @field_validator(*_DEFAULTS, mode="before")
    @classmethod
    def _empty_means_default(cls, value: Any, info) -> Any:
        """`.env.example` ships every key empty; an empty value means the default."""
        if isinstance(value, str) and not value.strip():
            return _DEFAULTS[info.field_name]
        return value

    @property
    def demo_mode(self) -> bool:
        """DEMO_MODE when it is set, otherwise True when no model, ERP or channel is configured.

        `validate_settings` refuses the combinations where the two disagree."""
        explicit = self.demo_mode_setting.strip().lower()
        if explicit in ("true", "false"):
            return explicit == "true"
        return self.demo_mode_inferred

    @property
    def demo_mode_inferred(self) -> bool:
        values = (
            self.llm_provider,
            self.llm_api_key,
            self.erp_provider,
            self.whatsapp_verify_token,
            self.whatsapp_app_secret,
            self.whatsapp_access_token,
            self.whatsapp_phone_number_id,
            self.webform_secret,
            self.mailbox_webhook_secret,
        )
        return not any(v.strip() for v in values)

    @property
    def stock_max_age(self) -> timedelta:
        return timedelta(minutes=self.stock_max_age_minutes)


@lru_cache
def get_settings() -> Settings:
    return Settings()


# Settings that configure a real model, ERP or channel. Any of them differing from its default
# means the operator meant a live installation, so they never run against simulated connectors.
CONNECTOR_PREFIXES = ("llm_", "erp_", "priority_", "whatsapp_", "webform_", "mailbox_", "smtp_")
MAX_PREFIX_LENGTH = 8  # REQUEST_ID_PREFIX: keeps the ERP reference within 25 characters
_PREFIX_PATTERN = re.compile(r"[A-Za-z0-9_-]*")
DEMO_PASSWORD = "admin"


def connector_settings_set(settings: Settings) -> list[str]:
    """Upper-case names of connector settings that differ from their defaults."""
    names = []
    for name, info in Settings.model_fields.items():
        if not name.startswith(CONNECTOR_PREFIXES):
            continue
        value = getattr(settings, name)
        if (value.strip() if isinstance(value, str) else value) != info.default:
            names.append(name.upper())
    return names


def login_settings_set(settings: Settings) -> list[str]:
    """Login settings that only a live installation needs."""
    names = []
    if settings.admin_password and settings.admin_password != DEMO_PASSWORD:
        names.append("ADMIN_PASSWORD")
    if settings.secret_key:
        names.append("SECRET_KEY")
    return names


def validate_settings(settings: Settings) -> None:
    """Refuse settings that are malformed or that disagree about demo mode."""
    problems = []
    explicit = settings.demo_mode_setting.strip().lower()
    if explicit not in ("", "true", "false"):
        problems.append("DEMO_MODE must be empty, true or false")
    problems += _provider_problems(settings)
    prefix = settings.request_id_prefix.strip()
    if len(prefix) > MAX_PREFIX_LENGTH or not _PREFIX_PATTERN.fullmatch(prefix):
        problems.append(
            f"REQUEST_ID_PREFIX must be at most {MAX_PREFIX_LENGTH} characters of letters, "
            "digits, '-' and '_'"
        )
    origin = settings.public_origin.strip()
    if origin:
        parts = urlsplit(origin)
        if parts.scheme not in ("http", "https") or not parts.netloc or parts.path not in ("", "/"):
            problems.append("PUBLIC_ORIGIN must look like https://orders.example.com (no path)")
    proxies = _split(settings.forwarded_allow_ips)
    if proxies != ["*"]:
        for entry in proxies:
            if not _is_network(entry):
                problems.append(
                    f"FORWARDED_ALLOW_IPS has {entry!r}, which is not an IP address or network "
                    "(or use * alone to trust every address)"
                )
    if problems:
        raise ConfigError("; ".join(problems) + ".")

    live = connector_settings_set(settings)
    if explicit == "true" and live:
        raise ConfigError(
            "DEMO_MODE=true runs only simulated connectors, but "
            + ", ".join(live)
            + " "
            + ("is" if len(live) == 1 else "are")
            + " set. Remove them, or set DEMO_MODE=false to use them."
        )
    login = login_settings_set(settings)
    if not explicit and settings.demo_mode_inferred and (live or login):
        names = ", ".join(live + login)
        raise ConfigError(
            "Refusing to start: no model, ERP or channel is configured (LLM_PROVIDER, "
            "LLM_API_KEY, ERP_PROVIDER, the WhatsApp variables, WEBFORM_SECRET, "
            f"MAILBOX_WEBHOOK_SECRET), which means demo mode, but {names} "
            + ("is" if len(live + login) == 1 else "are")
            + " set. For a live installation set ERP_PROVIDER and its settings. To run the "
            "demo on purpose, set DEMO_MODE=true (it accepts ADMIN_PASSWORD and SECRET_KEY "
            "but no connector settings)."
        )


def _provider_problems(settings: Settings) -> list[str]:
    from order_desk.connectors.factory import ERP_PROVIDERS
    from order_desk.extraction.factory import PROVIDERS

    problems = []
    for name, value, known in (
        ("ERP_PROVIDER", settings.erp_provider, ERP_PROVIDERS),
        ("LLM_PROVIDER", settings.llm_provider, PROVIDERS),
    ):
        value = value.strip().lower()
        if value and value not in known:
            problems.append(f"Unknown {name} {value!r}; choose one of: {', '.join(known)}")
    return problems


def _split(value: str) -> list[str]:
    return [part.strip() for part in value.split(",") if part.strip()]


def _is_network(value: str) -> bool:
    try:
        ipaddress.ip_network(value)
    except ValueError:
        return False
    return True
