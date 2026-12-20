"""Inbound webhooks refuse or skip what they cannot store safely; sends report what happened."""

import json
import smtplib
import ssl
import time

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from order_desk.auth import ConfigError
from order_desk.config import Settings
from order_desk.connectors.base import ChannelError
from order_desk.connectors.factory import make_channels
from order_desk.connectors.mailbox import MailboxConnector
from order_desk.connectors.simulated.channels import SimulatedChannel
from order_desk.connectors.webform import WebformConnector, _signing
from order_desk.connectors.whatsapp import WhatsAppConnector
from order_desk.connectors.whatsapp.connector import verify_signature

SECRET = "shared"
WA = dict(verify_token="vt", app_secret="appsecret", access_token="tok", phone_number_id="123")


def mount(connector, prefix):
    got = []
    app = FastAPI()
    app.include_router(connector.router(got.append), prefix=prefix)
    return TestClient(app, raise_server_exceptions=False), got


def signed(client, path, payload, ts=None, raw=None):
    body = raw if raw is not None else json.dumps(payload).encode()
    ts = str(int(time.time())) if ts is None else ts
    headers = {"X-Timestamp": ts, "X-Signature-256": _signing.sign(SECRET, body, ts)}
    return client.post(path, content=body, headers=headers)


def wa_body(messages, phone_number_id="123", contacts=None):
    value = {"metadata": {"phone_number_id": phone_number_id}, "messages": messages}
    if contacts is not None:
        value["contacts"] = contacts
    return json.dumps({"entry": [{"changes": [{"value": value}]}]}).encode()


def wa_post(client, body):
    import hashlib
    import hmac

    sig = "sha256=" + hmac.new(b"appsecret", body, hashlib.sha256).hexdigest()
    return client.post("/w", content=body, headers={"X-Hub-Signature-256": sig})


def text_msg(mid="wamid.1", body="ten cups", **extra):
    return {"from": "972501234567", "id": mid, "timestamp": "1700000000", "type": "text",
            "text": {"body": body}, **extra}  # fmt: skip


# ---------- signatures with non-ASCII characters ----------

NON_ASCII = "sha256=\u00e9".encode("latin-1")


def test_non_ascii_signature_is_401_not_500():
    wa, _ = mount(WhatsAppConnector(**WA), "/w")
    assert (
        wa.post("/w", content=b"{}", headers={"X-Hub-Signature-256": NON_ASCII}).status_code == 401
    )
    form, _ = mount(WebformConnector(SECRET), "/f")
    mail, _ = mount(MailboxConnector(SECRET), "/m")
    for client, path in ((form, "/f"), (mail, "/m")):
        headers = {"X-Signature-256": NON_ASCII, "X-Timestamp": str(int(time.time()))}
        assert client.post(path, content=b"{}", headers=headers).status_code == 401
    assert verify_signature("s", b"{}", "sha256=\u00e9") is False
    assert _signing.verify(SECRET, b"{}", "sha256=\u00e9", None, require_timestamp=False) is False


def test_timestamp_must_be_ascii_digits():
    body = b"{}"
    for ts in ("\u0661\u0667\u0660\u0660\u0660\u0660\u0660\u0660\u0660\u0660", "1_700_000_000"):
        sig = _signing.sign(SECRET, body, ts)
        assert _signing.verify(SECRET, body, sig, ts) is False


def test_timestamp_is_required_by_default():
    body = b"{}"
    assert _signing.verify(SECRET, body, _signing.sign(SECRET, body)) is False
    assert _signing.verify(SECRET, body, _signing.sign(SECRET, body), require_timestamp=False)
    assert Settings(_env_file=None).webform_require_timestamp is True
    assert Settings(_env_file=None).mailbox_require_timestamp is True


# ---------- WhatsApp event types and malformed entries ----------


def test_wa_reactions_system_and_unsupported_are_not_customer_messages():
    client, got = mount(WhatsAppConnector(**WA), "/w")
    events = [
        {"from": "972501234567", "id": "r1", "type": "reaction",
         "reaction": {"message_id": "x", "emoji": "\U0001f44d"}},
        {"from": "972501234567", "id": "s1", "type": "system", "system": {"body": "changed"}},
        {"from": "972501234567", "id": "u1", "type": "unsupported"},
    ]  # fmt: skip
    assert wa_post(client, wa_body(events)).status_code == 200
    assert got == []


def test_wa_button_and_interactive_replies_carry_their_text():
    client, got = mount(WhatsAppConnector(**WA), "/w")
    base = {"from": "972501234567", "timestamp": "1700000000"}
    events = [
        {**base, "id": "b1", "type": "button", "button": {"text": "Yes, confirm", "payload": "Y"}},
        {**base, "id": "i1", "type": "interactive",
         "interactive": {"type": "button_reply", "button_reply": {"id": "1", "title": "Add lids"}}},
        {**base, "id": "i2", "type": "interactive",
         "interactive": {"type": "list_reply", "list_reply": {"id": "2", "title": "Large cups"}}},
    ]  # fmt: skip
    wa_post(client, wa_body(events))
    assert [m.text for m in got] == ["Yes, confirm", "Add lids", "Large cups"]


