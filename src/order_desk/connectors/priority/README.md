# Priority connector

Connects the order desk to Priority ERP through its OData REST API. Documentation used:
https://prioritysoftware.github.io/restapi/ (pages: introduction, authenticate, request,
query, modify).

## What it reads and writes

| Method | Request | Fields used |
| --- | --- | --- |
| `list_products` | `GET LOGPART` (filter `part_filter`, default `TYPE eq 'P'`, paged) | `PARTNAME`, `PARTDES`, `FAMILYDES`, `UNITNAME`, `PUNITNAME`, `CONV`, `BASEPLPRICE` |
| `list_products`, `get_stock` | `GET PARTBAL`, sorted on `PARTNAME` and `stock_key` | `PARTNAME`, `WARHSNAME`, `LOCNAME`, `CUSTNAME`, `BALANCE` (summed, negative counts as 0) |
| `list_customers` | `GET CUSTOMERS` with `CUSTPERSONNEL_SUBFORM` expanded | `CUSTNAME`, `CUSTDES`, `PHONE`, `EMAIL`, `ADDRESS`, `INACTIVEFLAG`; contacts: `NAME`, `CELLPHONE`, `PHONENUM`, `OFFICEPHONE`, `EMAIL`, `INACTIVE` |
| `get_prices` | `GET CUSTOMERS` with `CUSTPLIST_SUBFORM` and `CUSTPARTPRICE_SUBFORM` expanded, then `GET LOGPART` with `PARTINCUSTPLISTS_SUBFORM` expanded | customer: `PLNAME`, `ORD`; own prices: `PARTNAME`, `UNITNAME`, `PRICE`, `FROMDATE`, `EXPIRYDATE`; list lines: `PLNAME`, `QUANT`, `UNITNAME`, `PRICE`, `DPRICE`; part: `BASEPLPRICE` |
| `find_order` | `GET ORDERS` filtered on the reference field, with `ORDERITEMS_SUBFORM` expanded | `ORDNAME`, `REFERENCE`, `ORDSTATUSDES`, `DISPRICE`; lines: `KLINE`, `PARTNAME`, `TQUANT`, `TUNITNAME` |
| `create_order` | `POST ORDERS` with `ORDERITEMS_SUBFORM` as a deep insert | `CUSTNAME`, `REFERENCE`, lines: `PARTNAME`, `TQUANT`, `TUNITNAME`, `PRICE`, `PERCENT` (0), optional `ICODE`; then, only when the answer lacks it, `GET ORDERS('<number>')` for `DISPRICE` |
| after a rejected `create_order` | `GET ORDERS`, then `PATCH ORDERS('<number>')` | `ORDSTATUSDES` |

## How the data is read

Catalog and units. `Product.units` holds `piece: 1`, the part's `UNITNAME: 1`, and the
sales unit `PUNITNAME` with `CONV` when that is a whole number above 1. `UNITNAME` is the
plant (inventory) unit and `PUNITNAME` the purchase/sales unit, as the `$metadata`
descriptions say; `CONV` is described there only as the unit conversion rate. The
direction of `CONV` is read as base units per sales unit (see "Installation-dependent behaviour" below).
`TYPE` is `P` (product), `R` (raw material) or `O` (service) and decides what the default
filter lists; which types an installation sells differs, so set `part_filter` to match.

Stock. `PARTBAL.BALANCE` is the balance in the plant unit (the base unit); `TBALANCE` is the
same in the sales unit. There is one row per warehouse, location and status, so the
connector sums `BALANCE` over the rows of a SKU. Rows are read in pages with `$skip`, which
is only reliable on a sort that no two rows share, so they are sorted on `PARTNAME` and
`stock_key` (default `WARHSNAME`, `LOCNAME`, `CUSTNAME`); add the lot field to `stock_key`
if the installation keeps stock by lot. `WARHSNAME` is the warehouse, `TYPE` is the
kind of warehouse (`D`, `F`, `W`) and `CUSTNAME` on a stock row is the stock status or the
customer the stock belongs to. Use `warehouses` or `stock_filter` (an OData expression on
`PARTBAL`, for example `TYPE ne 'F'`) to count only what may be sold. A part with no
`PARTBAL` row has stock 0.

`BALANCE` is stock on hand. An open sales order does not lower it; the shipment does. The
connector therefore declares `order_stock_lag` (default one day), and the order desk
subtracts its own orders submitted within that period, and any whose create call has an
unknown outcome, from every stock figure it reads. What this does not cover:

- open orders entered in Priority by anyone else, which on-hand stock never shows;
- requests that are approved but not yet handed off, which reserve nothing: two of them can
  each pass the stock check, and the second handoff is stopped only when the first has
  created its order;
- an order shipped within the lag, which is then counted twice (on-hand already lower, and
  subtracted again) until the lag has passed. The error is on the safe side: stock looks
  lower, not higher.

Set `order_stock_lag` to how long orders usually wait for shipment, or to zero to use
`BALANCE` as it is.

