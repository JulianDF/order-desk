"""A small in-process fake of Priority's OData REST API, served through httpx.MockTransport.

It understands only what the connector sends: `eq` clauses joined by and/or in $filter,
$top, $skip, $orderby (on every listed field), $expand (subforms already stored on the
record; options in parentheses are ignored), POST to ORDERS with a deep insert and PATCH of
an order. Entity and field names follow the Priority documentation. The behaviour it models
is what the connector is written to expect from Priority:

- a write rejected by a business rule answers 400 with {"FORM": {"InterfaceErrors":
  {"text": ...}}}, not an OData {"error": ...} body;
- the order header is created before its lines are checked, so a rejected line leaves a
  header behind: with no lines (mode "reject_line") or with the lines accepted before the
  bad one (mode "reject_partial"); a bad customer creates nothing (mode "reject");
- orders cannot be deleted, only given another status;
- Priority keeps the line price it is sent but applies the customer's own part discount to a
  line that does not state its PERCENT (sent price 249, line PERCENT 8, line total 229.08); a
  line that states PERCENT 0 is left alone. The order's QPRICE is the sum of the line totals,
  DISPRICE is the price after the order's general discount, VAT is added to give TOTPRICE;
- an unknown form answers 404 with an empty body.
"""

import json
import re
from decimal import Decimal
from typing import Any

import httpx

EQ = re.compile(r"(\w+) eq '((?:[^']|'')*)'")


