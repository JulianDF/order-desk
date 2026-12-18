"""The AI draft: ask the extractor for lines, then read stock and prices from the ERP.

The model only proposes. A field counts as confirmed only when the model marked it certain,
and no line is ever reviewed or approved by the model. Prices and stock come from the ERP.
"""

import logging
import string
from dataclasses import replace

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from order_desk import rules
from order_desk.domain import Line, Order, Product
from order_desk.extraction.base import (
    CatalogEntry,
    Draft,
    ExtractionError,
    ExtractionInput,
    ThreadMessage,
)
from order_desk.extraction.core import narrow_catalog
from order_desk.service import erp_sync
from order_desk.service.context import LOCKED_STATUSES, claim_live, get_row, load
from order_desk.service.deps import Deps
from order_desk.store import repo
from order_desk.store.mapping import write_order
from order_desk.store.tables import MessageRow, ProductRow, RequestRow

log = logging.getLogger(__name__)

NO_MODEL = "No model is configured. Add the order lines by hand."
# Fields whose change means the clerk must look at the line again.
_COMPARED = ("sku", "qty", "unit", "sku_confirmed", "unit_confirmed", "qty_confirmed", "for_line")


def line_id(index: int) -> str:
    """a, b, c ... z, then l27, l28 ..."""
    return string.ascii_lowercase[index] if index < 26 else f"l{index + 1}"


def free_line_id(order: Order) -> str:
    used = {x.id for x in order.lines}
    index = 0
    while line_id(index) in used:
        index += 1
    return line_id(index)


def lines_from_draft(draft: Draft, catalog: dict[str, Product] | None = None) -> list[Line]:
    ids = [line_id(i) for i in range(len(draft.lines))]
    lines = []
    for i, d in enumerate(draft.lines):
        lines.append(
            Line(
                id=ids[i],
                sku=d.sku,
                qty=d.qty,
                unit=d.unit,
                sku_confirmed=bool(d.sku and d.sku_certain),
                unit_confirmed=bool(d.unit and d.unit_certain),
                qty_confirmed=bool(d.qty is not None and d.qty_certain),
                reviewed=False,
                source=d.source,
                reason=d.reason,
                candidates=tuple(d.candidates),
                for_line=ids[d.for_line] if d.for_line is not None else None,
            )
        )
    if catalog:
        _propose_accessory_quantities(lines, catalog)
    return lines


def _propose_accessory_quantities(lines: list[Line], catalog: dict[str, Product]) -> None:
    """An accessory line without a quantity ("matching lids" for two cartons of cups) gets its
    parent line's quantity and unit as an unconfirmed quantity, so the clerk confirms it with
    one click. The unit counts as confirmed when the parent's unit is. A fixed rule, not the
    model: it applies only when the customer stated no quantity, the parent has one, and the
    parent's unit exists on both products."""
    by_id = {x.id: x for x in lines}
    for line in lines:
        parent = by_id.get(line.for_line or "")
        if (
            parent is None
            or line.qty is not None
            or parent.qty is None
            or not parent.unit
            or not line.sku
            or not parent.sku
        ):
            continue
        mine, theirs = catalog.get(line.sku), catalog.get(parent.sku)
        if mine is None or theirs is None or parent.unit not in mine.units:
            continue
        if parent.unit not in theirs.units or line.unit not in (None, parent.unit):
            continue
        if line.unit is None:
            line.unit, line.unit_confirmed = parent.unit, parent.unit_confirmed
        line.qty, line.qty_confirmed = parent.qty, False


def _source_key(text: str) -> str:
    return " ".join(text.lower().split())


def _clerk_kept(line: Line) -> bool:
    """A line holding a decision of the clerk that a re-draft must not undo."""
    return bool(line.substituted_from) or bool({"product", "added"} & set(line.clerk_choices))


