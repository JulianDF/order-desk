# Order desk

AI-assisted order entry for a wholesale distributor. Customers order by WhatsApp, email and the website in their own words. The order desk drafts each order from the message with the right units, prices and stock, and a clerk approves every order before it reaches the ERP.

## The problem

Customers order by WhatsApp, email and the website, in their own words: "the big clear cups", "matching lids", "five packs of forks". A clerk works out which products and units they mean, looks up the customer's price and the stock, chases anything unclear, and types the order into the ERP by hand.

## What it does

- Reads incoming messages from WhatsApp, an order mailbox and a website form into one queue.
- Drafts an order from each message: the model picks the products, units and quantities the customer means, and lists what is unclear.
- Everything that commits the business is set by rules and data, not by the model: units, each customer's prices and available stock come straight from the ERP.
- Substitutes are offered only from an approved list.
- Anything unclear becomes a question to the customer. An order cannot be approved while a question to the customer is open or the stock data is out of date.
- The same order arriving on two channels is flagged as a duplicate. A clerk links it to the first request or keeps it as a separate order.
- A clerk approves every order.
- The ERP order number goes back to the customer on the same thread.

AI reads the message, rules hold the prices, a clerk approves.

### What the model does and does not decide

The model only proposes lines: which product, which unit, how many, and which references the message quotes. It never sets a price, a unit size, a stock figure or an approval. Prices, units and stock are read from the ERP connector, and the rules in `src/order_desk/rules/` decide what blocks approval. Without a model configured, drafting is off and the clerk adds the lines by hand.

### Created once in the ERP

Each request gets one order desk reference, unique in the database and fixed before the first attempt. Handoff looks up the reference in the ERP first (`find_order`), adopts an existing order if there is one, and only otherwise creates it. After a network error or timeout the request goes to an error state, and a retry starts again from the same look-up. What is guaranteed: the order desk looks the order up by its reference before every attempt, and after a create call that went unanswered it waits `HANDOFF_RETRY_WAIT_SECONDS` (default 120) before creating again, only looking the order up in the meantime. It cannot rule out a duplicate if the ERP finishes an unanswered create later than that. Concurrent handoffs of one request are reduced to one by an atomic claim in the database. Stock and the customer's prices are read again immediately before the order is created, and what is sent must equal what the clerk approved; otherwise approval is withdrawn. The order desk also reads back the total the ERP holds for the created order (when the ERP reports one). If it is not the approved total, the order stays submitted, the request shows both figures, and the customer confirmation waits until the clerk has checked the order in the ERP and sends it.

## How it connects

The order desk can connect to the message channels and ERP a wholesaler already uses.

| Direction | System | Connector type | What travels | Implemented here |
| --- | --- | --- | --- | --- |
| Input | WhatsApp Business Platform | Webhook | Incoming message | Yes, WhatsApp Cloud API |
| Input | Order mailbox (orders sent by email) | Webhook | New-mail notification | Yes, a signed webhook (see the note below) |
| Input | Website form | Webhook | Form submission | Yes, a signed webhook |
| Input | ERP, such as Priority, SAP Business One, NetSuite or Odoo | API | Catalog, price lists, stock | Priority |
| Output | ERP | API | Sales order, created once under a unique reference | Priority |
| Output | Customer's thread (WhatsApp or email) | API | ERP order number as confirmation | WhatsApp Messages API, SMTP |

What is in the code:

- **Priority**: OData REST API. Reads the catalog, customers, price lists and stock; creates a sales order by POST to `ORDERS`. Priority documents no idempotency key, so the order desk does the look-up described above before any retry. See [`connectors/priority/README.md`](src/order_desk/connectors/priority/README.md).
- **WhatsApp**: WhatsApp Cloud API webhook for inbound messages and the Messages API for replies. See [`connectors/whatsapp/README.md`](src/order_desk/connectors/whatsapp/README.md).
- **Website form**: a signed JSON webhook. A form has no thread, so replies to website requests go by email when the form gave an address. Anyone can fill in a form, so a customer recognised from its details is only suggested; the clerk confirms it. See [`connectors/webform/README.md`](src/order_desk/connectors/webform/README.md).
- **Order mailbox**: a signed webhook that takes a normalised new-mail notification, and SMTP for replies on the same thread. Gmail's own mechanism is `users.watch` with Cloud Pub/Sub, and Microsoft Graph uses change notifications. Neither posts to this webhook directly, so a small relay that adapts one of them to it is needed. That relay is not included. See [`connectors/mailbox/README.md`](src/order_desk/connectors/mailbox/README.md).

To add another ERP, implement the `ErpConnector` protocol in [`src/order_desk/connectors/base.py`](src/order_desk/connectors/base.py) in a new module under `src/order_desk/connectors/`, and register it in `connectors/factory.py` (`ERP_PROVIDERS` and `make_erp`).

## How to run it

You need Docker with Compose.

```
docker compose up --build
```

Then open http://127.0.0.1:8000.

### Demo mode

With no `.env` file and no keys, the app starts in demo mode. It loads synthetic data from the `demo/` folder (a catalog of 75 products, 10 customers and 15 requests, all invented), with a simulated ERP and simulated channels. The default brand name and logo are also a sample and can be replaced in the Branding dialog. The login is `admin` / `admin`, shown on the login page only while that default login is in use; set `ADMIN_PASSWORD` and the page no longer shows anything. The demo data is invented sample data and is loaded only in demo mode. See [`demo/README.md`](demo/README.md).

Demo mode applies when no model, ERP or channel variable is set (`LLM_PROVIDER`, `LLM_API_KEY`, `ERP_PROVIDER`, the WhatsApp variables, `WEBFORM_SECRET`, `MAILBOX_WEBHOOK_SECRET`). Setting any of them turns it off.

If you add only a model key to `.env`, the app leaves demo mode and then refuses to start, because outside demo mode it needs an ERP, an admin password and a secret key. The container exits with a message naming `ERP_PROVIDER`, `ADMIN_PASSWORD` and `SECRET_KEY`. Either set all three (see "Going live") or empty the model variables to return to demo mode.

The app logs a clear line at startup when it is in demo mode. Variables for a connector that does nothing in demo mode (`LLM_MODEL`, `LLM_BASE_URL`, `PRIORITY_*`, `SMTP_*`) do not turn demo mode off by themselves; if any are set while the deciding ones above are empty, the startup log lists them so a half-finished configuration is not silent.

Demo mode with the default login is for your own machine. `order-desk --host <address>` with an address other than loopback refuses to start in demo mode unless `ADMIN_PASSWORD` is set to something other than `admin`. Under Docker the container listens on all interfaces, so Compose passes the host side of the port mapping (from `APP_BIND`) as `PUBLISHED_BIND`, and the app applies the same rule to that address. If you change `APP_BIND` to a non-loopback address, set `ADMIN_PASSWORD` first, or the container will not start. This is checked inside the app only; it cannot see a firewall, a reverse proxy or a port mapping you add yourself, so putting the default login on a network by other means is still your responsibility.

### Going live

Copy `.env.example` to `.env` and fill in the values. Every value is optional in the file; an empty value means the default.

Outside demo mode the app refuses to start without an ERP (`ERP_PROVIDER`), with `ADMIN_PASSWORD` unset or equal to `admin`, or without `SECRET_KEY`.