class FakePriority:
    def __init__(self, page_cap: int = 1000) -> None:
        self.page_cap = page_cap  # the server returns at most this many rows per request
        self.parts: list[dict[str, Any]] = []
        self.balances: list[dict[str, Any]] = []
        self.customers: list[dict[str, Any]] = []
        self.orders: list[dict[str, Any]] = []
        self.requests: list[httpx.Request] = []
        self.post_bodies: list[dict[str, Any]] = []
        self.patch_bodies: list[dict[str, Any]] = []
        # "before", "after", "after_timeout", "reject" (nothing created), "reject_line" (a
        # header without lines is left behind) or "reject_partial" (the header and the first
        # line are left behind).
        # Part discounts by (customer, part): the percent Priority adds to a line that does not
        # state its own PERCENT. `vat_rate` feeds VAT and TOTPRICE; `order_discount` is the
        # order's general discount percent.
        self.part_discounts: dict[tuple[str, str], Decimal] = {}
        self.vat_rate = Decimal("0")
        self.order_discount = Decimal("0")
        self.post_answer_omits: set[str] = set()  # header fields left out of the POST answer
        self.fail_next: str | None = None
        self.require_auth: tuple[str, str] | None = None
        self._next_order = 1

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    # -- data helpers -----------------------------------------------------------------

    def add_part(self, sku, name, *, unit="ea", sell_unit=None, conv=1, family="", base_price=0,
                 type_="P", lists=(), list_unit=None):  # fmt: skip
        self.parts.append(
            {
                "PARTNAME": sku, "PARTDES": name, "FAMILYDES": family, "TYPE": type_,
                "UNITNAME": unit, "PUNITNAME": sell_unit or unit, "CONV": Decimal(conv),
                "BASEPLPRICE": Decimal(str(base_price)),
                "PARTINCUSTPLISTS_SUBFORM": [
                    {"PLNAME": pl, "PRICE": Decimal(str(price)), "DPRICE": Decimal(str(price)),
                     "QUANT": Decimal(str(q)), "UNITNAME": list_unit or unit}
                    for pl, price, q in lists
                ],
            }
        )  # fmt: skip

    def add_balance(self, sku, qty, warehouse="Main", location="0", status="Goods"):
        self.balances.append(
            {"PARTNAME": sku, "WARHSNAME": warehouse, "LOCNAME": location, "CUSTNAME": status,
             "BALANCE": Decimal(str(qty))}
        )  # fmt: skip

    def add_customer(self, custname, name, *, phone=None, email=None, lists=(), people=(),
                     inactive=None, address=None, part_prices=()):  # fmt: skip
        self.customers.append(
            {
                "CUSTNAME": custname, "CUSTDES": name, "PHONE": phone, "EMAIL": email,
                "ADDRESS": address, "INACTIVEFLAG": inactive,
                "CUSTPLIST_SUBFORM": [{"PLNAME": n, "ORD": o} for n, o in lists],
                "CUSTPARTPRICE_SUBFORM": [dict(p) for p in part_prices],
                "CUSTPERSONNEL_SUBFORM": list(people),
            }
        )  # fmt: skip

    # -- transport ----------------------------------------------------------------------

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.require_auth is not None:
            import base64

            expected = base64.b64encode(":".join(self.require_auth).encode()).decode()
            if request.headers.get("authorization") != f"Basic {expected}":
                return self._error(401, "Unauthorized")
        entity = request.url.path.rstrip("/").rsplit("/", 1)[-1]
        key = re.fullmatch(r"ORDERS\('([^']+)'\)", entity)
        if key and request.method == "GET":
            found = [o for o in self.orders if o["ORDNAME"] == key.group(1)]
            return self._json(200, found[0]) if found else httpx.Response(404)
        if request.method == "POST":
            return self._post(entity, request)
        if request.method == "PATCH":
            return self._patch(entity, request)
        if request.method == "DELETE":
            return self._form_error(400, "Line 1 - an order cannot be deleted (it can be closed).")
        rows = {
            "LOGPART": self.parts, "PARTBAL": self.balances,
            "CUSTOMERS": self.customers, "ORDERS": self.orders,
        }.get(entity)  # fmt: skip
        if rows is None:
            return httpx.Response(404)
        return self._get(rows, request)

    def _get(self, rows: list[dict[str, Any]], request: httpx.Request) -> httpx.Response:
        q = request.url.params
        selected = [r for r in rows if self._matches(r, q.get("$filter", ""))]
        keys = [k.strip().split(" ")[0] for k in (q.get("$orderby") or "").split(",") if k.strip()]
        if keys:
            selected.sort(key=lambda r: [str(r.get(k)) for k in keys])
        skip = int(q.get("$skip", 0))
        top = min(int(q.get("$top", self.page_cap)), self.page_cap)
        expand = set(re.findall(r"(\w+_SUBFORM)", q.get("$expand", "")))
        page = [self._shape(r, expand) for r in selected[skip : skip + top]]
        return self._json(200, {"@odata.context": "$metadata#X", "value": page})

    @staticmethod
    def _shape(row: dict[str, Any], expand: set[str]) -> dict[str, Any]:
        return {k: v for k, v in row.items() if not k.endswith("_SUBFORM") or k in expand}

    @staticmethod
    def _matches(row: dict[str, Any], filter_: str) -> bool:
        wanted: dict[str, set[str]] = {}
        for field, value in EQ.findall(filter_):
            wanted.setdefault(field, set()).add(value.replace("''", "'"))
        return all(str(row.get(f)) in values for f, values in wanted.items())

    def _post(self, entity: str, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.post_bodies.append(body)
        mode, self.fail_next = self.fail_next, None
        if entity != "ORDERS":
            return httpx.Response(404)
        if mode == "before":
            return self._error(503, "Service Unavailable")
        if mode == "reject":
            return self._form_error(400, "Line 1 - customer X: value 'X' does not exist.")
        ordname = f"SO{self._next_order:08d}"
        self._next_order += 1
        order = {k: v for k, v in body.items() if k != "ORDERITEMS_SUBFORM"}
        order["ORDNAME"] = ordname
        order["ORDSTATUSDES"] = "Draft"
        lines = body.get("ORDERITEMS_SUBFORM", [])
        kept = {"reject_line": 0, "reject_partial": 1}.get(mode, len(lines))
        order["ORDERITEMS_SUBFORM"] = [
            self._priced(body.get("CUSTNAME"), line, n) for n, line in enumerate(lines[:kept], 1)
        ]  # fmt: skip
        self._totals(order)
        self.orders.append(order)
        if mode in ("reject_line", "reject_partial"):
            return self._form_error(400, "Line 2 - part TRBAD: value 'TRBAD' does not exist.")
        if mode == "after":
            return self._error(503, "Service Unavailable")
        if mode == "after_timeout":
            raise httpx.ReadTimeout("timed out", request=request)
        answer = {k: v for k, v in order.items() if k not in self.post_answer_omits}
        return self._json(201, {"@odata.context": "$metadata#ORDERS/$entity", **answer})

    def _priced(self, customer: str | None, line: dict[str, Any], kline: int) -> dict[str, Any]:
        """The line as Priority stores it: its own discount unless the line states PERCENT."""
        percent = Decimal(str(line["PERCENT"])) if "PERCENT" in line else self.part_discounts.get(
            (customer, line.get("PARTNAME")), Decimal("0")
        )  # fmt: skip
        gross = Decimal(str(line.get("PRICE", 0))) * Decimal(str(line.get("TQUANT", 0)))
        return {**line, "KLINE": kline, "PERCENT": percent,
                "QPRICE": (gross * (100 - percent) / 100).quantize(Decimal("0.01"))}  # fmt: skip

    def _totals(self, order: dict[str, Any]) -> None:
        cent = Decimal("0.01")
        qprice = sum((li["QPRICE"] for li in order["ORDERITEMS_SUBFORM"]), Decimal("0"))
        dis = (qprice * (100 - self.order_discount) / 100).quantize(cent)
        vat = (dis * self.vat_rate).quantize(cent)
        order.update(QPRICE=qprice, PERCENT=self.order_discount, DISPRICE=dis, VAT=vat,
                     TOTPRICE=dis + vat)  # fmt: skip

    def _patch(self, entity: str, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.patch_bodies.append(body)
        match = re.search(r"ORDERS\('([^']+)'\)$", request.url.path)
        for order in self.orders if match else []:
            if order["ORDNAME"] == match.group(1):
                order.update(body)
                return self._json(200, order)
        return httpx.Response(404)

    def _form_error(self, status: int, text: str) -> httpx.Response:
        body = {
            "?xml": {"@version": "1.0", "@encoding": "utf-8", "@standalone": "yes"},
            "FORM": {"@TYPE": "ORDERS", "InterfaceErrors": {"@XmlFormat": "0", "text": text}},
        }
        return self._json(status, body)

    def _error(self, status: int, message: str) -> httpx.Response:
        return self._json(status, {"error": {"code": str(status), "message": message}})

    @staticmethod
    def _json(status: int, data: Any) -> httpx.Response:
        text = json.dumps(data, default=lambda d: float(d) if isinstance(d, Decimal) else str(d))
        return httpx.Response(status, text=text, headers={"Content-Type": "application/json"})