def test_wa_messages_for_another_number_are_ignored():
    client, got = mount(WhatsAppConnector(**WA), "/w")
    assert wa_post(client, wa_body([text_msg()], phone_number_id="999")).status_code == 200
    assert got == []


def test_wa_malformed_entries_are_skipped_and_the_rest_ingested():
    client, got = mount(WhatsAppConnector(**WA), "/w")
    good = text_msg("wamid.ok")
    payload = {
        "entry": [
            "not a dict",
            {"changes": "nope"},
            {"changes": [None, {"value": "x"}]},
            {
                "changes": [
                    {
                        "value": {
                            "metadata": {"phone_number_id": "123"},
                            "contacts": ["bad", {"wa_id": "1", "profile": "bad"}],
                            "messages": [
                                {**text_msg("wamid.s"), "text": "a string, not an object"},
                                {**text_msg("wamid.t"), "timestamp": "9" * 40},
                                {**text_msg("wamid.long"), "id": "x" * 301},
                                {**text_msg("wamid.f"), "from": "not-a-number"},
                                good,
                            ],
                        }
                    }
                ]
            },
        ]
    }
    resp = wa_post(client, json.dumps(payload).encode())
    assert resp.status_code == 200
    assert [m.external_id for m in got] == ["wamid.s", "wamid.t", "wamid.ok"]
    assert got[0].text == ""  # unreadable text body: an empty message, not a crash


# ---------- WhatsApp sending: not sent versus outcome unknown ----------


def wa_sender(handler, **kw):
    return WhatsAppConnector(
        **WA, client=httpx.Client(transport=httpx.MockTransport(handler)), **kw
    )


def test_wa_connect_error_is_not_sent():
    def down(request):
        raise httpx.ConnectError("refused")

    with pytest.raises(ChannelError) as info:
        wa_sender(down).send("1", "x")
    assert not getattr(info.value, "delivery_unknown", False)


@pytest.mark.parametrize("kind", ["read_timeout", "server_error", "bad_body"])
def test_wa_lost_answer_is_outcome_unknown(kind):
    def handler(request):
        if kind == "read_timeout":
            raise httpx.ReadTimeout("slow")
        if kind == "server_error":
            return httpx.Response(503)
        return httpx.Response(200, text="not json")

    with pytest.raises(ChannelError) as info:
        wa_sender(handler).send("1", "x")
    assert info.value.delivery_unknown is True


def test_wa_rejection_is_not_sent():
    with pytest.raises(ChannelError) as info:
        wa_sender(lambda r: httpx.Response(400, json={"error": {"message": "bad"}})).send("1", "x")
    assert not getattr(info.value, "delivery_unknown", False)


def test_wa_template_message_payload():
    seen = {}

    def handler(request):
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"messages": [{"id": "wamid.T"}]})

    conn = wa_sender(handler, confirmation_template="order_number", template_language="he")
    assert conn.send_order_number("972501234567", "SO-77") == "wamid.T"
    assert seen["body"] == {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": "972501234567",
        "type": "template",
        "template": {
            "name": "order_number",
            "language": {"code": "he"},
            "components": [{"type": "body", "parameters": [{"type": "text", "text": "SO-77"}]}],
        },
    }
    with pytest.raises(ChannelError, match="template"):
        wa_sender(handler).send_order_number("1", "SO-1")


def test_simulated_whatsapp_sends_template_messages():
    assert SimulatedChannel("whatsapp").send_order_number("1", "SO-1").startswith("sim-")
    assert SimulatedChannel("whatsapp").confirmation_template
    assert not SimulatedChannel("email").confirmation_template


# ---------- Mailbox: sender address, lengths and authentication ----------

MAIL = {"message_id": "<m1@example.com>", "from": "buyer@example.com", "text": "20 lids"}


@pytest.mark.parametrize(
    "sender",
    [
        "victim@example.com, attacker@example.net",
        "Victim <victim@example.com>, attacker@example.net",
        "victim@example.com attacker@example.net",
        "not an address",
    ],
)
def test_mail_from_must_be_exactly_one_address(sender):
    client, got = mount(MailboxConnector(SECRET), "/m")
    assert signed(client, "/m", {**MAIL, "from": sender}).status_code == 400
    assert got == []


def test_mail_from_with_display_name_is_reduced_to_the_address():
    client, got = mount(MailboxConnector(SECRET), "/m")
    signed(client, "/m", {**MAIL, "from": "Buyer <buyer@example.com>"})
    assert got[0].sender == "buyer@example.com"


@pytest.mark.parametrize(
    "extra",
    [{"message_id": "<" + "a" * 300 + "@x>"}, {"thread_id": "t" * 501}],
)
def test_mail_overlong_ids_are_refused(extra):
    client, got = mount(MailboxConnector(SECRET), "/m")
    assert signed(client, "/m", {**MAIL, **extra}).status_code == 400
    assert got == []


