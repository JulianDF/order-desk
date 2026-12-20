"""Queue, request detail and one POST endpoint per clerk action. Each action answers with the
updated request detail, so the front end renders exactly what the server decided."""

from typing import Any, Literal

from fastapi import APIRouter, Query
from pydantic import BaseModel, ConfigDict, Field

from order_desk.api.deps import DepsDep
from order_desk.service import actions, handoff, views
from order_desk.service.deps import Deps

router = APIRouter()

MAX_ERP_ORDER_NUMBER = 64


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # The version of the request the caller last loaded. When it is not the current one the
    # server changes nothing and answers 409. Left out, the action is not checked.
    expected_version: int | None = Field(default=None, ge=1)


class VersionBody(Body):
    """For actions that need nothing else in the body."""


class CustomerBody(Body):
    customer_id: str = Field(min_length=1, max_length=100)


class SkuBody(Body):
    sku: str = Field(min_length=1, max_length=100)


class QtyBody(Body):
    qty: int | float | None


class UnitBody(Body):
    unit: str = Field(min_length=1, max_length=40)


class NewLineBody(Body):
    sku: str = Field(min_length=1, max_length=100)
    qty: int | float | None
    unit: str = Field(min_length=1, max_length=40)


class SubstituteBody(Body):
    sku: str = Field(min_length=1, max_length=100)
    customer_agreed: bool


class TextBody(Body):
    text: str


class OptionalTextBody(Body):
    text: str | None = None


class OwnerBody(Body):
    owner: str


class NotesBody(Body):
    notes: str


class AnsweredBody(Body):
    note: str = Field(min_length=1, max_length=actions.MAX_ANSWER_NOTE)


class ReconcileBody(Body):
    # The ERP order kept for this request, or null: no valid ERP order exists, reopen it.
    erp_order_number: str | None = Field(min_length=1, max_length=MAX_ERP_ORDER_NUMBER)


Detail = dict[str, Any]


def _ev(body: Body | None) -> int | None:
    return body.expected_version if body else None


def _detail(deps: Deps, request_id: str) -> Detail:
    return views.request_detail(deps, request_id)


@router.get("/requests")
def list_requests(
    deps: DepsDep,
    channel: Literal["all", "whatsapp", "email", "web"] = "all",
    status: Literal["open", "checks", "waiting", "held", "submitted", "linked", "all"] = "open",
    q: str = Query("", max_length=200),
) -> dict[str, Any]:
    return views.queue(deps, channel, status, q)


@router.get("/requests/{request_id}")
def get_request(request_id: str, deps: DepsDep) -> Detail:
    return _detail(deps, request_id)


@router.get("/requests/{request_id}/export")
def export_request(request_id: str, deps: DepsDep) -> dict[str, Any]:
    return views.export(deps, request_id)


# -- request-level actions -------------------------------------------------------------


@router.post("/requests/{request_id}/customer")
def pick_customer(request_id: str, body: CustomerBody, deps: DepsDep) -> Detail:
    actions.pick_customer(deps, request_id, body.customer_id, expected_version=_ev(body))
    return _detail(deps, request_id)


@router.post("/requests/{request_id}/lines")
def add_line(request_id: str, body: NewLineBody, deps: DepsDep) -> Detail:
    actions.add_line(deps, request_id, body.sku, body.qty, body.unit, expected_version=_ev(body))
    return _detail(deps, request_id)


@router.post("/requests/{request_id}/review-all")
def review_all(request_id: str, deps: DepsDep, body: VersionBody | None = None) -> Detail:
    actions.review_all(deps, request_id, expected_version=_ev(body))
    return _detail(deps, request_id)


@router.post("/requests/{request_id}/approve")
def approve(request_id: str, deps: DepsDep, body: VersionBody | None = None) -> Detail:
    actions.approve(deps, request_id, expected_version=_ev(body))
    return _detail(deps, request_id)


@router.post("/requests/{request_id}/unapprove")
def unapprove(request_id: str, deps: DepsDep, body: VersionBody | None = None) -> Detail:
    actions.unapprove(deps, request_id, expected_version=_ev(body))
    return _detail(deps, request_id)


@router.post("/requests/{request_id}/hold")
def hold(request_id: str, deps: DepsDep, body: VersionBody | None = None) -> Detail:
    actions.hold(deps, request_id, expected_version=_ev(body))
    return _detail(deps, request_id)


@router.post("/requests/{request_id}/reopen")
def reopen(request_id: str, deps: DepsDep, body: VersionBody | None = None) -> Detail:
    actions.reopen(deps, request_id, expected_version=_ev(body))
    return _detail(deps, request_id)


@router.post("/requests/{request_id}/clarification")
def send_clarification(
    request_id: str, deps: DepsDep, body: OptionalTextBody | None = None
) -> Detail:
    actions.send_clarification(
        deps, request_id, body.text if body else None, expected_version=_ev(body)
    )
    return _detail(deps, request_id)


@router.post("/requests/{request_id}/reply")
def send_reply(request_id: str, body: TextBody, deps: DepsDep) -> Detail:
    actions.send_reply(deps, request_id, body.text, expected_version=_ev(body))
    return _detail(deps, request_id)


@router.post("/requests/{request_id}/answered")
def mark_answered(request_id: str, body: AnsweredBody, deps: DepsDep) -> Detail:
    actions.mark_answered(deps, request_id, body.note, expected_version=_ev(body))
    return _detail(deps, request_id)


