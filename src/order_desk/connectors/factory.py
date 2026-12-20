"""Build the ERP connector, the channel connectors and the extractor from Settings.

Outside demo mode an ERP is required, because nothing can be priced without one. A model or
a channel may be missing: that part is simply off. Nothing here calls a remote system.
"""

from dataclasses import dataclass, field
from datetime import timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from order_desk.auth import ConfigError
from order_desk.config import Settings
from order_desk.connectors.base import ChannelConnector, ErpConnector
from order_desk.extraction.base import Extractor
from order_desk.extraction.factory import make_extractor

ERP_PROVIDERS = ("priority",)


@dataclass
class Connectors:
    erp: ErpConnector
    erp_name: str
    channels: dict[str, ChannelConnector] = field(default_factory=dict)
    extractor: Extractor | None = None
    # Channels whose webhook routes are mounted under /webhooks/<channel>.
    webhooks: dict[str, ChannelConnector] = field(default_factory=dict)


def make_erp(settings: Settings) -> ErpConnector:
    provider = settings.erp_provider.strip().lower()
    if not provider:
        raise ConfigError(
            "Refusing to start outside demo mode: ERP_PROVIDER must be set, because the "
            "order desk cannot price or create orders without an ERP. Choose one of: "
            + ", ".join(ERP_PROVIDERS)
            + "."
        )
    if provider == "priority":
        return _priority(settings)
    raise ConfigError(
        f"Unknown ERP_PROVIDER {provider!r}; choose one of: {', '.join(ERP_PROVIDERS)}."
    )


def _priority(settings: Settings) -> ErpConnector:
    from order_desk.connectors.priority import PriorityClient, PriorityConnector

    problems = []
    if not settings.priority_base_url.strip():
        problems.append("PRIORITY_BASE_URL must be set")
    has_login = settings.priority_username and settings.priority_password
    if not (settings.priority_token or has_login):
        problems.append("PRIORITY_TOKEN, or PRIORITY_USERNAME and PRIORITY_PASSWORD, must be set")
    if problems:
        raise ConfigError(
            "Refusing to start with ERP_PROVIDER=priority: " + "; ".join(problems) + "."
        )
    client = PriorityClient(
        settings.priority_base_url.strip(),
        settings.priority_username,
        settings.priority_password,
        token=settings.priority_token,
        app_id=settings.priority_app_id,
        app_key=settings.priority_app_key,
        timeout=settings.priority_timeout,
    )
    options: dict = {}
    if settings.priority_reference_field:
        options["reference_field"] = settings.priority_reference_field
    if settings.priority_base_price_list:
        options["base_price_list"] = settings.priority_base_price_list
    if settings.priority_warehouses.strip():
        options["warehouses"] = tuple(
            w.strip() for w in settings.priority_warehouses.split(",") if w.strip()
        )
    if settings.priority_part_filter:
        options["part_filter"] = settings.priority_part_filter
    if settings.priority_currency:
        options["currency"] = settings.priority_currency
    if settings.priority_order_stock_lag_hours < 0:
        raise ConfigError("PRIORITY_ORDER_STOCK_LAG_HOURS must not be negative.")
    options["order_stock_lag"] = timedelta(hours=settings.priority_order_stock_lag_hours)
    zone = settings.priority_timezone.strip()
    if zone:
        try:
            options["timezone"] = ZoneInfo(zone)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ConfigError(
                f"PRIORITY_TIMEZONE {zone!r} is not a known time zone (use a name such as "
                "Asia/Jerusalem or Europe/London)."
            ) from exc
    key = tuple(k.strip() for k in settings.priority_stock_key.split(",") if k.strip())
    if key:
        options["stock_key"] = key
    return PriorityConnector(client, **options)


def make_channels(settings: Settings) -> dict[str, ChannelConnector]:
    """Each channel is on only when its settings are present."""
    channels: dict[str, ChannelConnector] = {}
    whatsapp = (
        settings.whatsapp_verify_token,
        settings.whatsapp_app_secret,
        settings.whatsapp_access_token,
        settings.whatsapp_phone_number_id,
    )
    if all(v.strip() for v in whatsapp):
        from order_desk.connectors.whatsapp.connector import (
            DEFAULT_GRAPH_VERSION,
            WhatsAppConnector,
        )

        channels["whatsapp"] = WhatsAppConnector(
            *whatsapp,
            graph_version=settings.whatsapp_graph_version or DEFAULT_GRAPH_VERSION,
            confirmation_template=settings.whatsapp_confirmation_template,
            template_language=settings.whatsapp_template_language,
        )
    elif any(v.strip() for v in whatsapp):
        raise ConfigError(
            "WhatsApp needs all of WHATSAPP_VERIFY_TOKEN, WHATSAPP_APP_SECRET, "
            "WHATSAPP_ACCESS_TOKEN and WHATSAPP_PHONE_NUMBER_ID."
        )
    if settings.webform_secret.strip():
        from order_desk.connectors.webform.connector import WebformConnector

        channels["web"] = WebformConnector(
            settings.webform_secret, require_timestamp=settings.webform_require_timestamp
        )
    if settings.mailbox_webhook_secret.strip():
        from order_desk.connectors.mailbox.connector import MailboxConnector

        security = settings.smtp_security.strip().lower() or "starttls"
        if security not in ("starttls", "ssl", "none"):
            raise ConfigError("SMTP_SECURITY must be starttls, ssl or none.")
        try:
            channels["email"] = MailboxConnector(
                settings.mailbox_webhook_secret,
                smtp_host=settings.smtp_host,
                smtp_port=settings.smtp_port,
                smtp_username=settings.smtp_username,
                smtp_password=settings.smtp_password,
                from_address=settings.smtp_from,
                security=security,
                require_timestamp=settings.mailbox_require_timestamp,
                trust_sender=settings.mailbox_trust_sender,
            )
        except ValueError as exc:
            raise ConfigError(f"Mailbox configuration: {exc}.") from exc
    return channels


def make_model(settings: Settings) -> Extractor | None:
    """None when no provider is set; drafting is then off and the clerk adds lines."""
    if not settings.llm_provider.strip():
        return None
    try:
        return make_extractor(
            settings.llm_provider,
            settings.llm_model,
            settings.llm_api_key,
            settings.llm_base_url,
            token_limit_param=settings.llm_token_limit_param.strip(),
        )
    except ValueError as exc:
        raise ConfigError(f"Model configuration: {exc}.") from exc


def build_connectors(settings: Settings) -> Connectors:
    """Real connectors from Settings. Demo mode is wired in `order_desk.service.demo`."""
    channels = make_channels(settings)
    return Connectors(
        erp=make_erp(settings),
        erp_name=settings.erp_provider.strip().lower(),
        channels=channels,
        extractor=make_model(settings),
        webhooks=dict(channels),
    )
