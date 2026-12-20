"""Demo-only endpoints. Mounted only in demo mode; outside it these paths do not exist."""

from typing import Any

from fastapi import APIRouter, Request

from order_desk.api.deps import AdminDep, DepsDep
from order_desk.service import views

router = APIRouter(prefix="/demo")


def _demo(request: Request):
    return request.app.state.demo


@router.post("/requests/{request_id}/check-reply")
def check_for_reply(request_id: str, request: Request, deps: DepsDep) -> dict[str, Any]:
    _demo(request).check_for_reply(deps, request_id)
    return views.request_detail(deps, request_id)


@router.post("/arrival")
def simulate_arrival(request: Request, deps: DepsDep) -> dict[str, Any]:
    request_id = _demo(request).simulate_arrival(deps)
    return views.request_detail(deps, request_id)


@router.post("/reset")
def reset(request: Request, deps: DepsDep, _: AdminDep) -> dict[str, Any]:
    _demo(request).reset(deps)
    return views.queue(deps)
