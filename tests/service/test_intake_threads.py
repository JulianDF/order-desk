"""Which request a message belongs to, website form identities, and database errors."""

from datetime import UTC, datetime

import pytest
from desk_helpers import CARMEL_PHONE, OLIVE_EMAIL, message, receive
from sqlalchemy.exc import IntegrityError

from fakes import FakeExtractor, line
from order_desk.extraction.base import Draft
from order_desk.service import actions, intake
from order_desk.service.views import request_detail
from order_desk.store.tables import RequestRow

FIRST = "Two cartons of the 350 ml cups and some forks"
REPLY = "Five cartons of forks, please"


def _deps(make_deps):
    return make_deps(
        FakeExtractor(
            {
                FIRST: Draft(
                    [line("CUP-350", 2), line("FORK-B", None, certain=False)],
                    clarification="How many forks?",
                ),
                REPLY: Draft([line("CUP-350", 2), line("FORK-B", 5)]),
            }
        )
    )


def test_same_customer_on_another_channel_is_not_a_reply(make_deps):
    deps = _deps(make_deps)
    rid = receive(deps, message(FIRST, CARMEL_PHONE, "whatsapp", ext="m1"))
    actions.send_clarification(deps, rid)
    # The same customer account, but by email: a new request, not the awaited reply.
    other = receive(deps, message(REPLY, "orders@carmel.example", "email", ext="m2"))
    assert other != rid
    assert request_detail(deps, rid)["status"] == "waiting"


def test_email_on_another_thread_is_not_a_reply(make_deps):
    deps = _deps(make_deps)
    rid = receive(deps, message(FIRST, OLIVE_EMAIL, "email", ext="e1"))
    actions.send_clarification(deps, rid)
    other = receive(deps, message(REPLY, OLIVE_EMAIL, "email", ext="e2"))  # its own thread
    assert other != rid
    with deps.session() as s:
        thread = s.get(RequestRow, rid).thread
    same = message(REPLY, OLIVE_EMAIL, "email", ext="e3")
    same.thread = thread
    assert receive(deps, same) == rid


def test_email_reply_to_the_answer_of_a_website_request_is_a_reply(make_deps, channels):
    deps = _deps(make_deps)
    rid = receive(deps, message(FIRST, OLIVE_EMAIL, "web", ext="form-1"))
    actions.send_clarification(deps, rid)  # goes by email, on a new thread
    sent_id = "email-out-1"
    assert channels["email"].sent[-1][0] == OLIVE_EMAIL
    reply = message(REPLY, f"Olive <{OLIVE_EMAIL}>", "email", ext="e9")
    reply.thread = f"<{sent_id}>"
    assert receive(deps, reply) == rid
    assert request_detail(deps, rid)["status"] == "open"


def test_website_form_identity_is_only_a_suggestion(make_deps):
    deps = _deps(make_deps)
    rid = receive(deps, message(FIRST, OLIVE_EMAIL, "web", ext="form-2"))
    d = request_detail(deps, rid)
    assert d["customer"] is None and d["suggested_customer"]["id"] == "olive"
    assert d["checks"][0] == "Identify the customer" and d["prices_basis"] == "list"
    actions.pick_customer(deps, rid, "olive")
    d = request_detail(deps, rid)
    assert d["customer"]["id"] == "olive" and d["suggested_customer"] is None
    assert d["prices_basis"] == "customer"


def test_database_error_that_is_not_a_redelivery_is_raised(make_deps):
    deps = _deps(make_deps)
    now = datetime.now(UTC)
    with deps.session() as s:  # an id the running number will hand out next
        s.add(
            RequestRow(
                id="R-1001",
                channel="whatsapp",
                sender="x",
                sender_key="x",
                received_at=now,
                created_at=now,
                updated_at=now,
            )
        )
        s.commit()
    with pytest.raises(IntegrityError):
        intake.ingest(deps, message(FIRST, ext="new-1"))