@router.post("/requests/{request_id}/refresh-stock")
def refresh_stock(request_id: str, deps: DepsDep, body: VersionBody | None = None) -> Detail:
    actions.refresh_stock(deps, request_id, expected_version=_ev(body))
    return _detail(deps, request_id)


@router.post("/requests/{request_id}/link-duplicate")
def link_duplicate(request_id: str, deps: DepsDep, body: VersionBody | None = None) -> Detail:
    actions.link_duplicate(deps, request_id, expected_version=_ev(body))
    return _detail(deps, request_id)


@router.post("/requests/{request_id}/keep-separate")
def keep_separate(request_id: str, deps: DepsDep, body: VersionBody | None = None) -> Detail:
    actions.keep_separate(deps, request_id, expected_version=_ev(body))
    return _detail(deps, request_id)


@router.post("/requests/{request_id}/owner")
def assign_owner(request_id: str, body: OwnerBody, deps: DepsDep) -> Detail:
    actions.assign_owner(deps, request_id, body.owner, expected_version=_ev(body))
    return _detail(deps, request_id)


@router.post("/requests/{request_id}/notes")
def edit_notes(request_id: str, body: NotesBody, deps: DepsDep) -> Detail:
    actions.edit_notes(deps, request_id, body.notes, expected_version=_ev(body))
    return _detail(deps, request_id)


@router.post("/requests/{request_id}/redraft")
def redraft(request_id: str, deps: DepsDep, body: VersionBody | None = None) -> Detail:
    actions.redraft(deps, request_id, expected_version=_ev(body))
    return _detail(deps, request_id)


@router.post("/requests/{request_id}/handoff")
def create_erp_order(request_id: str, deps: DepsDep, body: VersionBody | None = None) -> Detail:
    handoff.handoff(deps, request_id, expected_version=_ev(body))
    return _detail(deps, request_id)


@router.post("/requests/{request_id}/resolve-reconciliation")
def resolve_reconciliation(request_id: str, body: ReconcileBody, deps: DepsDep) -> Detail:
    actions.resolve_reconciliation(
        deps, request_id, body.erp_order_number, expected_version=_ev(body)
    )
    return _detail(deps, request_id)


@router.post("/requests/{request_id}/confirmation/retry")
def retry_confirmation(request_id: str, deps: DepsDep, body: VersionBody | None = None) -> Detail:
    actions.retry_confirmation(deps, request_id, expected_version=_ev(body))
    return _detail(deps, request_id)


# -- line-level actions ----------------------------------------------------------------


@router.post("/requests/{request_id}/lines/{line_id}/product")
def pick_product(request_id: str, line_id: str, body: SkuBody, deps: DepsDep) -> Detail:
    actions.pick_product(deps, request_id, line_id, body.sku, expected_version=_ev(body))
    return _detail(deps, request_id)


@router.post("/requests/{request_id}/lines/{line_id}/quantity")
def set_quantity(request_id: str, line_id: str, body: QtyBody, deps: DepsDep) -> Detail:
    actions.set_quantity(deps, request_id, line_id, body.qty, expected_version=_ev(body))
    return _detail(deps, request_id)


@router.post("/requests/{request_id}/lines/{line_id}/unit")
def set_unit(request_id: str, line_id: str, body: UnitBody, deps: DepsDep) -> Detail:
    actions.set_unit(deps, request_id, line_id, body.unit, expected_version=_ev(body))
    return _detail(deps, request_id)


@router.post("/requests/{request_id}/lines/{line_id}/confirm-unit")
def confirm_unit(
    request_id: str, line_id: str, deps: DepsDep, body: VersionBody | None = None
) -> Detail:
    actions.confirm_unit(deps, request_id, line_id, expected_version=_ev(body))
    return _detail(deps, request_id)


@router.post("/requests/{request_id}/lines/{line_id}/confirm-quantity")
def confirm_quantity(
    request_id: str, line_id: str, deps: DepsDep, body: VersionBody | None = None
) -> Detail:
    actions.confirm_quantity(deps, request_id, line_id, expected_version=_ev(body))
    return _detail(deps, request_id)


@router.post("/requests/{request_id}/lines/{line_id}/review")
def review_line(
    request_id: str, line_id: str, deps: DepsDep, body: VersionBody | None = None
) -> Detail:
    actions.review_line(deps, request_id, line_id, expected_version=_ev(body))
    return _detail(deps, request_id)


@router.post("/requests/{request_id}/lines/{line_id}/remove")
def remove_line(
    request_id: str, line_id: str, deps: DepsDep, body: VersionBody | None = None
) -> Detail:
    actions.remove_line(deps, request_id, line_id, expected_version=_ev(body))
    return _detail(deps, request_id)


@router.post("/requests/{request_id}/lines/{line_id}/unlink")
def unlink_line(
    request_id: str, line_id: str, deps: DepsDep, body: VersionBody | None = None
) -> Detail:
    actions.unlink_line(deps, request_id, line_id, expected_version=_ev(body))
    return _detail(deps, request_id)


@router.post("/requests/{request_id}/lines/{line_id}/substitute")
def accept_substitute(request_id: str, line_id: str, body: SubstituteBody, deps: DepsDep) -> Detail:
    actions.accept_substitute(
        deps, request_id, line_id, body.sku, body.customer_agreed, expected_version=_ev(body)
    )
    return _detail(deps, request_id)
