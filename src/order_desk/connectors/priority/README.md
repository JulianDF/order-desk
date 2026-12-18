# Priority connector

Connects the order desk to Priority ERP through its OData REST API. Documentation used:
https://prioritysoftware.github.io/restapi/ (pages: introduction, authenticate, request,
query, modify).

## What it reads and writes

| Method | Request | Fields used |
| --- | --- | --- |
| `list_products` | `GET LOGPART` (filter `part_filter`, default `TYPE eq 'P'`, paged) | `PARTNAME`, `PARTDES`, `FAMILYDES`, `UNITNAME`, `PUNITNAME`, `CONV`, `BASEPLPRICE` |
| `list_products`, `get_stock` | `GET PARTBAL` | `PARTNAME`, `WARHSNAME`, `BALANCE` (summed, negative counts as 0) |
| `list_customers` | `GET CUSTOMERS` with `CUSTPERSONNEL_SUBFORM` expanded | `CUSTNAME`, `CUSTDES`, `PHONE`, `EMAIL`, `ADDRESS`, `INACTIVEFLAG`; contacts: `NAME`, `CELLPHONE`, `PHONENUM`, `OFFICEPHONE`, `EMAIL`, `INACTIVE` |
| `get_prices` | `GET CUSTOMERS` with `CUSTPLIST_SUBFORM` and `CUSTPARTPRICE_SUBFORM` expanded, then `GET LOGPART` with `PARTINCUSTPLISTS_SUBFORM` expanded | customer: `PLNAME`, `ORD`; own prices: `PARTNAME`, `UNITNAME`, `PRICE`, `FROMDATE`, `EXPIRYDATE`; list lines: `PLNAME`, `QUANT`, `UNITNAME`, `PRICE`, `DPRICE`; part: `BASEPLPRICE` |
| `find_order` | `GET ORDERS` filtered on the reference field, with `ORDERITEMS_SUBFORM` expanded | `ORDNAME`, `REFERENCE`, `DISPRICE`, `KLINE` |
| `create_order` | `POST ORDERS` with `ORDERITEMS_SUBFORM` as a deep insert | `CUSTNAME`, `REFERENCE`, lines: `PARTNAME`, `TQUANT`, `TUNITNAME`, `PRICE`, `PERCENT` (0), optional `ICODE`; then, only when the answer lacks it, `GET ORDERS('<number>')` for `DISPRICE` |
| after a rejected `create_order` | `GET ORDERS`, then `PATCH ORDERS('<number>')` | `ORDSTATUSDES` |

## How the data is read

Catalog and units. `Product.units` holds `piece: 1`, the part's `UNITNAME: 1`, and the
sales unit `PUNITNAME` with `CONV` when that is a whole number above 1. `UNITNAME` is the
plant (inventory) unit and `PUNITNAME` the purchase/sales unit, as the `$metadata`
descriptions say; `CONV` is described there only as the unit conversion rate. The
direction of `CONV` is read as base units per sales unit, which is an assumption (see below).
`TYPE` is `P` (product), `R` (raw material) or `O` (service) and decides what the default
filter lists; which types an installation sells differs, so set `part_filter` to match.

Stock. `PARTBAL.BALANCE` is the balance in the plant unit (the base unit); `TBALANCE` is the
same in the sales unit. There is one row per warehouse, location and status, so the
connector sums `BALANCE` over the rows of a SKU. `WARHSNAME` is the warehouse, `TYPE` is the
kind of warehouse (`D`, `F`, `W`) and `CUSTNAME` on a stock row is the stock status or the
customer the stock belongs to. Use `warehouses` or `stock_filter` (an OData expression on
`PARTBAL`, for example `TYPE ne 'F'`) to count only what may be sold. A part with no
`PARTBAL` row has stock 0.

Customers. Phone numbers come from `CUSTOMERS.PHONE` and the contacts' `CELLPHONE`,
`PHONENUM` and `OFFICEPHONE`; e-mail addresses from `CUSTOMERS.EMAIL` and the contacts'
`EMAIL`. The contact field `PHONE` is a number that is not a telephone number and is not
used. `Customer.contact` is the first active contact's `NAME`. `customer_filter` limits the list.