def merge_lines(order: Order, new: list[Line]) -> bool:
    """Replace the order's lines with a new draft. Returns whether anything changed.

    New lines are paired with the current ones by the customer's words (`source`), then
    by position. A paired line that is the same as before keeps its review; a changed line,
    and any accessory of it, loses it.

    The clerk's explicit choices are kept (docs/design.md, "Re-draft"): a product the clerk
    picked, an accepted substitute and a line the clerk added stay as they are. Only when
    the new draft's line for the same words asks for another quantity or unit is that field
    updated, and the line loses its review. A clerk's line the new draft no longer mentions
    is kept and loses its review; a line the clerk added is kept as it is.
    """
    old = list(order.lines)
    pair: dict[int, Line] = {}
    used: set[int] = set()
    for i, n in enumerate(new):
        key = _source_key(n.source)
        match = next(
            (o for o in old if id(o) not in used and key and _source_key(o.source) == key), None
        )
        if match is not None:
            pair[i] = match
            used.add(id(match))
    for i in range(len(new)):
        if i in pair or i >= len(old):
            continue
        o = old[i]
        if id(o) not in used and not _clerk_kept(o):
            pair[i] = o
            used.add(id(o))

    result: list[Line] = []
    origin: dict[str, Line] = {}  # result line id -> the current line it continues
    changed: set[str] = set()
    for i, n in enumerate(new):
        o = pair.get(i)
        if o is None:
            result.append(n)
            changed.add(n.id)
            continue
        origin[n.id] = o
        if _clerk_kept(o) and _source_key(o.source) == _source_key(n.source):
            line = replace(o, id=n.id, source=n.source, for_line=n.for_line)
            if n.qty != o.qty:
                line.qty, line.qty_confirmed = n.qty, n.qty_confirmed
                changed.add(line.id)
            if n.unit != o.unit:
                line.unit, line.unit_confirmed = n.unit, n.unit_confirmed
                changed.add(line.id)
        else:
            line = n
            if all(getattr(o, f) == getattr(n, f) for f in _COMPARED if f != "for_line"):
                line.reviewed = o.reviewed
                line.substituted_from = o.substituted_from
                line.clerk_choices = o.clerk_choices
            else:
                changed.add(line.id)
        if "unlinked" in o.clerk_choices:
            line.for_line = None
            line.clerk_choices = tuple(dict.fromkeys((*line.clerk_choices, "unlinked")))
        result.append(line)

    carried: set[str] = set()
    for o in old:
        if id(o) in used or not _clerk_kept(o):
            continue
        line = replace(o, id=_free_id(result))
        origin[line.id] = o
        carried.add(line.id)
        if "added" not in o.clerk_choices:
            changed.add(line.id)  # the new draft no longer mentions it
        result.append(line)

    # Accessory links are compared through the lines they point at, since ids may move.
    new_id = {o.id: line_id_ for line_id_, o in origin.items()}
    for line in result:
        before = origin.get(line.id)
        if before is None:
            continue
        expected = new_id.get(before.for_line) if before.for_line else None
        if line.id in carried:
            line.for_line = expected
        if expected != line.for_line:
            changed.add(line.id)
    changed |= {x.id for x in result if x.for_line in changed}

    order.lines = result
    for line in result:
        if line.id in changed:
            rules.invalidate(order, line)
    removed = any(id(o) not in used and not _clerk_kept(o) for o in old)
    if removed and not changed:
        rules.invalidate(order, None)  # lines were removed: look at the whole order again
    return bool(changed) or removed


def _free_id(lines: list[Line]) -> str:
    used = {x.id for x in lines}
    index = 0
    while line_id(index) in used:
        index += 1
    return line_id(index)


def _thread(session: Session, request_id: str) -> list[ThreadMessage]:
    rows = session.scalars(
        select(MessageRow)
        .where(MessageRow.request_id == request_id, MessageRow.status != "failed")
        .order_by(MessageRow.at, MessageRow.pk)
    )
    return [ThreadMessage(m.direction, m.text, m.channel, m.subject) for m in rows]


def _catalog_entries(session: Session) -> list[CatalogEntry]:
    rows = session.scalars(select(ProductRow).order_by(ProductRow.sku))
    return [CatalogEntry(r.sku, r.name, r.category, dict(r.units), tuple(r.fits)) for r in rows]


