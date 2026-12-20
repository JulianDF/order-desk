"""Sessions ended by logout, kept until they would have expired anyway.

Stored in the database so a logout holds across restarts and across worker processes.
"""

from sqlalchemy import Float, String, delete
from sqlalchemy.orm import Mapped, Session, mapped_column

from order_desk.db import Base


class RevokedSessionRow(Base):
    __tablename__ = "revoked_sessions"

    sid: Mapped[str] = mapped_column(String(64), primary_key=True)
    # Unix time after which the session is expired regardless, so the row can go.
    expires_at: Mapped[float] = mapped_column(Float, index=True)


def is_revoked(session: Session, sid: str) -> bool:
    return session.get(RevokedSessionRow, sid) is not None


def revoke(session: Session, sid: str, expires_at: float, now: float) -> None:
    """Record a logout and drop the rows of sessions that have expired by now."""
    session.execute(delete(RevokedSessionRow).where(RevokedSessionRow.expires_at <= now))
    if session.get(RevokedSessionRow, sid) is None:
        session.add(RevokedSessionRow(sid=sid, expires_at=expires_at))
    session.commit()