Customers. Phone numbers come from `CUSTOMERS.PHONE` and the contacts' `CELLPHONE`,
`PHONENUM` and `OFFICEPHONE`; e-mail addresses from `CUSTOMERS.EMAIL` and the contacts'
`EMAIL`. The contact field `PHONE` is a number that is not a telephone number and is not
used. `Customer.contact` is the first active contact's `NAME`. `customer_filter` limits the list.

Prices. `get_prices` returns the price per base unit and looks in this order: the
customer's own part price (`CUSTPARTPRICE_SUBFORM`, only inside `FROMDATE` and
`EXPIRYDATE`, compared with today's date in `timezone`, default UTC; set it to the
company's zone, since Priority dates are its calendar days), then the customer's price lists by `ORD` from the lowest up, then
`base_price_list` (default `Base`), then `LOGPART.BASEPLPRICE`. A SKU with no price, or a
price of 0, is left out, so the caller can block the line. In a price list line `QUANT` is
a quantity break: the price holds from that quantity upward, and the line with the lowest
`QUANT` is used because the order desk has one price per line. `DPRICE` (the price after the
line's own `PERCENT`) is used, falling back to `PRICE`. A price list line is per its own
`UNITNAME`; a line in a unit other than the part's `UNITNAME` is used only when that unit
is the sales unit and `CONV` is 1, otherwise it is ignored rather than converted.

`Product.fits` and `Product.substitutes` are order desk configuration. Priority's data model
does not carry them, so they stay empty here. The order `note` is not sent.

## Creating an order

The body is `CUSTNAME`, the reference field, and `ORDERITEMS_SUBFORM` with one entry per
line. Each line carries `PARTNAME`, `TQUANT` (quantity in the unit sent), `TUNITNAME` (the
part's `UNITNAME`, read first with one `GET LOGPART`), `PRICE` (the customer price per
base unit, written as the exact decimal, never rounded through a float), `PERCENT` (always 0,
see below) and `ICODE` when `currency` is set. The order desk sends base units, so the
quantity is in the unit sent and `QUANT` (the base quantity) follows from it.

- The connector sends `PRICE` on every line, and the order total check described below flags
  a difference. Priority also records where a price came from (`PRSOURCENAME` on the line), which does not change a price that was sent.
- A line that does not state its `PERCENT` can get the customer's own part discount from
  Priority, so its total would be lower than the price sent times the quantity. The
  connector therefore sends `PERCENT: 0` on every line (`zero_line_discount`, on by default)
  so that the price the order desk sent is the price Priority holds. Set
  `zero_line_discount=False` to let Priority discount as it normally would.
- The order total the ERP holds is returned as `ErpOrder.total`, from `ORDERS.DISPRICE`, on
  `create_order` (from the POST answer, else one read of the new order) and on `find_order`.
  The `$metadata` descriptions: `QPRICE` is "total price", `DISPRICE` "price after discount",
  `VAT` the tax and `TOTPRICE` "price including VAT". `DISPRICE` is the figure before tax and
  after every discount, including the order's general discount (`PERCENT` on the header),
  which is the one comparable with the total the order desk approved. The service compares it
  with the approved total to the cent; a difference is flagged, not undone (see
  `docs/design.md`, "ERP total check"). A total that cannot be read is left empty, which is
  never flagged.
- The order is created in the initial status (`Draft`). Header and line totals
  (`QPRICE`, `DISPRICE`, `TOTPRICE`), the currency (`CODE`) and the tax code are filled by
  Priority.
- The order number (`ORDNAME`) is in the response of the POST.
- A rejected line can leave the order header behind: Priority creates the header first
  and can keep it, with the lines it accepted before the bad one. After any `ErpRejected` the
  connector sets every live order carrying this reference to `cancel_status` (default
  `Canceled`; Priority does not delete orders). The order desk creates only after
  `find_order` found no live order with the reference, so whatever carries it then is what
  the rejected call left. Set `cancel_status=""` to leave leftovers alone.

## Created once

Priority documents no idempotency key. A second POST creates a second order, because the
order number (`ORDNAME`) is assigned by the server. The order desk reference is stored in
`ORDERS.REFERENCE` (the customer purchase order field, 25 characters, filterable), so the
customer's own purchase order number is not sent with the order; point `reference_field`
elsewhere if it must be. The caller must call `find_order(reference)` before any retry,
especially after `ErpUnavailable`, when the order may already exist.

`find_order` counts only live orders: an order in `cancel_status` and a header with no lines
(the leftover of a rejected create) are skipped. It returns the order's lines (`PARTNAME`,
`TQUANT` in the base unit sent), so the order desk can see that an order found by reference
is not the one it sent, such as a header that kept only some of its lines, and stops for a
person instead of adopting it. More than one live order with the reference raises
`ErpAmbiguous`. The connector never retries anything itself, and it rejects a reference
longer than the field before sending. Use `reference_field` to point at another field (`BOOKNUM`,
16 characters, or `DETAILS`, 24 characters) if `REFERENCE` is in use.

Priority ignores a `$filter` on a field it does not know and answers with unrelated rows.
`find_order` therefore checks that the row it got carries the reference and raises
`ErpRejected` if not, instead of treating an arbitrary order as the one it asked for.

