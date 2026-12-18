"""Settings read from environment variables. Every value is optional and empty by default."""

from datetime import timedelta
from functools import lru_cache
from typing import Any

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_DEFAULTS = {
    "smtp_port": 587,
    "stock_max_age_minutes": 60,
    "max_line_qty": 1000,
    "webform_require_timestamp": False,
    "mailbox_require_timestamp": False,
    "priority_timeout": 30.0,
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

    llm_provider: str = ""
    llm_model: str = ""
    llm_api_key: str = ""
    llm_base_url: str = ""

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

    whatsapp_verify_token: str = ""
    whatsapp_app_secret: str = ""
    whatsapp_access_token: str = ""
    whatsapp_phone_number_id: str = ""
    whatsapp_graph_version: str = ""
    webform_secret: str = ""
    webform_require_timestamp: bool = False
    mailbox_webhook_secret: str = ""
    mailbox_require_timestamp: bool = False
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_username: str = ""
    smtp_password: str = ""
    smtp_from: str = ""
    smtp_security: str = ""

    stock_max_age_minutes: int = 60
    max_line_qty: int = 1000
    request_id_prefix: str = ""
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
        """True when no model, ERP or channel is configured."""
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