def detect_duplicate(session: Session, row: RequestRow, references: list[str]) -> str | None:
    """The fixed duplicate rule (docs/design.md): a quoted reference equals the id of another
    request of the same customer (or where either sender is not identified yet, for the
    clerk to decide), or the same customer quoted the same reference on another request.
    References and ids are compared without regard to case."""
    refs = {r.strip().upper() for r in references if r.strip()}
    if not refs or row.duplicate_of or row.duplicate_resolved:
        return None
    others = session.scalars(
        select(RequestRow)
        .where(func.upper(RequestRow.id).in_(refs), RequestRow.id != row.id)
        .order_by(RequestRow.id)
    ).all()
    for other in others:
        if not row.customer_id or not other.customer_id or other.customer_id == row.customer_id:
            return other.id
    if row.customer_id:
        stmt = (
            select(RequestRow)
            .where(RequestRow.customer_id == row.customer_id, RequestRow.id != row.id)
            .order_by(RequestRow.received_at)
        )
        for other in session.scalars(stmt):
            if refs & {r.strip().upper() for r in other.quoted_references or ()}:
                return other.id
    return None


def draft(deps: Deps, request_id: str) -> None:
    """Draft (or re-draft from the whole thread) one request."""
    with deps.session() as session:
        row = get_row(session, request_id)
        if row.status in LOCKED_STATUSES:
            return
        customer = repo.customer(session, row.customer_id)
        thread = _thread(session, request_id)
        entries = _catalog_entries(session)
    if not entries:
        erp_sync.sync_catalog(deps)
        with deps.session() as session:
            entries = _catalog_entries(session)
    if deps.extractor is None:
        _record_failure(deps, request_id, "unavailable", NO_MODEL)
        return
    data = ExtractionInput(
        request_id=request_id,
        messages=thread,
        catalog=narrow_catalog(thread, entries),
        customer_name=customer.name if customer else "",
    )
    try:
        result = deps.extractor.draft(data)
    except ExtractionError as exc:
        _record_failure(
            deps, request_id, "failed", f"AI draft failed: {exc}. Re-run it or add lines by hand."
        )
        return
    _apply_draft(deps, request_id, result)


def draft_in_background(deps: Deps, request_id: str) -> None:
    """Used by the runner: never lets an error escape the worker thread unrecorded."""
    try:
        draft(deps, request_id)
    except Exception as exc:
        log.exception("drafting %s failed", request_id)
        _record_failure(deps, request_id, "failed", f"AI draft failed: {exc}")


def _record_failure(deps: Deps, request_id: str, state: str, label: str) -> None:
    with deps.session() as session:
        row = get_row(session, request_id, lock=True)
        row.drafting = state
        repo.add_event(session, deps.clock(), label, request_id)
        session.commit()


def _apply_draft(deps: Deps, request_id: str, result: Draft) -> None:
    with deps.session() as session:
        row = get_row(session, request_id, lock=True)
        if row.status in LOCKED_STATUSES:
            return
        now = deps.clock()
        if claim_live(row, now):
            # The order is being created from the approved lines right now. The handoff
            # runs the draft again if the order is not created; if it is, the message gets
            # a follow-up request of its own.
            row.drafting = "pending"
            repo.add_event(
                session, now, "AI draft postponed until the ERP handoff ends", request_id
            )
            session.commit()
            return
        ctx = load(session, deps, row)
        redraft = bool(row.lines) and row.drafting in ("drafted", "pending")
        changed = merge_lines(
            ctx.order,
            lines_from_draft(
                result, repo.products(session, {d.sku for d in result.lines if d.sku})
            ),
        )
        row.drafting = "drafted"
        row.subject = row.subject or result.subject[:300]
        row.suggested_clarification = result.clarification
        row.quoted_references = list(result.references)
        verb = "AI draft updated from the thread" if redraft else "AI draft created"
        repo.add_event(session, now, f"{verb} · {len(ctx.order.lines)} lines", request_id)
        if redraft and changed:
            repo.add_event(session, now, "Changed lines need review again", request_id)
        duplicate = detect_duplicate(session, row, result.references)
        if duplicate:
            ctx.order.duplicate_of = duplicate
            repo.add_event(session, now, f"Possible duplicate of {duplicate}", request_id)
        write_order(row, ctx.order, now)
        session.commit()
    # Stock and prices are read after the draft is saved, outside its transaction.
    erp_sync.refresh_request(deps, request_id, label="Stock and customer prices read from the ERP")