## Configuration (constructor arguments, no environment reads)

`PriorityClient(base_url, username, password, token="", app_id="", app_key="", timeout=30.0,
page_size=500, transport=None)`

- `base_url`: service root with the company segment, `https://<host>/odata/Priority/<tabula.ini>/<company>`.
- Basic authentication, or a personal access token (`token=`), sent as user name with the
  literal password `PAT`, as the authentication page describes.
- `app_id`, `app_key`: the `X-App-Id` and `X-App-Key` licence headers; requests without them use
  generic API licensing.

`PriorityConnector(client, reference_field="REFERENCE", reference_max_length=25,
base_price_list="Base", warehouses=(), part_filter="TYPE eq 'P'", customer_filter="",
stock_filter="", cancel_status="Canceled", currency="", zero_line_discount=True,
stock_key=("WARHSNAME", "LOCNAME", "CUSTNAME"), order_stock_lag=timedelta(days=1),
clock=None, timezone=UTC)`

Settings that map to these options: `PRIORITY_REFERENCE_FIELD`, `PRIORITY_BASE_PRICE_LIST`,
`PRIORITY_WAREHOUSES`, `PRIORITY_PART_FILTER`, `PRIORITY_CURRENCY`,
`PRIORITY_STOCK_KEY` (comma separated), `PRIORITY_ORDER_STOCK_LAG_HOURS` (default 24) and
`PRIORITY_TIMEZONE` (an IANA zone name such as `Asia/Jerusalem`; an unknown name stops
startup).

Errors: network errors, timeouts, 5xx and 429 raise `ErpUnavailable`. Other 4xx raise
`ErpRejected` with the ERP's message. A rule violation on a write answers 400 with the form's
interface errors, `{"FORM": {"InterfaceErrors": {"text": ...}}}` (a string or a list), in the
language of the API user; older servers send the same as XML, and other errors use
`{"error": {"message": ...}}`. A proxy in front of the server can answer with an HTML page,
which is reduced to its text. An unknown form answers 404 with no body. A failed login is
never retried: the docs describe a lock after 3 failed attempts in 10 minutes, answered with
429 for 30 minutes. Fair use allows 100 calls a minute per tenant. A `$filter` containing a
path such as `any(p:p/PLNAME eq 'X')` or a `*` in a value can be refused by a proxy with 403,
so the connector filters on top-level fields only.

## Installation-dependent behaviour

- Direction of `CONV`. Its description says only "unit conversion rate". A part with a
  different sales unit is listed with that unit only when `CONV` is above 1, read as base
  units per sales unit. Check it against a part of your own before relying on sales units.
- Order line units. Only the part's own unit is sent as `TUNITNAME`. Price list lines in a
  unit other than the part's are not converted.
- Sellable stock. Which `PARTBAL` rows a business may sell (production-floor warehouses,
  stock status, stock belonging to a customer) depends on the installation. The default
  counts every row; set `warehouses` or `stock_filter` to match yours.
- Discounts. Customer discounts (`CUSTPARTDISC_SUBFORM`, `CUSTDISCOUNT_SUBFORM`, family
  discounts and bonuses) are not read. The connector sends `PERCENT: 0` on lines; whether
  that also stops every kind of discount, and whether line discounts can be set at all,
  depends on the installation. The order's general discount (header `PERCENT`) is not
  touched and lowers `DISPRICE`. The total comparison is what catches any of these.
- `DISPRICE` in the POST answer. When the answer does not carry it, the connector reads the
  order again.
- Price list priority. `ORD` in `CUSTPLIST_SUBFORM` is read as ascending priority (lowest
  first) when one customer holds two lists. If your installation orders them differently,
  the total comparison will show the difference.
- Releasing orders. New orders are left in the status the installation gives them.
  `cancel_status` must match the status text in the language of the API user.
- Currency. A price list's currency (`PRICELIST.CODE`) is not compared with the order's
  (`ORDERS.CODE`); prices are used as numbers, so a customer on a price list in another
  currency than the order's is not detected.
- Permissions and defaults. What the API user may do, whether the reference field is free
  to use, and the status and line due date a new order gets depend on the installation's
  configuration; the due date may need setting by the ERP's own workflow.
- Balance row identity. `stock_key` lists the `PARTBAL` fields that make a balance row
  unique. Parts kept by lot or serial number may need more fields.
- Server version. `$select` inside `$expand` and nested `$top` follow the OData
  specification. On-premise versions below 19.1 return XML errors, which the client parses
  as well as JSON errors.
- Rate limit. The connector does not throttle itself to the fair use limit (100 calls a
  minute); a large catalog read needs roughly one call per page of `page_size` parts plus
  one per page of stock rows.

## Tests

`tests/connectors/priority/` runs the connector against an in-process fake
(`fake_priority.py`) that can fail before creating an order, fail after creating one, reject
a line (leaving a header behind, with or without some of its lines) or reject outright. The
fake server's responses follow the Priority REST API documentation (including the
interface-errors body). Run them with the project's normal test command.
