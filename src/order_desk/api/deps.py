"""FastAPI dependency that hands the use cases their `Deps`."""

from typing import Annotated

from fastapi import Depends, Request

from order_desk.actor import set_actor
from order_desk.auth import Principal, require_admin, require_principal, require_user
from order_desk.service.deps import Deps


def get_deps(request: Request) -> Deps:
    return request.app.state.deps


async def bind_actor(user: Annotated[str, Depends(require_user)]) -> str:
    """Attribute the events this request records to the logged-in user.

    Async on purpose: it runs in the request's own context, which the endpoint (run in a
    worker thread) inherits. A sync dependency would set it in a thread's copy and be lost.
    """
    set_actor(user)
    return user


DepsDep = Annotated[Deps, Depends(get_deps)]
UserDep = Annotated[str, Depends(require_user)]
PrincipalDep = Annotated[Principal, Depends(require_principal)]
# Endpoints that change settings or accounts: the admin only (403 for a clerk).
AdminDep = Annotated[Principal, Depends(require_admin)]
