"""App info, catalog, customers, connections, activity and catalog sync."""

from typing import Any, Literal

from fastapi import APIRouter, Query

from order_desk.api.deps import AdminDep, DepsDep, PrincipalDep
from order_desk.service import connections as connection_service
from order_desk.service import erp_sync, views

router = APIRouter()

ConnectionName = Literal["whatsapp", "email", "web", "erp"]


@router.get("/me")
def me(principal: PrincipalDep) -> dict[str, str]:
    return {"username": principal.username, "role": principal.role}


@router.get("/app")
def app_info(principal: PrincipalDep, deps: DepsDep) -> dict[str, Any]:
    return {
        "demo_mode": deps.demo_mode,
        "user": {"username": principal.username, "role": principal.role},
        "erp_provider": deps.erp_name,
        "model_configured": deps.extractor is not None,
        "channels": sorted(deps.channels),
        "max_line_qty": deps.max_qty,
        "currency": deps.currency,
        "stock_max_age_minutes": int(deps.stock_max_age.total_seconds() // 60),
    }


@router.get("/catalog")
def catalog(
    deps: DepsDep,
    q: str = Query("", max_length=200),
    category: str = Query("", max_length=100),
    limit: int = Query(views.CATALOG_LIMIT, ge=1, le=1000),
) -> dict[str, Any]:
    return views.catalog(deps, q, category, limit)


@router.post("/catalog/sync")
def sync_catalog(deps: DepsDep) -> dict[str, Any]:
    erp_sync.sync_catalog(deps, raise_errors=True)
    return views.catalog(deps)


@router.get("/customers")
def customers(deps: DepsDep) -> list[dict[str, str]]:
    return views.customers(deps)


@router.get("/connections")
def connections(deps: DepsDep) -> list[dict[str, Any]]:
    return views.connections(deps)


@router.post("/connections/{name}/pause")
def pause(name: ConnectionName, deps: DepsDep, _: AdminDep) -> list[dict[str, Any]]:
    connection_service.set_paused(deps, name, True)
    return views.connections(deps)


@router.post("/connections/{name}/resume")
def resume(name: ConnectionName, deps: DepsDep, _: AdminDep) -> list[dict[str, Any]]:
    connection_service.set_paused(deps, name, False)
    return views.connections(deps)


@router.get("/activity")
def activity(
    deps: DepsDep, limit: int = Query(views.ACTIVITY_LIMIT, ge=1, le=1000)
) -> list[dict[str, Any]]:
    return views.activity(deps, limit)
