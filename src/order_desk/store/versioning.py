"""The version number of a request, raised in one place: the save path.

Whatever code changes a request, its lines, its thread or its history, the session notices
at flush time and raises `requests.version` by one, once per transaction, in the same
transaction and under the same row lock as the change. A use case that forgets the version
therefore cannot exist: a clerk's edit, a customer assignment, an approval, a handoff step,
an inbound message and the result of background drafting all pass through here.

The version lets a clerk's save say which state it was made from (`expected_version`); see
`service.context.check_version`.
"""

from sqlalchemy import event, update
from sqlalchemy.orm import Session, SessionTransaction

from order_desk.store.tables import EventRow, LineRow, MessageRow, RequestRow

_BUMPED = "order_desk_versions_bumped"


def _touched(session: Session) -> set[str]:
    """Ids of the requests this flush changes."""
    ids: set[str] = set()
    for obj in session.dirty:
        if isinstance(obj, RequestRow) and session.is_modified(obj):
            ids.add(obj.id)
    for obj in (*session.new, *session.dirty, *session.deleted):
        if isinstance(obj, (LineRow, MessageRow, EventRow)) and obj.request_id:
            if obj in session.new or obj in session.deleted or session.is_modified(obj):
                ids.add(obj.request_id)
    return ids


@event.listens_for(Session, "before_flush")
def _bump_versions(session: Session, _context, _instances) -> None:
    done: set[str] = session.info.setdefault(_BUMPED, set())
    # A request created in this transaction starts at version 1 and stays there until it is
    # committed: nobody has seen it yet.
    done |= {obj.id for obj in session.new if isinstance(obj, RequestRow)}
    ids = _touched(session) - done
    if not ids:
        return
    done |= ids
    session.execute(
        update(RequestRow)
        .where(RequestRow.id.in_(ids))
        .values(version=RequestRow.version + 1)
        .execution_options(synchronize_session=False)
    )
    for obj in list(session.identity_map.values()):
        if isinstance(obj, RequestRow) and obj.id in ids:
            session.expire(obj, ["version"])


@event.listens_for(Session, "after_transaction_end")
def _new_transaction(session: Session, transaction: SessionTransaction) -> None:
    if transaction.parent is None:
        session.info.pop(_BUMPED, None)
