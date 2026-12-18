"""FastAPI dependency that hands the use cases their `Deps`."""

from typing import Annotated

from fastapi import Depends, Request

from order_desk.auth import require_user
from order_desk.service.deps import Deps


def get_deps(request: Request) -> Deps:
    return request.app.state.deps


DepsDep = Annotated[Deps, Depends(get_deps)]
UserDep = Annotated[str, Depends(require_user)]