Prices. `get_prices` returns the price per base unit and looks in this order: the
customer's own part price (`CUSTPARTPRICE_SUBFORM`, only inside `FROMDATE` and
`EXPIRYDATE`), then the customer's price lists by `ORD` from the lowest up, then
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
base unit), `PERCENT` (always 0, see below) and `ICODE` when `currency` is set. The order desk sends base units, so the
quantity is in the unit sent and `QUANT` (the base quantity) follows from it.

- Priority keeps the `PRICE` it is sent. It also records where a price came from
  (`PRSOURCENAME` on the line), which does not change a price that was sent.
- Priority applies the customer's own part discount to a line that does not state its
  `PERCENT`: a line sent at price 249 can come back with `PERCENT` 8 and a line total of
  229.08. The connector therefore sends `PERCENT: 0` on every line (`zero_line_discount`, on
  by default) so that the price the order desk sent is the price Priority holds. Set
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
- A rejected line does not roll the order back: Priority creates the header first and keeps
  it. After any `ErpRejected` the connector looks for a header with this reference and no
  lines and sets its status to `cancel_status` (default `Canceled`; Priority does not
  delete orders). `find_order` ignores an order with no lines, so such a leftover is never
  adopted as the order. Set `cancel_status=""` to leave the leftover alone.

## Created once

Priority documents no idempotency key. A second POST creates a second order, because the
order number (`ORDNAME`) is assigned by the server. The order desk reference is stored in
`ORDERS.REFERENCE` (the customer purchase order field, 25 characters, filterable). The
caller must call `find_order(reference)` before any retry, especially after `ErpUnavailable`,
when the order may already exist. A cancelled order still carries its reference, so it is
found too. The connector never retries anything itself, and it rejects a reference longer
than the field before sending. Use `reference_field` to point at another field (`BOOKNUM`,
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
stock_filter="", cancel_status="Canceled", currency="")`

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

## Not confirmed

- The direction of `CONV`. Its description says only "unit conversion rate". The part table
  of the documentation's demo service holds no part whose `CONV` is not 1, so no direction
  could be read from data. Parts with a different sales unit are listed with that unit only
  when `CONV` is above 1, read as base units per sales unit. Check it against a part of your
  own before relying on sales units.
- Whether `TUNITNAME` other than the part's own `UNITNAME` is accepted on an order line, and
  how `TQUANT` and `QUANT` relate then. Only the part's own unit is sent.
- Price list lines in a unit other than the part's: not converted, see above.
- Which `PARTBAL` rows a business may sell (production-floor warehouses, stock status,
  stock belonging to a customer) depends on the installation: set `warehouses` or
  `stock_filter`. The default counts every row.
- Customer discounts (`CUSTPARTDISC_SUBFORM`, `CUSTDISCOUNT_SUBFORM`, family discounts and
  bonuses) are not read. Whether `PERCENT: 0` also stops every kind of discount (family
  discounts, bonuses), and whether an installation lets a line discount be set at all, is not
  confirmed. The order's general discount (header `PERCENT`) is not touched and lowers
  `DISPRICE`. The total comparison is what catches any of these.
- Whether the POST answer always carries `DISPRICE`; the connector reads the order again when
  it does not.
- The meaning of `ORD` in `CUSTPLIST_SUBFORM` is read as ascending priority (lowest first),
  from one customer holding two lists. Whether Priority applies the same rule when it prices
  an order itself is not confirmed.
- Whether an order can be released (status change from Draft) from the API, and whether
  `cancel_status` text is the same in every language of the API user.
- A price list's currency (`PRICELIST.CODE`) versus the order's currency (`ORDERS.CODE`):
  prices are used as numbers; a customer on a price list in another currency than the
  order's is not detected.
- Whether the demo user's permissions equal those of a production API user. The reference
  field being free to use, the default status and the line due date a new order gets
  (a fixed past date was seen) depend on the installation's configuration.
- `$select` inside `$expand` and nested `$top` are used as the OData specification allows;
  on-premise versions below 19.1 (XML errors) were not exercised.
- Fair use limits (100 calls a minute) were not approached; a large catalog read needs
  roughly one call per page of `page_size` parts plus one per page of stock rows.

## Tests

`tests/connectors/priority/` runs the connector against an in-process fake
(`fake_priority.py`) that can fail before creating an order, fail after creating one, reject
a line (leaving a header behind) or reject outright. Its response shapes follow what Priority
sends (including the interface-errors body). No test touches the network.