| Variables | What they are for | Required when |
| --- | --- | --- |
| `SECRET_KEY` | Signs session cookies | Outside demo mode |
| `ADMIN_USERNAME`, `ADMIN_PASSWORD` | The single admin login (username defaults to `admin`) | Password outside demo mode |
| `DATABASE_URL`, `DATA_DIR` | Postgres URL; folder for uploads and the SQLite fallback | Optional. Compose sets both |
| `ERP_PROVIDER` | ERP connector to use (`priority`) | Outside demo mode |
| `PRIORITY_BASE_URL` | Service root, `https://<host>/odata/Priority/<tabula.ini>/<company>` | `ERP_PROVIDER=priority` |
| `PRIORITY_TOKEN`, or `PRIORITY_USERNAME` and `PRIORITY_PASSWORD` | Priority login | `ERP_PROVIDER=priority` |
| `PRIORITY_APP_ID`, `PRIORITY_APP_KEY`, `PRIORITY_TIMEOUT`, `PRIORITY_REFERENCE_FIELD`, `PRIORITY_BASE_PRICE_LIST`, `PRIORITY_WAREHOUSES`, `PRIORITY_PART_FILTER`, `PRIORITY_CURRENCY` | Licence headers, timeout and field choices for Priority | Optional |
| `LLM_PROVIDER`, `LLM_MODEL`, `LLM_API_KEY`, `LLM_BASE_URL` | Model used to draft orders | To draft from messages. `LLM_BASE_URL` is required for `openai_compatible` |
| `WHATSAPP_VERIFY_TOKEN`, `WHATSAPP_APP_SECRET`, `WHATSAPP_ACCESS_TOKEN`, `WHATSAPP_PHONE_NUMBER_ID`, `WHATSAPP_GRAPH_VERSION` | WhatsApp channel | WhatsApp in use (the first four are all required together) |
| `WEBFORM_SECRET`, `WEBFORM_REQUIRE_TIMESTAMP` | Website form channel | Website form in use |
| `MAILBOX_WEBHOOK_SECRET`, `MAILBOX_REQUIRE_TIMESTAMP` | Mailbox channel | Mailbox in use |
| `SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD`, `SMTP_FROM`, `SMTP_SECURITY` | Outgoing email (`starttls`, `ssl` or `none`) | Email replies and website confirmations |
| `STOCK_MAX_AGE_MINUTES`, `MAX_LINE_QTY`, `REQUEST_ID_PREFIX` | Stock freshness (default 60), largest line quantity (default 1000), request id prefix | Optional |
| `HANDOFF_RETRY_WAIT_SECONDS` | After a create call the ERP did not answer, how long a retry only looks the order up before it may create it again (default 120) | Optional |
| `CATALOG_LINKS_FILE` | Path of a JSON file of approved accessories (`fits`) and substitutes, for ERPs such as Priority that supply none: `{"fits": {"<sku>": ["<sku>", ...]}, "substitutes": {...}}`. Checked at startup and merged onto the catalog on every sync where the ERP gave no list. Example: [`catalog-links.example.json`](catalog-links.example.json). Without it, accessory lines stay blocked until the clerk unlinks them, and no substitute is offered | Optional |
| `CURRENCY` | ISO 4217 code shown with amounts, such as `ILS`, `USD` or `EUR`. Display only: prices come from the ERP in its currency (default `ILS` in demo mode, none otherwise) | Optional |
| `COOKIE_SECURE` | `true` or `false`: send the session cookie only over HTTPS. Empty is automatic: `false` in demo mode, `true` otherwise. Outside demo mode, reaching the app over plain HTTP (for example `http://127.0.0.1:8000`) needs `COOKIE_SECURE=false`, or login appears to succeed but the browser drops the cookie | Optional |
| `APP_BIND` | Compose only: host address and port to publish on (default `127.0.0.1:8000`) | Optional |

### Model provider

Set `LLM_PROVIDER` to `anthropic` or `openai_compatible`, set `LLM_MODEL`, and supply your own key in `LLM_API_KEY`. For `openai_compatible`, also set `LLM_BASE_URL` to the endpoint. The provider is not hard-coded.

### Webhooks

