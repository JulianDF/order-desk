import hashlib
import hmac
import json
import smtplib
import time
from datetime import UTC, datetime

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from order_desk.connectors.base import ChannelError
from order_desk.connectors.mailbox import MailboxConnector
from order_desk.connectors.webform import WebformConnector, _signing
from order_desk.connectors.whatsapp import WhatsAppConnector


def mount(connector, prefix):
    got = []
    app = FastAPI()
    app.include_router(connector.router(got.append), prefix=prefix)
    return TestClient(app), got


def hub_sig(secret, body):
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


# ---------- WhatsApp ----------

WA = dict(verify_token="vt", app_secret="appsecret", access_token="tok", phone_number_id="123")


def wa_payload(messages=None, statuses=None, contacts=None):
    value = {"messaging_product": "whatsapp", "metadata": {"phone_number_id": "123"}}
    if messages is not None:
        value["messages"] = messages
    if statuses is not None:
        value["statuses"] = statuses
    if contacts is not None:
        value["contacts"] = contacts
    return json.dumps(
        {
            "object": "whatsapp_business_account",
            "entry": [{"id": "1", "changes": [{"field": "messages", "value": value}]}],
        }
    ).encode()


def wa_post(client, body, sig="auto"):
    headers = {"Content-Type": "application/json"}
    if sig == "auto":
        headers["X-Hub-Signature-256"] = hub_sig("appsecret", body)
    elif sig:
        headers["X-Hub-Signature-256"] = sig
    return client.post("/webhooks/whatsapp", content=body, headers=headers)


TEXT = {
    "from": "972501234567",
    "id": "wamid.A",
    "timestamp": "1700000000",
    "type": "text",
    "text": {"body": "five packs of forks"},
}
CONTACTS = [{"wa_id": "972501234567", "profile": {"name": "Dana"}}]


def test_wa_handshake_ok_and_wrong_token():
    client, _ = mount(WhatsAppConnector(**WA), "/webhooks/whatsapp")
    base = {"hub.mode": "subscribe", "hub.challenge": "42"}
    ok = client.get("/webhooks/whatsapp", params={**base, "hub.verify_token": "vt"})
    assert ok.status_code == 200 and ok.text == "42"
    bad = client.get("/webhooks/whatsapp", params={**base, "hub.verify_token": "no"})
    assert bad.status_code == 403


def test_wa_valid_text_message():
    client, got = mount(WhatsAppConnector(**WA), "/webhooks/whatsapp")
    resp = wa_post(client, wa_payload([TEXT], contacts=CONTACTS))
    assert resp.status_code == 200
    assert len(got) == 1
    m = got[0]
    assert (m.channel, m.external_id, m.sender, m.text, m.sender_name, m.thread) == (
        "whatsapp",
        "wamid.A",
        "972501234567",
        "five packs of forks",
        "Dana",
        "972501234567",
    )
    assert m.received_at == datetime.fromtimestamp(1700000000, UTC)


@pytest.mark.parametrize("sig", [None, "", "sha256=deadbeef", "nothex"])
def test_wa_bad_signature(sig):
    client, got = mount(WhatsAppConnector(**WA), "/webhooks/whatsapp")
    assert wa_post(client, wa_payload([TEXT]), sig=sig).status_code == 401
    assert got == []


def test_wa_wrong_secret():
    client, got = mount(WhatsAppConnector(**WA), "/webhooks/whatsapp")
    body = wa_payload([TEXT])
    assert wa_post(client, body, sig=hub_sig("other", body)).status_code == 401
    assert got == []


def test_wa_signature_is_over_raw_bytes():
    client, got = mount(WhatsAppConnector(**WA), "/webhooks/whatsapp")
    body = wa_payload([TEXT])
    reformatted = json.dumps(json.loads(body), indent=2).encode()
    assert wa_post(client, reformatted, sig=hub_sig("appsecret", body)).status_code == 401
    assert got == []


def test_wa_status_only_ingests_nothing():
    client, got = mount(WhatsAppConnector(**WA), "/webhooks/whatsapp")
    resp = wa_post(client, wa_payload(statuses=[{"id": "wamid.A", "status": "read"}]))
    assert resp.status_code == 200 and got == []


def test_wa_non_text_is_described():
    client, got = mount(WhatsAppConnector(**WA), "/webhooks/whatsapp")
    img = {
        "from": "972501234567",
        "id": "wamid.B",
        "timestamp": "1700000001",
        "type": "image",
        "image": {"id": "m1", "caption": "our shelf"},
    }
    audio = {
        "from": "972501234567",
        "id": "wamid.C",
        "timestamp": "1700000002",
        "type": "audio",
        "audio": {"id": "m2"},
    }
    wa_post(client, wa_payload([img, audio]))
    assert [m.text for m in got] == ["[image received] our shelf", "[audio received]"]


def test_wa_redelivery_same_external_id():
    client, got = mount(WhatsAppConnector(**WA), "/webhooks/whatsapp")
    body = wa_payload([TEXT])
    wa_post(client, body)
    wa_post(client, body)
    assert [m.external_id for m in got] == ["wamid.A", "wamid.A"]


