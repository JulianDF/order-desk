"""Phone numbers and email addresses in comparable form.

Customers' contacts are stored normalised in the customer_contacts table (see
store.tables.CustomerContactRow), so a sender is recognised with an index lookup. A number
stored in national form (leading 0) cannot be brought to E.164 when it is written, because
the default country code is a setting that may change; it is kept as its national digits
under its own kind, and the lookup completes it with the country code in force.
"""

import re
from collections.abc import Iterable

MIN_PHONE_DIGITS = 8

EMAIL = "email"
PHONE = "phone"  # E.164 digits, no "+"
NATIONAL_PHONE = "national_phone"  # national digits without the leading zeros


def phone_digits(value: str) -> str:
    """Digits only, without an international "00" prefix."""
    digits = re.sub(r"\D", "", value)
    return digits[2:] if digits.startswith("00") else digits


def international_digits(value: str, country_code: str = "") -> str | None:
    """The number as E.164 digits (country code first, no "+"), or None when that cannot be
    known: a national number (leading 0) and no default country code configured.

    "+972 55-501-0001", "00972555010001" and "972555010001" (how WhatsApp writes senders)
    are international. "055-501-0001" is national and becomes 972555010001 with code 972.
    """
    text = value.strip()
    digits = re.sub(r"\D", "", text)
    if not digits:
        return None
    if text.startswith("+"):
        return digits
    if digits.startswith("00"):
        return digits[2:]
    if digits.startswith("0"):
        return country_code + digits.lstrip("0") if country_code else None
    return digits


def phones_match(a: str, b: str, country_code: str = "") -> bool:
    """The same phone number written in different formats.

    Both are brought to E.164 and compared for equality. A national number (leading 0) is
    completed with `country_code`; without one it matches only another national number with
    the same digits, never an international one, because the country it belongs to is not
    known (a "+1" number can end with the same digits as a national one).
    """
    ia, ib = international_digits(a, country_code), international_digits(b, country_code)
    if ia is not None and ib is not None:
        return ia == ib and len(ia) >= MIN_PHONE_DIGITS
    if ia is None and ib is None:
        na, nb = phone_digits(a).lstrip("0"), phone_digits(b).lstrip("0")
        return na == nb and len(na) >= MIN_PHONE_DIGITS
    return False


def stored_phone(phone: str) -> tuple[str, str] | None:
    """(kind, value) under which a customer's phone number is stored; None without digits.
    The minimum length is checked at lookup, where the country code is known."""
    international = international_digits(phone)
    if international is not None:
        return PHONE, international
    national = phone_digits(phone).lstrip("0")
    return (NATIONAL_PHONE, national) if national else None


def stored_email(address: str) -> tuple[str, str] | None:
    value = str(address).strip().lower()
    return (EMAIL, value) if value else None


def contact_keys(phones: Iterable[str], emails: Iterable[str]) -> set[tuple[str, str]]:
    """Every (kind, value) a customer with these phones and addresses is found under."""
    keys = {stored_phone(str(p)) for p in phones} | {stored_email(str(e)) for e in emails}
    keys.discard(None)
    return keys  # type: ignore[return-value]


def phone_lookup_keys(sender: str, country_code: str = "") -> set[tuple[str, str]]:
    """The stored (kind, value) pairs that `phones_match(sender, stored, country_code)`
    accepts, so the lookup has exactly the semantics of comparing one by one."""
    international = international_digits(sender, country_code)
    if international is None:  # national, and no country code to complete it with
        national = phone_digits(sender).lstrip("0")
        return {(NATIONAL_PHONE, national)} if len(national) >= MIN_PHONE_DIGITS else set()
    if len(international) < MIN_PHONE_DIGITS:
        return set()
    keys = {(PHONE, international)}
    if country_code and international.startswith(country_code):
        # A number stored in national form, completed with the same country code.
        keys.add((NATIONAL_PHONE, international[len(country_code) :]))
    return keys
