"""Priority ERP connector: reads catalog, stock, customers and prices, creates sales orders.

Written against https://prioritysoftware.github.io/restapi/. See README.md in this folder
for the entities and fields used and the behaviour that depends on the installation.

Created once. Priority documents no idempotency key (a repeated POST to ORDERS creates a
second order, because the order number is assigned by the server). The only protection
is this: the order desk reference is stored on the order in `reference_field`, and the
caller MUST call `find_order(reference)` before any retry of `create_order`, above all
after ErpUnavailable, because then the order may or may not exist. `create_order` itself
does not look first, so the service layer owns that rule (see docs/design.md, "Created
once"). Nothing here retries a request.

Not provided by Priority's data model, so left empty for the order desk to configure:
`Product.fits` and `Product.substitutes`. `Customer.delivery` is the customer's address
field only.
"""

from collections.abc import Callable, Iterable, Iterator
from datetime import UTC, date, datetime, timedelta, tzinfo
from decimal import Decimal, InvalidOperation
from typing import Any

from order_desk.connectors.base import (
    ErpAmbiguous,
    ErpRejected,
    ErpUnavailable,
    FoundLine,
    FoundOrder,
)
from order_desk.connectors.priority.client import PriorityClient, quote
from order_desk.domain import BASE_UNIT, Customer, ErpOrder, ErpOrderRequest, Product

# ORDERS.DISPRICE is described in $metadata as "price after discount". It is the order total
# before VAT and after every discount (the line discounts and the order's general discount).
# QPRICE ("total price") is the sum before the order's general discount, and TOTPRICE
# ("price including VAT") and VAT are not before-tax figures.
TOTAL_FIELD = "DISPRICE"

CHUNK = 20  # SKUs per filtered request, keeps the URL short


def _chunks(items: list[str], size: int = CHUNK) -> Iterator[list[str]]:
    for start in range(0, len(items), size):
        yield items[start : start + size]


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _decimal(value: Any) -> Decimal:
    try:
        return Decimal(str(value)) if value not in (None, "") else Decimal("0")
    except InvalidOperation:
        return Decimal("0")


def _total(row: dict[str, Any]) -> Decimal | None:
    """The order total before tax, or None when the answer does not carry it."""
    value = row.get(TOTAL_FIELD)
    if value in (None, ""):
        return None
    try:
        return Decimal(str(value))
    except InvalidOperation:
        return None


def _in(field: str, values: Iterable[str]) -> str:
    return "(" + " or ".join(f"{field} eq {quote(v)}" for v in values) + ")"