@pytest.mark.parametrize(
    "extra,verified",
    [
        ({}, False),
        ({"auth": {"spf": "pass", "dkim": "pass"}}, False),
        ({"auth": {"dmarc": "fail"}}, False),
        ({"authenticated": "true"}, False),  # a string is not the boolean true
        ({"auth": {"dmarc": "PASS"}}, True),
        ({"authenticated": True}, True),
    ],
)
def test_mail_sender_is_verified_only_on_dmarc_pass(extra, verified):
    client, got = mount(MailboxConnector(SECRET), "/m")
    signed(client, "/m", {**MAIL, **extra})
    assert got[0].sender_verified is verified


def test_mail_trusted_relay_verifies_every_sender():
    client, got = mount(MailboxConnector(SECRET, trust_sender=True), "/m")
    signed(client, "/m", MAIL)
    assert got[0].sender_verified is True


# ---------- Website form: field checks ----------


@pytest.mark.parametrize(
    "extra",
    [
        {"email": "a@example.com, b@example.com"},
        {"email": "x" * 400 + "@example.com"},
        {"email": "", "phone": "1" * 40},
        {"email": "", "phone": "call me"},
    ],
)
def test_form_bad_contact_details_are_400(extra):
    client, got = mount(WebformConnector(SECRET), "/f")
    payload = {"email": "a@example.com", "message": "hi", **extra}
    assert signed(client, "/f", payload).status_code == 400
    assert got == []


def test_form_overlong_reference_still_gives_a_short_id():
    client, got = mount(WebformConnector(SECRET), "/f")
    signed(client, "/f", {"email": "a@example.com", "message": "hi", "reference": "r" * 1000})
    assert len(got[0].external_id) <= 300


# ---------- SMTP: TLS verification and clear-text logins ----------


class RecordingSMTP:
    instances: list = []
    disconnect_on = ""

    def __init__(self, host, port, timeout=None, context=None):
        self.context, self.tls_context, self.calls = context, None, []
        RecordingSMTP.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def starttls(self, context=None):
        self.tls_context = context
        if RecordingSMTP.disconnect_on == "starttls":
            raise smtplib.SMTPServerDisconnected("gone")

    def login(self, user, password):
        self.calls.append("login")

    def send_message(self, msg):
        if RecordingSMTP.disconnect_on == "send":
            raise smtplib.SMTPServerDisconnected("gone")
        self.calls.append(("send", msg["To"]))


def mailer(security="starttls", host="smtp.example.com", user="u"):
    RecordingSMTP.instances, RecordingSMTP.disconnect_on = [], ""
    return MailboxConnector(
        SECRET,
        smtp_host=host,
        smtp_username=user,
        smtp_password="p",
        from_address="orders@example.com",
        security=security,
        smtp_factory=RecordingSMTP,
    )


def _verifying(context):
    return (
        isinstance(context, ssl.SSLContext)
        and context.verify_mode == ssl.CERT_REQUIRED
        and context.check_hostname
    )


def test_starttls_and_ssl_verify_the_certificate():
    mailer("starttls").send("b@example.com", "hi")
    assert _verifying(RecordingSMTP.instances[0].tls_context)
    mailer("ssl").send("b@example.com", "hi")
    assert _verifying(RecordingSMTP.instances[0].context)


def test_no_tls_with_a_login_is_refused_unless_local():
    with pytest.raises(ValueError, match="clear text"):
        mailer("none", host="smtp.example.com")
    mailer("none", host="localhost").send("b@example.com", "hi")
    mailer("none", host="::1").send("b@example.com", "hi")
    mailer("none", host="smtp.example.com", user="").send("b@example.com", "hi")  # no login
    settings = Settings(
        _env_file=None,
        mailbox_webhook_secret="s",
        smtp_host="smtp.example.com",
        smtp_username="u",
        smtp_security="none",
    )
    with pytest.raises(ConfigError, match="clear text"):
        make_channels(settings)


def test_send_to_several_addresses_is_refused():
    with pytest.raises(ChannelError, match="exactly one"):
        mailer().send("a@example.com, b@example.com", "hi")
    assert RecordingSMTP.instances == []


def test_smtp_disconnect_while_sending_is_outcome_unknown():
    conn = mailer()
    RecordingSMTP.disconnect_on = "send"
    with pytest.raises(ChannelError) as info:
        conn.send("b@example.com", "hi")
    assert info.value.delivery_unknown is True
    RecordingSMTP.disconnect_on = "starttls"
    with pytest.raises(ChannelError) as info:
        conn.send("b@example.com", "hi")
    assert not getattr(info.value, "delivery_unknown", False)


# ---------- Factory wiring ----------


def test_factory_passes_new_settings():
    settings = Settings(
        _env_file=None,
        whatsapp_verify_token="v",
        whatsapp_app_secret="a",
        whatsapp_access_token="t",
        whatsapp_phone_number_id="1",
        whatsapp_confirmation_template="order_number",
        mailbox_webhook_secret="s",
        mailbox_trust_sender=True,
        webform_secret="w",
    )
    channels = make_channels(settings)
    assert channels["whatsapp"].confirmation_template == "order_number"
    assert channels["email"]._trust_sender is True
    assert channels["email"]._require_timestamp is True
    assert channels["web"]._require_timestamp is True