| URL | Verification |
| --- | --- |
| `/webhooks/whatsapp` | `X-Hub-Signature-256`, HMAC-SHA256 of the raw body with the app secret; `GET` answers Meta's verify-token handshake |
| `/webhooks/web` | `X-Signature-256: sha256=<hex>`, HMAC-SHA256 of the raw body with `WEBFORM_SECRET`; optional signed `X-Timestamp` |
| `/webhooks/email` | `X-Signature-256: sha256=<hex>`, HMAC-SHA256 of the raw body with `MAILBOX_WEBHOOK_SECRET`; optional signed `X-Timestamp` |

A request with a missing or wrong signature is rejected with 401 (403 for a wrong WhatsApp verify token) and nothing is ingested. Real webhooks need a public HTTPS address: a tunnel when running locally, or a domain with a certificate on a server. A channel's routes exist only when its settings are present.

### Network, data and branding

- `APP_BIND` sets where Compose publishes the app. The default, `127.0.0.1:8000`, is reachable from the same machine only. Put the app behind HTTPS before exposing it. Set `ADMIN_PASSWORD` before changing it to anything other than loopback.
- The app container runs as an unprivileged user (uid 10001) and has a health check on `/healthz`. A `uploads` volume created by an earlier image that ran as root needs `docker compose run --rm --user root app chown -R 10001:10001 /data` once.
- Login is limited to 5 failed attempts in 5 minutes per client address and user name, then answers 429 for about a minute. The counters are in memory and reset on restart. Changing `ADMIN_PASSWORD`, `ADMIN_USERNAME` or `SECRET_KEY` ends all sessions, and signing out ends the session on the server too. Sessions last 12 hours.
- Browser requests that change data must carry `X-Requested-With: order-desk` and come from the same origin; webhooks are exempt because they are signed. The interactive API docs (`/docs`, `/redoc`, `/openapi.json`) are switched off.
- Data persists in two Compose volumes: `pgdata` (Postgres) and `uploads` (mounted at `/data`, which holds uploaded brand files).
- The look is white-label. In the Branding dialog you can set the name, colours and a logo. Logos may be PNG, JPEG, WebP or SVG, up to 1 MB. SVG files are sanitised on upload. The default look can be replaced.

## Development

Requires Python 3.12 or later.

```
python3.12 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
ruff check .
pytest
pytest tests/rules/test_rules_edges.py::test_name   # a single test
TEST_DATABASE_URL=postgresql://user:pw@localhost/test_db pytest   # whole suite on Postgres (empties its tables)
order-desk --host 127.0.0.1 --port 8000              # run without Docker (SQLite under ./data)
```

Source layout:

```
src/order_desk/
  domain.py        plain data types
  rules/           pricing, checks and workflow; pure functions, no I/O
  extraction/      the model call (anthropic, openai_compatible, recorded demo extractor)
  connectors/      base.py protocols, one folder per system, simulated demo connectors
  store/           tables and repository
  service/         use cases: intake, drafting, clerk actions, handoff, confirmation
  api/             JSON API for the front end
  brand/           brand upload and SVG sanitising
  web/             static front end
demo/              synthetic sample data, loaded only in demo mode
```

Design notes are in [`docs/design.md`](docs/design.md) and the JSON API is described in [`docs/api.md`](docs/api.md).

## Limits and status

- One admin login. There are no user accounts or roles.
- WhatsApp free-form replies work only inside the 24-hour customer service window. Template messages are not sent, so a late confirmation fails and can be retried.
- The mailbox connector takes a signed webhook and sends by SMTP. Gmail and Microsoft 365 need a relay that adapts their notifications to it.
- The website form has no thread; replies to website requests go by email only when the form gave an address.
- Priority is the only real ERP connector. Its field assumptions (the order reference field, unit conversion, price-list order, customer-specific part prices not applied) are listed in its README.
- An ERP can still apply its own discounts or rounding. The Priority connector asks it not to, but whether every installation honours that is not confirmed; the comparison of totals is what catches it.
- Tables are created at startup. There are no database migrations.
- Webhooks are verified, but real webhooks need a public HTTPS address that you provide.

## Licence

MIT. See [`LICENSE`](LICENSE).
