"""Senders are recognised by an index lookup in customer_contacts, with the same results as
comparing the sender with every customer's numbers and addresses one by one."""

import itertools
from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from order_desk.config import Settings
from order_desk.contacts import NATIONAL_PHONE, PHONE, phones_match
from order_desk.db import create_tables, make_engine, make_session_factory
from order_desk.domain import Customer
from order_desk.service.intake import recognise
from order_desk.store import repo
from order_desk.store.tables import CustomerContactRow

NOW = datetime(2026, 12, 18, tzinfo=UTC)

STORED = {
    "intl": ("+972 55-501-0001",),
    "national": ("055-502-0002",),
    "us": ("+1 555 502 0002",),  # same trailing digits as "national"
    "whatsapp_style": ("972555030003",),
    "short_national": ("0 1234567",),  # 7 digits: matches only once a country code completes it
}
SENDERS = [
    "+972555010001",
    "00972 55 501 0001",
    "055-501-0001",
    "0555020002",
    "+972555020002",
    "+15555020002",
    "5555020002",
    "+972 55 503 0003",
    "055-503-0003",
    "+9721234567",
    "01234567",
    "1234",
    "",
    "no digits",
]


@pytest.fixture
def session(tmp_path):
    engine = make_engine(Settings(_env_file=None, data_dir=str(tmp_path)))
    create_tables(engine)
    with make_session_factory(engine)() as s:
        yield s
    engine.dispose()


def _customers(phones: dict[str, tuple[str, ...]], emails=None) -> list[Customer]:
    emails = emails or {}
    return [
        Customer(id=cid, name=cid, phones=p, emails=tuple(emails.get(cid, ())))
        for cid, p in phones.items()
    ]


def _one_by_one(customers: list[Customer], sender: str, country_code: str) -> str | None:
    """How recognise worked before the index: compare with every customer's numbers."""
    found = [
        c.id for c in customers if any(phones_match(sender, p, country_code) for p in c.phones)
    ]
    return found[0] if len(found) == 1 else None


@pytest.mark.parametrize("country_code", ["", "972", "1"])
def test_the_lookup_agrees_with_comparing_one_by_one(session, country_code):
    customers = _customers(STORED)
    repo.replace_customers(session, customers, NOW)
    session.commit()
    for sender in SENDERS:
        expected = _one_by_one(customers, sender, country_code)
        assert recognise(session, sender, country_code) == expected, (sender, country_code)


def test_national_numbers_need_the_country_code_to_match_international_ones(session):
    repo.replace_customers(session, _customers(STORED), NOW)
    session.commit()
    # Without a country code a national number matches only the same national number.
    assert recognise(session, "0555020002") == "national"
    assert recognise(session, "+972555020002") is None
    assert recognise(session, "055-501-0001") is None  # stored internationally
    # With one, both directions complete to E.164.
    assert recognise(session, "+972555020002", "972") == "national"
    assert recognise(session, "055-501-0001", "972") == "intl"
    assert recognise(session, "+15555020002", "972") == "us"


def test_email_addresses_match_without_regard_to_case(session):
    repo.replace_customers(
        session, _customers({"olive": ()}, {"olive": [" Orders@Olive.Example "]}), NOW
    )
    session.commit()
    assert recognise(session, "Olive Orders <ORDERS@olive.example>") == "olive"
    assert recognise(session, "other@olive.example") is None


def test_a_number_two_customers_share_recognises_neither(session):
    repo.replace_customers(
        session, _customers({"a": ("+972555010001",), "b": ("055-501-0001",)}), NOW
    )
    session.commit()
    assert recognise(session, "+972555010001") == "a"  # b's national number is not completed
    assert recognise(session, "+972555010001", "972") is None


def test_the_index_follows_every_customer_sync(session):
    repo.replace_customers(
        session, _customers({"a": ("+972555010001",), "b": ("0555020002",)}), NOW
    )
    session.commit()
    repo.replace_customers(session, _customers({"a": ("+972555090009",)}), NOW)
    session.commit()

    rows = session.execute(
        select(CustomerContactRow.customer_id, CustomerContactRow.kind, CustomerContactRow.value)
    ).all()
    assert rows == [("a", PHONE, "972555090009")]
    assert recognise(session, "+972555010001") is None
    assert recognise(session, "0555020002") is None
    assert recognise(session, "+972555090009") == "a"


def test_contacts_are_stored_normalised(session):
    repo.replace_customers(
        session,
        _customers({"a": ("+972 55-501-0001", "055-502-0002", "", "n/a")}, {"a": ["A@X.Example"]}),
        NOW,
    )
    session.commit()
    rows = set(session.execute(select(CustomerContactRow.kind, CustomerContactRow.value)).all())
    assert rows == {
        (PHONE, "972555010001"),
        (NATIONAL_PHONE, "555020002"),
        ("email", "a@x.example"),
    }


def test_demo_seeding_fills_the_index(demo_env):
    with demo_env.deps.session() as s:
        customers = repo.all_customers(s)
        count = len(s.scalars(select(CustomerContactRow.pk)).all())
    expected = sum(len(set(c.phones)) + len(set(c.emails)) for c in customers)
    assert count == expected and count > 0
    for customer, phone in itertools.islice(((c, p) for c in customers for p in c.phones), 5):
        with demo_env.deps.session() as s:
            assert (
                recognise(s, phone, demo_env.deps.intake_policy.phone_country_code) == customer.id
            )
