"""Accounts the admin adds: password hashing and the account rules.

Passwords are hashed with scrypt from the standard library, with a random salt per password.
The parameters are stored with the hash, so they can be raised later without breaking
existing accounts. The admin from the environment (ADMIN_USERNAME, ADMIN_PASSWORD) is never
stored here and is the only admin; every stored account is a clerk.
"""

import base64
import hashlib
import hmac
import re
import secrets
from datetime import datetime

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from order_desk.actor import NON_PERSON_ACTORS
from order_desk.store import repo
from order_desk.store import users as user_store
from order_desk.store.tables import SEEDED_MARKER, CounterRow
from order_desk.store.users import UserRow

SCRYPT_N = 2**14
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_DKLEN = 32
SCRYPT_MAXMEM = 64 * 1024 * 1024

MIN_PASSWORD_LENGTH = 12  # the same rule as ADMIN_PASSWORD
MAX_PASSWORD_LENGTH = 256
ROLE_ADMIN = "admin"
ROLE_CLERK = "clerk"
USERNAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@-]{2,63}$")


class AccountError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


# ------------------------------------------------------------------ hashing


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
        dklen=SCRYPT_DKLEN,
        maxmem=SCRYPT_MAXMEM,
    )
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${_b64(salt)}${_b64(digest)}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, n, r, p, salt, expected = stored.split("$")
        n_i, r_i, p_i = int(n), int(r), int(p)
        salt_b, expected_b = _unb64(salt), _unb64(expected)
    except (ValueError, TypeError):
        return False
    if algo != "scrypt" or not (2 <= n_i <= 2**20 and 1 <= r_i <= 32 and 1 <= p_i <= 16):
        return False
    try:
        digest = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt_b,
            n=n_i,
            r=r_i,
            p=p_i,
            dklen=len(expected_b),
            maxmem=SCRYPT_MAXMEM,
        )
    except ValueError:
        return False
    return hmac.compare_digest(digest, expected_b)


_DUMMY: str | None = None


def burn_time(password: str) -> None:
    """Spend as long as a real check, so an unknown user name is not answered faster than a
    wrong password."""
    global _DUMMY
    if _DUMMY is None:
        _DUMMY = hash_password(secrets.token_urlsafe(16))
    verify_password(password, _DUMMY)


def session_token(secret_key: str, row: UserRow) -> str:
    """What a session carries to prove it belongs to this account in its current state. It
    changes with the token version (password reset, deactivation), and the creation time and
    user name keep a deleted account's sessions from matching a new account that reuses its
    id."""
    material = (
        f"{row.id}\0{row.username_key}\0{row.token_version}\0{row.created_at.isoformat()}"
    ).encode()
    return hmac.new(secret_key.encode(), material, hashlib.sha256).hexdigest()


# ------------------------------------------------------------------- rules


def check_password(password: str) -> None:
    if len(password) < MIN_PASSWORD_LENGTH:
        raise AccountError(422, f"Use a password of at least {MIN_PASSWORD_LENGTH} characters.")
    if len(password) > MAX_PASSWORD_LENGTH:
        raise AccountError(422, f"Use a password of at most {MAX_PASSWORD_LENGTH} characters.")
    if not password.strip():
        raise AccountError(422, "The password cannot be only spaces.")


def check_username(username: str, admin_username: str) -> str:
    name = username.strip()
    if not USERNAME_RE.match(name):
        raise AccountError(
            422,
            "Use 3 to 64 characters for the user name: letters, digits, dot, dash, "
            "underscore or @, starting with a letter or digit.",
        )
    if name.lower() == admin_username.strip().lower():
        raise AccountError(409, "That user name is reserved for the admin account.")
    if name.lower() in {a.lower() for a in NON_PERSON_ACTORS}:
        raise AccountError(409, "That user name is reserved.")
    return name


def retire_demo_accounts(session: Session, now: datetime) -> list[str]:
    """Remove the accounts a database holds from demo mode, the first time it starts outside
    demo mode. Demo mode shows its default login on the page, so accounts made behind it are
    not trusted in a live installation. The demo marker is cleared at the same time, so
    accounts added in live mode are kept from then on. Returns the removed user names."""
    marker = session.get(CounterRow, SEEDED_MARKER)
    if marker is None:
        return []
    names = [u.username for u in user_store.all_users(session)]
    for row in user_store.all_users(session):
        session.delete(row)
    session.delete(marker)
    if names:
        repo.add_event(
            session,
            now,
            f"Accounts made in demo mode removed on first start outside it: {', '.join(names)}",
        )
    session.commit()
    return names


def public(row: UserRow) -> dict[str, object]:
    """What the API shows of an account: never the hash or the token version."""
    return {
        "id": row.id,
        "username": row.username,
        "role": row.role,
        "active": row.active,
        "created_at": row.created_at.isoformat(),
        "updated_at": row.updated_at.isoformat(),
    }


class Accounts:
    """Account management. Each method works in the caller's session and commits once, with
    the event that records it (actor: whoever is acting, see actor.py)."""

    def __init__(self, admin_username: str) -> None:
        self.admin_username = admin_username

    def _get(self, session: Session, user_id: int) -> UserRow:
        row = user_store.get(session, user_id)
        if row is None:
            raise AccountError(404, "User not found.")
        return row

    def list_all(self, session: Session) -> list[dict[str, object]]:
        return [public(u) for u in user_store.all_users(session)]

    def create(
        self, session: Session, now: datetime, username: str, password: str
    ) -> dict[str, object]:
        name = check_username(username, self.admin_username)
        check_password(password)
        if user_store.by_key(session, name.lower()) is not None:
            raise AccountError(409, "That user name is already taken.")
        row = UserRow(
            username=name,
            username_key=name.lower(),
            password_hash=hash_password(password),
            role=ROLE_CLERK,
            active=True,
            token_version=1,
            created_at=now,
            updated_at=now,
        )
        session.add(row)
        repo.add_event(session, now, f"User created: {name}")
        try:
            session.commit()
        except IntegrityError:  # two creates of one name at once
            session.rollback()
            raise AccountError(409, "That user name is already taken.") from None
        return public(row)

    def reset_password(
        self, session: Session, now: datetime, user_id: int, password: str
    ) -> dict[str, object]:
        check_password(password)
        row = self._get(session, user_id)
        row.password_hash = hash_password(password)
        row.token_version += 1  # ends this user's sessions
        row.updated_at = now
        repo.add_event(session, now, f"Password reset: {row.username}")
        session.commit()
        return public(row)

    def set_active(
        self, session: Session, now: datetime, user_id: int, active: bool
    ) -> dict[str, object]:
        row = self._get(session, user_id)
        if row.active != active:
            row.active = active
            row.token_version += 1  # ends this user's sessions, also on reactivation
            row.updated_at = now
            verb = "reactivated" if active else "deactivated"
            repo.add_event(session, now, f"User {verb}: {row.username}")
            session.commit()
        return public(row)

    def delete(self, session: Session, now: datetime, user_id: int) -> None:
        row = self._get(session, user_id)
        session.delete(row)
        repo.add_event(session, now, f"User deleted: {row.username}")
        session.commit()

    def authenticate(self, session: Session, username: str, password: str) -> UserRow | None:
        """The account for these credentials, or None. A missing, inactive or wrong account
        costs one scrypt run, like a good one."""
        key = username.strip().lower()
        row = user_store.by_key(session, key) if key else None
        if row is None:
            burn_time(password)
            return None
        ok = verify_password(password, row.password_hash)
        if not ok or not row.active:
            return None
        return row