class PriorityConnector:
    name = "priority"

    def __init__(
        self,
        client: PriorityClient,
        *,
        # ORDERS.REFERENCE is the customer's purchase order field ("Customer PO" in the
        # form), a 25-character string shown on the order and meant for a reference the
        # sender supplies, and it is filterable. Using it means the customer's own purchase
        # order number is not sent with the order. Alternatives: BOOKNUM (16 chars) or
        # DETAILS (24 chars). Change it if the installation already uses REFERENCE for
        # something else. Confirm the length in your own $metadata.
        reference_field: str = "REFERENCE",
        reference_max_length: int = 25,
        # Price list used when a customer has no price list or the SKU is not in theirs.
        base_price_list: str = "Base",
        # Warehouse names (PARTBAL.WARHSNAME) counted as available stock. Empty: all.
        warehouses: tuple[str, ...] = (),
        # $filter applied to LOGPART when listing the catalog. TYPE is P (product), R (raw
        # material) or O (service); which of them an installation sells differs, so change
        # this to match yours. Empty: every part.
        part_filter: str = "TYPE eq 'P'",
        # $filter applied to CUSTOMERS when listing customers. Empty: every customer.
        customer_filter: str = "",
        # Extra $filter on PARTBAL rows counted as stock, for example "TYPE ne 'F'" to leave
        # out plant-floor warehouses. Empty: every row.
        stock_filter: str = "",
        # ORDERS.ORDSTATUSDES set on what a rejected create left behind (see find_order);
        # orders in this status are not counted by find_order. Priority refuses to delete
        # orders ("can be closed"). The name is the status text of the API user's language.
        # Empty: leave leftovers alone (a partial one then blocks the request for a person).
        cancel_status: str = "Canceled",
        # Currency code sent on order lines (ORDERITEMS.ICODE). Empty: Priority's default.
        currency: str = "",
        # Send each line's discount percent explicitly as 0 (ORDERITEMS.PERCENT), so Priority
        # does not add the customer's own discount to a line whose price the order desk set.
        zero_line_discount: bool = True,
        # PARTBAL fields that, with PARTNAME, identify one balance row. Paging with $skip
        # needs a sort on a unique key, or rows can repeat or go missing between pages. Add
        # the lot field if the installation keeps stock by lot.
        stock_key: tuple[str, ...] = ("WARHSNAME", "LOCNAME", "CUSTNAME"),
        # PARTBAL.BALANCE is stock on hand: an open sales order does not lower it, the
        # shipment does. The order desk subtracts its own orders of this period from the
        # figures read here (see ErpConnector in connectors/base.py). Set it to how long
        # orders usually wait for shipment.
        order_stock_lag: timedelta = timedelta(days=1),
        # Which day it is for price validity (FROMDATE, EXPIRYDATE). Priority dates are the
        # company's calendar days, so set `timezone` to the company's zone.
        clock: Callable[[], datetime] | None = None,
        timezone: tzinfo = UTC,
    ) -> None:
        self._client = client
        self._reference_field = reference_field
        self._reference_max = reference_max_length
        self._base_list = base_price_list
        self._warehouses = tuple(warehouses)
        self._part_filter = part_filter
        self._customer_filter = customer_filter
        self._stock_filter = stock_filter
        self._currency = currency
        self._cancel_status = cancel_status
        self._zero_discount = zero_line_discount
        self._stock_key = tuple(stock_key)
        self.order_stock_lag = order_stock_lag
        self._clock = clock or (lambda: datetime.now(UTC))
        self._timezone = timezone

    # -- catalog and stock ----------------------------------------------------------------

    def list_products(self) -> list[Product]:
        params = {
            "$select": "PARTNAME,PARTDES,FAMILYDES,UNITNAME,PUNITNAME,CONV,BASEPLPRICE",
            "$orderby": "PARTNAME",
        }
        if self._part_filter:
            params["$filter"] = self._part_filter
        stock = self._stock_all()
        products = []
        for row in self._client.get_all("LOGPART", params):
            sku = _text(row.get("PARTNAME"))
            units = {BASE_UNIT: 1}
            base_name = _text(row.get("UNITNAME"))
            if base_name:
                units[base_name] = 1
            sell_name = _text(row.get("PUNITNAME"))
            conv = _decimal(row.get("CONV"))
            # CONV is the unit conversion rate between PUNITNAME and UNITNAME. Its
            # direction is not stated in the docs; it is read as base units per sell unit.
            if sell_name and sell_name != base_name and conv > 1 and conv == conv.to_integral():
                units[sell_name] = int(conv)
            products.append(
                Product(
                    sku=sku,
                    name=_text(row.get("PARTDES")),
                    category=_text(row.get("FAMILYDES")),
                    units=units,
                    stock=stock.get(sku, 0),
                    list_price=_decimal(row.get("BASEPLPRICE")),
                )
            )
        return products

    def get_stock(self, skus: list[str]) -> dict[str, int]:
        result = dict.fromkeys(skus, 0)
        for chunk in _chunks(list(dict.fromkeys(skus))):
            result.update(self._stock_all(self._clause(_in("PARTNAME", chunk))))
        return {sku: result.get(sku, 0) for sku in skus}

    def _clause(self, partname_filter: str = "") -> str:
        parts = [partname_filter] if partname_filter else []
        if self._warehouses:
            parts.append(_in("WARHSNAME", self._warehouses))
        if self._stock_filter:
            parts.append(f"({self._stock_filter})")
        return " and ".join(parts)

    def _stock_all(self, filter_: str | None = None) -> dict[str, int]:
        """Available base units per SKU: PARTBAL.BALANCE summed over locations (and over
        the configured warehouses). A negative sum counts as 0."""
        if filter_ is None:
            filter_ = self._clause()
        key = ",".join(("PARTNAME", *self._stock_key))
        params = {"$select": f"{key},BALANCE", "$orderby": key}
        if filter_:
            params["$filter"] = filter_
        totals: dict[str, Decimal] = {}
        for row in self._client.get_all("PARTBAL", params):
            sku = _text(row.get("PARTNAME"))
            totals[sku] = totals.get(sku, Decimal("0")) + _decimal(row.get("BALANCE"))
        return {sku: max(0, int(total)) for sku, total in totals.items()}

    # -- customers and prices -------------------------------------------------------------

    def list_customers(self) -> list[Customer]:
        params = {
            "$select": "CUSTNAME,CUSTDES,PHONE,EMAIL,ADDRESS,INACTIVEFLAG",
            "$expand": (
                "CUSTPERSONNEL_SUBFORM($select=NAME,CELLPHONE,PHONENUM,OFFICEPHONE,EMAIL,INACTIVE)"
            ),
            "$orderby": "CUSTNAME",
        }
        if self._customer_filter:
            params["$filter"] = self._customer_filter
        customers = []
        for row in self._client.get_all("CUSTOMERS", params):
            if _text(row.get("INACTIVEFLAG")) == "Y":
                continue
            phones: list[str] = []
            emails: list[str] = []
            contact = ""
            self._collect(phones, row.get("PHONE"))
            self._collect(emails, row.get("EMAIL"))
            for person in row.get("CUSTPERSONNEL_SUBFORM") or []:
                if _text(person.get("INACTIVE")) == "Y":
                    continue
                contact = contact or _text(person.get("NAME"))
                for key in ("CELLPHONE", "PHONENUM", "OFFICEPHONE"):
                    self._collect(phones, person.get(key))
                self._collect(emails, person.get("EMAIL"))
            customers.append(
                Customer(
                    id=_text(row.get("CUSTNAME")),
                    name=_text(row.get("CUSTDES")),
                    contact=contact,
                    phones=tuple(phones),
                    emails=tuple(emails),
                    delivery=_text(row.get("ADDRESS")),
                )
            )
        return customers

    @staticmethod
    def _collect(into: list[str], value: Any) -> None:
        text = _text(value)
        if text and text not in into:
            into.append(text)

    def get_prices(self, customer_id: str, skus: list[str]) -> dict[str, Decimal]:
        """Customer price per base unit. Order of lookup: the customer's own part price
        (CUSTOMERS.CUSTPARTPRICE_SUBFORM, within its dates), then the customer's price lists
        (CUSTPLIST_SUBFORM) from the lowest ORD up, then `base_price_list`, then
        LOGPART.BASEPLPRICE. A SKU with no price anywhere (or 0) is left out of the result.

        Price list lines carry a quantity break (QUANT). The line with the lowest QUANT is
        used: it is the price for a single unit, and the order desk has one price per line.
        A price whose unit is neither the part's base unit nor (with CONV 1) its sales unit
        is not used, because converting it would need the direction of CONV.
        """
        customer = self._customer_prices(customer_id)
        lists = customer["lists"] + [self._base_list]
        today = self._clock().astimezone(self._timezone).date()
        result: dict[str, Decimal] = {}
        for chunk in _chunks(list(dict.fromkeys(skus))):
            params = {
                "$filter": _in("PARTNAME", chunk),
                "$select": "PARTNAME,UNITNAME,PUNITNAME,CONV,BASEPLPRICE",
                "$expand": "PARTINCUSTPLISTS_SUBFORM",
                "$orderby": "PARTNAME",
            }
            for row in self._client.get_all("LOGPART", params):
                sku = _text(row.get("PARTNAME"))
                price = self._own_price(customer["own"].get(sku, []), row, today)
                if price is None:
                    price = self._pick_price(row.get("PARTINCUSTPLISTS_SUBFORM") or [], lists, row)
                if price is None:
                    price = _decimal(row.get("BASEPLPRICE"))
                if price > 0:
                    result[sku] = price
        return result

    def _customer_prices(self, customer_id: str) -> dict[str, Any]:
        params = {
            "$filter": f"CUSTNAME eq {quote(customer_id)}",
            "$select": "CUSTNAME",
            "$expand": (
                "CUSTPLIST_SUBFORM($select=PLNAME,ORD),"
                "CUSTPARTPRICE_SUBFORM($select=PARTNAME,UNITNAME,PRICE,FROMDATE,EXPIRYDATE)"
            ),
            "$top": "1",
        }
        rows = self._client.get("CUSTOMERS", params).get("value", [])
        if not rows:
            raise ErpRejected(f"Priority has no customer {customer_id}")
        entries = rows[0].get("CUSTPLIST_SUBFORM") or []
        entries = sorted(entries, key=lambda e: _decimal(e.get("ORD")))
        own: dict[str, list[dict[str, Any]]] = {}
        for entry in rows[0].get("CUSTPARTPRICE_SUBFORM") or []:
            own.setdefault(_text(entry.get("PARTNAME")), []).append(entry)
        return {
            "lists": [_text(e.get("PLNAME")) for e in entries if _text(e.get("PLNAME"))],
            "own": own,
        }

    @staticmethod
    def _unit_ok(unit: str, part: dict[str, Any]) -> bool:
        if not unit or unit == _text(part.get("UNITNAME")):
            return True
        return unit == _text(part.get("PUNITNAME")) and _decimal(part.get("CONV")) == 1

    @staticmethod
    def _day(value: Any) -> date | None:
        text = _text(value)[:10]
        try:
            return date.fromisoformat(text) if text else None
        except ValueError:
            return None

    def _own_price(
        self, entries: list[dict[str, Any]], part: dict[str, Any], today: date
    ) -> Decimal | None:
        """The customer's own price for the part, valid today. None when there is none."""
        for entry in entries:
            start, end = self._day(entry.get("FROMDATE")), self._day(entry.get("EXPIRYDATE"))
            if (start and start > today) or (end and end < today):
                continue
            if not self._unit_ok(_text(entry.get("UNITNAME")), part):
                continue
            price = _decimal(entry.get("PRICE"))
            if price > 0:
                return price
        return None

    def _pick_price(
        self, entries: list[dict[str, Any]], lists: list[str], part: dict[str, Any]
    ) -> Decimal | None:
        for plname in lists:
            tiers = [
                e
                for e in entries
                if _text(e.get("PLNAME")) == plname
                and self._unit_ok(_text(e.get("UNITNAME")), part)
            ]
            if tiers:
                tier = min(tiers, key=lambda e: _decimal(e.get("QUANT")))
                # DPRICE is the price after the line's own discount percent (PERCENT).
                return _decimal(
                    tier.get("DPRICE") if tier.get("DPRICE") is not None else tier.get("PRICE")
                )
        return None

    # -- orders ---------------------------------------------------------------------------

    def find_order(self, reference: str) -> FoundOrder | None:
        """The live order carrying `reference`, with its lines, or None.

        Cancelled orders (`cancel_status`) do not count, nor does an order with no lines:
        Priority creates the order header before it checks the lines, so a POST rejected for
        a bad line (answer 400) can leave a header behind, which is the leftover of a failed
        create, not an order. A header that kept some of its lines is returned with those
        lines, so the caller sees that it differs from what was sent. More than one live
        order raises ErpAmbiguous.
        """
        rows = self._orders_with_reference(
            reference, f"ORDNAME,{self._reference_field},ORDSTATUSDES,{TOTAL_FIELD}"
        )
        live = [r for r in rows if r.get("ORDERITEMS_SUBFORM") and not self._cancelled(r)]
        if len(live) > 1:
            raise ErpAmbiguous(reference, [_text(r.get("ORDNAME")) for r in live])
        if not live:
            return None
        row = live[0]
        return FoundOrder(
            number=_text(row.get("ORDNAME")),
            reference=reference,
            total=_total(row),
            lines=[
                FoundLine(sku=_text(item.get("PARTNAME")), base_qty=_decimal(item.get("TQUANT")))
                for item in row["ORDERITEMS_SUBFORM"]
            ],
        )

    def _orders_with_reference(self, reference: str, select: str) -> list[dict[str, Any]]:
        params = {
            "$filter": f"{self._reference_field} eq {quote(reference)}",
            "$select": select,
            "$expand": "ORDERITEMS_SUBFORM($select=KLINE,PARTNAME,TQUANT,TUNITNAME)",
            "$orderby": "ORDNAME",
            "$top": "20",
        }
        rows = self._client.get("ORDERS", params).get("value", [])
        for row in rows:
            # Priority ignores a $filter on a field it does not know and answers 200 with
            # unrelated rows, so a misspelt `reference_field` would "find" an arbitrary order.
            if _text(row.get(self._reference_field)) != reference:
                raise ErpRejected(
                    f"Priority returned an order whose {self._reference_field} is not the "
                    f"reference; check that ORDERS.{self._reference_field} exists and is filterable"
                )
        return rows

    def _cancelled(self, row: dict[str, Any]) -> bool:
        return bool(self._cancel_status) and _text(row.get("ORDSTATUSDES")) == self._cancel_status

    def create_order(self, order: ErpOrderRequest) -> ErpOrder:
        """POST one ORDERS entity with its lines as ORDERITEMS_SUBFORM (a deep insert).

        Lines are sent in the part's own base unit (TUNITNAME read from LOGPART.UNITNAME)
        with the base quantity, and PRICE is the customer price per base unit, which Priority
        keeps as sent. The note is not sent: ORDERS.DETAILS is 24 characters and order text
        needs a separate subform. The order is created in Priority's initial status (Draft);
        releasing it is left to the ERP's workflow.

        The line's discount percent is sent as 0 (`zero_line_discount`) so that Priority does
        not add the customer's own discount. The returned `ErpOrder.total` is the order's
        DISPRICE; the caller compares it with `order.total`. A 400 can leave a header, with none
        or some of its lines, behind; it is cancelled here (see `_discard_leftovers`) before
        ErpRejected is raised.
        """
        if len(order.reference) > self._reference_max:
            raise ErpRejected(
                f"Reference {order.reference!r} is longer than the {self._reference_max} "
                f"characters ORDERS.{self._reference_field} holds"
            )
        skus = list(dict.fromkeys(line.sku for line in order.lines))
        units = self._base_units(skus)
        items = []
        for line in order.lines:
            item: dict[str, Any] = {
                "PARTNAME": line.sku,
                "TQUANT": line.base_qty,
                # A Decimal: the client writes it as a JSON number exactly, never via float.
                "PRICE": line.unit_price,
            }
            if self._zero_discount:
                item["PERCENT"] = 0
            if units.get(line.sku):
                item["TUNITNAME"] = units[line.sku]
            if self._currency:
                item["ICODE"] = self._currency
            items.append(item)
        body = {
            "CUSTNAME": order.customer_id,
            self._reference_field: order.reference,
            "ORDERITEMS_SUBFORM": items,
        }
        try:
            data = self._client.post("ORDERS", body)
        except ErpRejected:
            self._discard_leftovers(order.reference)
            raise
        number = _text(data.get("ORDNAME"))
        if not number:
            # Answered 2xx without an order number: whether it exists is not known.
            raise ErpUnavailable("Priority answered without an order number")
        return ErpOrder(number=number, reference=order.reference, total=self._created_total(data))

    def _created_total(self, data: dict[str, Any]) -> Decimal | None:
        """The total of the order just created: from the POST answer, else one read of it.
        The order exists either way, so a failure to read the total is not an error."""
        total = _total(data)
        if total is not None:
            return total
        params = {"$select": f"ORDNAME,{TOTAL_FIELD}"}
        try:
            row = self._client.get(f"ORDERS({quote(_text(data.get('ORDNAME')))})", params)
        except (ErpRejected, ErpUnavailable):
            return None
        return _total(row)

    def _discard_leftovers(self, reference: str) -> None:
        """After a rejected create, cancel every live order carrying `reference`.

        Priority keeps the header of an order whose lines it rejected, and the lines it
        accepted before the bad one (see find_order), so "rejected" would otherwise not mean
        "nothing was created". The caller only creates after find_order found no live order
        with this reference, so whatever carries it now is what the rejected call left.
        Priority does not delete orders, so the leftover is set to `cancel_status`. Failures
        here are ignored: the rejection that caused the cleanup is what the caller must see,
        and a partial leftover that stays is found and reported as differing from what was
        sent.
        """
        if not self._cancel_status:
            return
        try:
            rows = self._orders_with_reference(
                reference, f"ORDNAME,{self._reference_field},ORDSTATUSDES"
            )
            for row in rows:
                if not self._cancelled(row):
                    number = quote(_text(row.get("ORDNAME")))
                    self._client.patch(f"ORDERS({number})", {"ORDSTATUSDES": self._cancel_status})
        except (ErpRejected, ErpUnavailable):
            pass

    def _base_units(self, skus: list[str]) -> dict[str, str]:
        units: dict[str, str] = {}
        for chunk in _chunks(skus):
            params = {
                "$filter": _in("PARTNAME", chunk),
                "$select": "PARTNAME,UNITNAME",
                "$orderby": "PARTNAME",
            }
            for row in self._client.get_all("LOGPART", params):
                units[_text(row.get("PARTNAME"))] = _text(row.get("UNITNAME"))
        return units