def wa_send_connector(handler):
    return WhatsAppConnector(**WA, client=httpx.Client(transport=httpx.MockTransport(handler)))


def test_wa_send_success():
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        seen["auth"] = request.headers["authorization"]
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"messages": [{"id": "wamid.OUT"}]})

    assert wa_send_connector(handler).send("972501234567", "Order 77") == "wamid.OUT"
    assert seen["url"] == "https://graph.facebook.com/v27.0/123/messages"
    assert seen["auth"] == "Bearer tok"
    assert seen["body"]["to"] == "972501234567"
    assert seen["body"]["text"] == {"body": "Order 77"}


def test_wa_send_errors():
    rejected = httpx.Response(400, json={"error": {"message": "window closed"}})
    err = wa_send_connector(lambda r: rejected)
    with pytest.raises(ChannelError, match="window closed"):
        err.send("1", "x")

    def boom(request):
        raise httpx.ConnectError("down")

    with pytest.raises(ChannelError):
        wa_send_connector(boom).send("1", "x")
    with pytest.raises(ChannelError):
        wa_send_connector(lambda r: httpx.Response(200, json={})).send("1", "x")


# ---------- Webform and mailbox (shared signing) ----------

SECRET = "shared"


def signed_post(client, path, body, secret=SECRET, ts="now", sig="auto"):
    headers = {"Content-Type": "application/json"}
    if ts == "now":
        ts = int(time.time())
    if ts is not None:
        headers["X-Timestamp"] = str(ts)
    if sig == "auto":
        headers["X-Signature-256"] = _signing.sign(secret, body, None if ts is None else str(ts))
    elif sig:
        headers["X-Signature-256"] = sig
    return client.post(path, content=body, headers=headers)


FORM = {
    "name": "Dana",
    "email": "dana@example.com",
    "message": "ten cups",
    "reference": "ref-1",
    "submitted_at": "2026-12-01T10:00:00Z",
}


def form_client(**kw):
    return mount(WebformConnector(SECRET, **kw), "/webhooks/web")


def test_form_valid():
    client, got = form_client()
    assert signed_post(client, "/webhooks/web", json.dumps(FORM).encode()).status_code == 200
    assert len(got) == 1
    m = got[0]
    assert m.external_id.startswith("web-") and len(m.external_id) <= 300
    assert (m.channel, m.sender, m.text, m.sender_name, m.thread) == (
        "web",
        "dana@example.com",
        "ten cups",
        "Dana",
        "",
    )
    assert m.received_at == datetime(2026, 12, 1, 10, 0, tzinfo=UTC)


def test_form_hash_id_is_stable():
    client, got = form_client()
    body = json.dumps({"email": "a@example.com", "message": "hi"}).encode()
    ts = int(time.time())
    signed_post(client, "/webhooks/web", body, ts=ts)
    signed_post(client, "/webhooks/web", body, ts=ts)
    assert got[0].external_id == got[1].external_id and got[0].external_id.startswith("web-")


def test_identical_submissions_at_different_times_are_both_taken_in():
    client, got = form_client()
    body = json.dumps({"email": "a@example.com", "message": "hi"}).encode()
    now = int(time.time())
    signed_post(client, "/webhooks/web", body, ts=now - 30)
    signed_post(client, "/webhooks/web", body, ts=now)
    assert got[0].external_id != got[1].external_id


def test_form_reference_is_namespaced_by_sender():
    client, got = form_client()
    for email in ("a@example.com", "b@example.com", "a@example.com"):
        payload = {"email": email, "message": "hi", "reference": "1"}
        signed_post(client, "/webhooks/web", json.dumps(payload).encode())
    a1, b, a2 = (m.external_id for m in got)
    assert a1 != b and a1 == a2  # another visitor cannot reuse a's reference


@pytest.mark.parametrize("kind", ["missing", "empty", "wrong_secret", "garbage"])
def test_form_bad_signature(kind):
    client, got = form_client()
    body = json.dumps(FORM).encode()
    kwargs = {
        "missing": dict(sig=None),
        "empty": dict(sig=""),
        "wrong_secret": dict(secret="other"),
        "garbage": dict(sig="sha256=00"),
    }[kind]
    assert signed_post(client, "/webhooks/web", body, **kwargs).status_code == 401
    assert got == []


def test_form_signature_over_raw_bytes():
    client, got = form_client()
    body = json.dumps(FORM).encode()
    spaced = json.dumps(FORM, indent=2).encode()
    sig = _signing.sign(SECRET, body)
    assert signed_post(client, "/webhooks/web", spaced, sig=sig).status_code == 401
    assert got == []


def test_form_validation_errors():
    client, got = form_client()
    for payload in ({"email": "a@example.com"}, {"message": "x"}):
        assert signed_post(client, "/webhooks/web", json.dumps(payload).encode()).status_code == 400
    assert got == []


