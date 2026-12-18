"""Reading the catalog, customers, stock and prices from the ERP into the cache.

No database transaction is held while the ERP is called: each function reads what it needs
in one short transaction, calls the ERP, then records the answer in another.
"""

import logging
from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy.orm import Session

from order_desk import rules
from order_desk.connectors.base import ConnectorError
from order_desk.service.catalog_links import apply_catalog_links
from order_desk.service.context import (
    LOCKED_STATUSES,
    ensure_editable,
    get_row,
    load,
    order_skus,
)
from order_desk.service.deps import Blocked, Deps, UpstreamFailed
from order_desk.store import repo
from order_desk.store.mapping import write_order

log = logging.getLogger(__name__)

ERP_PAUSED = "ERP is paused. Reconnect it in Connections."


def note_erp_problem(session: Session, deps: Deps, exc: Exception) -> None:
    row = repo.connection(session, "erp")
    row.last_error = str(exc) or exc.__class__.__name__
    row.last_error_at = deps.clock()


def note_erp_ok(session: Session) -> None:
    row = repo.connection(session, "erp")
    row.last_error = ""
    row.last_error_at = None


def record_erp_problem(deps: Deps, exc: Exception, label: str | None = None) -> None:
    with deps.session() as session:
        note_erp_problem(session, deps, exc)
        if label:
            repo.add_event(session, deps.clock(), label)
        session.commit()


def erp_paused(deps: Deps) -> bool:
    with deps.session() as session:
        return repo.is_paused(session, "erp")


def sync_catalog(deps: Deps, *, raise_errors: bool = False) -> bool:
    """Read the catalog and customers. Fails soft at startup: the clerk can retry."""
    if erp_paused(deps):
        if raise_errors:
            raise Blocked(ERP_PAUSED)
        return False
    try:
        products = deps.erp.list_products()
        customers = deps.erp.list_customers()
    except ConnectorError as exc:
        log.warning("catalog sync failed: %s", exc)
        record_erp_problem(deps, exc, f"Could not read the catalog from the ERP: {exc}")
        if raise_errors:
            raise UpstreamFailed(f"Could not read the catalog from the ERP: {exc}") from exc
        return False
    products = apply_catalog_links(products, deps.catalog_links)
    with deps.session() as session:
        now = deps.clock()
        repo.replace_catalog(session, products, now)
        repo.replace_customers(session, customers, now)
        note_erp_ok(session)
        repo.add_event(
            session,
            now,
            f"Catalog read from the ERP: {len(products)} products, {len(customers)} customers",
        )
        session.commit()
    return True


@dataclass
class Reading:
    """Stock and one customer's prices as the ERP answered, for these SKUs."""

    skus: list[str]
    customer_id: str | None
    stock: dict[str, int]
    prices: dict[str, Decimal]


def read_erp(deps: Deps, customer_id: str | None, skus: list[str]) -> Reading:
    """Call the ERP. Raises ConnectorError. Must not be called inside a transaction."""
    stock = deps.erp.get_stock(skus) if skus else {}
    found = deps.erp.get_prices(customer_id, skus) if customer_id and skus else {}
    return Reading(skus, customer_id, stock, found)


def store_reading(session: Session, deps: Deps, reading: Reading) -> None:
    now = deps.clock()
    repo.update_stock(session, reading.stock, now)
    if reading.customer_id:
        repo.store_prices(session, reading.customer_id, reading.skus, reading.prices, now)
    note_erp_ok(session)
    session.flush()


def refresh_request(
    deps: Deps,
    request_id: str,
    *,
    label: str | None = None,
    invalidate: bool = False,
) -> str | None:
    """Read stock and the customer's prices for the request's products and store them.

    Returns the problem, or None. On success the request's stock time is now, provided the
    request still has the customer and products that were read; a failure leaves the stock
    time as it was, so an old snapshot keeps blocking approval. With `label`, an event is
    written (the label on success, the problem otherwise). With `invalidate`, every line
    review and the approval are cleared, as after a clerk's "Refresh stock".
    """
    with deps.session() as session:
        row = get_row(session, request_id)
        if invalidate:
            ensure_editable(row, deps.clock())
        if repo.is_paused(session, "erp"):
            if label:
                repo.add_event(
                    session, deps.clock(), f"Stock and prices not read: {ERP_PAUSED}", request_id
                )
                session.commit()
            return ERP_PAUSED
        ctx = load(session, deps, row)
        skus = sorted(set(ctx.catalog) | order_skus(ctx.order))
        customer_id = ctx.customer.id if ctx.customer else None
    try:
        reading = read_erp(deps, customer_id, skus)
    except ConnectorError as exc:
        problem = f"ERP could not be reached: {exc}"
        with deps.session() as session:
            note_erp_problem(session, deps, exc)
            if label:
                repo.add_event(
                    session, deps.clock(), f"Stock and prices not read: {problem}", request_id
                )
            session.commit()
        return problem
    with deps.session() as session:
        row = get_row(session, request_id, lock=True)
        store_reading(session, deps, reading)
        now = deps.clock()
        if invalidate:
            ensure_editable(row, now)
        ctx = load(session, deps, row)
        needed = set(ctx.catalog) | order_skus(ctx.order)
        if row.status not in LOCKED_STATUSES and row.customer_id == customer_id:
            if needed <= set(skus):
                ctx.order.stock_checked_at = now
            if invalidate:
                rules.invalidate(ctx.order)
            write_order(row, ctx.order, now)
        if label:
            repo.add_event(session, now, label, request_id)
        session.commit()
    return None
