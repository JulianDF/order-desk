"""Longest values the store keeps for an inbound message's identifying fields.

They match the column sizes in `order_desk.store.tables`. A connector refuses a longer id,
thread or address with 400 (a value cut short would no longer identify the message or the
thread), and the intake step shortens display text such as the sender's name.
"""

import hashlib
import ipaddress
from email.utils import getaddresses

MAX_EXTERNAL_ID = 300  # messages.external_id
MAX_SENDER = 320  # requests.sender, requests.sender_key, messages.address
MAX_THREAD = 500  # requests.thread
MAX_SENDER_NAME = 200  # requests.sender_name
MAX_PHONE = 32  # longest phone number text a form or channel may send


def single_address(value: str) -> str:
    """The one email address in `value`, or "" when it holds none, several, or a malformed one.

    "Name <a@example.com>" gives "a@example.com". "a@example.com, b@example.com" gives "",
    so a reply can never be addressed to more than the one sender.
    """
    if not value or "\r" in value or "\n" in value:
        return ""
    pairs = [p for p in getaddresses([value]) if p != ("", "")]
    if len(pairs) != 1:
        return ""
    address = pairs[0][1].strip()
    local, at, domain = address.rpartition("@")
    if not (at and local and domain) or any(c.isspace() for c in address) or "," in address:
        return ""
    if "@" in local or "." not in domain or len(address) > MAX_SENDER:
        return ""
    return address


def short_id(prefix: str, *parts: str) -> str:
    """A stable id of bounded length built from `parts`."""
    digest = hashlib.sha256("\0".join(parts).encode("utf-8", "surrogatepass")).hexdigest()
    return f"{prefix}{digest[:40]}"


def is_loopback(host: str) -> bool:
    host = host.strip().strip("[]").lower()
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False