def test_timestamp_replay_protection():
    client, got = form_client()  # required by default
    body = json.dumps(FORM).encode()
    assert signed_post(client, "/webhooks/web", body, ts=None).status_code == 401
    assert signed_post(client, "/webhooks/web", body, ts=int(time.time()) - 600).status_code == 401
    assert got == []
    assert signed_post(client, "/webhooks/web", body, ts=int(time.time())).status_code == 200
    assert len(got) == 1


def test_timestamp_is_signed():
    client, got = form_client()
    body = json.dumps(FORM).encode()
    ts = int(time.time())
    sig_for_other_ts = _signing.sign(SECRET, body, str(ts - 1))
    resp = signed_post(client, "/webhooks/web", body, ts=ts, sig=sig_for_other_ts)
    assert resp.status_code == 401
    assert got == []


def test_form_send_raises():
    with pytest.raises(ChannelError, match="email"):
        WebformConnector(SECRET).send("a@example.com", "x")


MAIL = {
    "message_id": "<m1@example.com>",
    "from": "buyer@example.com",
    "from_name": "Buyer",
    "subject": "Order",
    "text": "20 lids",
    "references": "<root@example.com> <m0@example.com>",
    "received_at": "2026-12-02T08:30:00+00:00",
}


def mail_client(**kw):
    return mount(MailboxConnector(SECRET, **kw), "/webhooks/email")


def test_mail_valid_and_thread_choice():
    client, got = mail_client()
    assert signed_post(client, "/webhooks/email", json.dumps(MAIL).encode()).status_code == 200
    m = got[0]
    assert (m.channel, m.external_id, m.sender, m.sender_name, m.subject, m.text) == (
        "email",
        "<m1@example.com>",
        "buyer@example.com",
        "Buyer",
        "Order",
        "20 lids",
    )
    assert m.thread == "<root@example.com>"
    assert m.received_at == datetime(2026, 12, 2, 8, 30, tzinfo=UTC)
    for extra, expected in (
        ({"thread_id": "T9"}, "T9"),
        ({"references": None, "in_reply_to": "<p@x.com>"}, "<p@x.com>"),
        ({"references": None}, "<m1@example.com>"),
    ):
        signed_post(client, "/webhooks/email", json.dumps({**MAIL, **extra}).encode())
        assert got[-1].thread == expected


def test_mail_bad_signature_and_raw_bytes():
    client, got = mail_client()
    body = json.dumps(MAIL).encode()
    assert signed_post(client, "/webhooks/email", body, secret="nope").status_code == 401
    assert signed_post(client, "/webhooks/email", body, sig=None).status_code == 401
    spaced = json.dumps(MAIL, indent=1).encode()
    assert (
        signed_post(client, "/webhooks/email", spaced, sig=_signing.sign(SECRET, body)).status_code
        == 401
    )
    assert got == []


def test_mail_redelivery_same_id():
    client, got = mail_client()
    body = json.dumps(MAIL).encode()
    signed_post(client, "/webhooks/email", body)
    signed_post(client, "/webhooks/email", body)
    assert got[0].external_id == got[1].external_id


class FakeSMTP:
    instances: list = []
    fail = False

    def __init__(self, host, port, timeout=None, context=None):
        self.host, self.port, self.context = host, port, context
        self.calls, self.sent = [], []
        FakeSMTP.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def starttls(self, context=None):
        self.calls.append("starttls")
        self.starttls_context = context

    def login(self, user, password):
        self.calls.append(("login", user, password))

    def send_message(self, msg):
        if FakeSMTP.fail:
            raise smtplib.SMTPRecipientsRefused({})
        self.sent.append(msg)


def smtp_connector(host="smtp.example.com", **kw):
    FakeSMTP.instances, FakeSMTP.fail = [], False
    return MailboxConnector(
        SECRET,
        smtp_host=host,
        smtp_port=587,
        smtp_username="u",
        smtp_password="p",
        from_address="orders@example.com",
        smtp_factory=FakeSMTP,
        **kw,
    )


def test_smtp_threading_headers():
    mid = smtp_connector().send("buyer@example.com", "Order 77 created", thread="root@example.com")
    smtp = FakeSMTP.instances[0]
    msg = smtp.sent[0]
    assert msg["In-Reply-To"] == "<root@example.com>"
    assert msg["References"] == "<root@example.com>"
    assert msg["To"] == "buyer@example.com" and msg["Message-ID"] == mid
    assert "Order 77 created" in msg.get_content()
    assert smtp.calls == ["starttls", ("login", "u", "p")]


def test_smtp_no_thread_and_no_tls():
    smtp_connector(host="127.0.0.1", security="none").send("b@example.com", "hi")
    msg = FakeSMTP.instances[0].sent[0]
    assert msg["In-Reply-To"] is None
    assert "starttls" not in FakeSMTP.instances[0].calls


def test_smtp_errors():
    conn = smtp_connector()
    FakeSMTP.fail = True
    with pytest.raises(ChannelError):
        conn.send("b@example.com", "x")
    with pytest.raises(ChannelError):
        MailboxConnector(SECRET).send("b@example.com", "x")
