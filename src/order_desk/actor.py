"""Who is acting, for the event history: the logged-in clerk, or "system".

A context variable rather than a parameter on every use case. The API sets it per request
(see api.deps.bind_actor); each request runs in its own context, and FastAPI copies that
context into the worker thread of a sync endpoint, so concurrent requests never see each
other's user. Work with no clerk behind it (webhooks, startup, the drafting worker, whose
threads start with an empty context) records SYSTEM.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

SYSTEM = "system"
# Actor names that stand for no person. A user name may not match one, so a clerk's actions can
# never be mistaken for automatic ones in the history.
NON_PERSON_ACTORS = (SYSTEM,)

_actor: ContextVar[str] = ContextVar("order_desk_actor", default=SYSTEM)


def current_actor() -> str:
    return _actor.get()


def set_actor(actor: str) -> None:
    """Set the actor for the rest of the current context (one API request)."""
    _actor.set(actor)


@contextmanager
def acting_as(actor: str) -> Iterator[None]:
    """Record events inside the block under `actor`, then restore the previous one."""
    token = _actor.set(actor)
    try:
        yield
    finally:
        _actor.reset(token)
