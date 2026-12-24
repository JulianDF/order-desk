# Order Desk

Order Desk turns wholesale orders from WhatsApp, email and web forms into drafts for a clerk to approve. The ERP supplies the catalog, customer prices and available stock.

[Watch the walkthrough](https://julianfeder.me/work/kav-order-desk/) · [Run locally](#how-to-run-it) · [Testing](#development) · [Deployment limits](#limits-and-security-notes)

[![Order Desk walkthrough preview](https://julianfeder.me/media/kav-walkthrough.jpg)](https://julianfeder.me/work/kav-order-desk/)

## Business problem

Customers order by WhatsApp, email and the website, in their own words: "the big clear cups", "matching lids", "five packs of forks". A clerk works out which products and units they mean, looks up the customer's price and the stock, chases anything unclear, and types the order into the ERP by hand.

## Workflow and integrations

```mermaid
flowchart TD
  A[WhatsApp, email or web form] --> B[AI proposes order lines]
  C[ERP catalog, without prices or stock] --> B
  B --> D[Rules check units and duplicates, using ERP prices and stock]
  D --> E{Clerk reviews}
  E -->|Unclear| F[Ask customer]
  F -->|Reply| B
  E -->|Confirmed| G[Clerk approves]
  G --> H[Re-read stock and prices, look up the order reference]
  H -->|Changed, approval withdrawn| E
  H --> I[Create Priority sales order]
  I --> J[Confirm order number by WhatsApp or email]
```

### Design decisions

A request for five packs can mean very different quantities across products. The clerk checks the proposed match and unit before submission. A unique order reference helps prevent duplicate entries when a handoff needs a retry.

### Validation and deployment

The demo includes 75 products, 10 customers and 15 requests, all synthetic. Try an ambiguous item and a duplicate request with the simulated ERP.

- Demo mode calls no model. Its drafts are pre-written samples, so it shows the workflow, not how well a model reads orders.
- A small [evaluation with a real model](evals/README.md) ran on 47 synthetic messages. `claude-sonnet-5-5` drafted 44 orders exactly right in each of two runs and flagged all 21 unsettled fields instead of guessing. One line per run was wrong with its product marked certain: a price question drafted as an order. Median latency was 2.1 seconds, and a request cost about $0.003 with a warm prompt cache or $0.017 without. A coding agent wrote both the messages and the labels, so this is not an accuracy figure for real customers.
- The Priority connector is tested against an [in-process fake](tests/connectors/priority/fake_priority.py) that follows Priority's REST documentation. Validate the handoff on your own installation before live use.
- The WhatsApp confirmation template has [not been tried against a live WhatsApp Business account](src/order_desk/connectors/whatsapp/README.md).
- The in-memory queue assumes a single app process.

### My role

I made all the product decisions and devised the business logic. The engineering was done with coding agents, and I tested and reviewed the result.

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

The model only proposes lines: which product, which unit, how many, and which references the message quotes. It never sets a price, a unit size, a stock figure or an approval. Prices, units and stock are read from the ERP connector, and the rules in `src/order_desk/rules/` decide what blocks approval. In a live installation with no model configured, drafting is off and the clerk adds the lines by hand. Demo mode calls no model and uses pre-written sample drafts.

### Created once in the ERP

Each request gets one order desk reference, unique in the database and fixed before the first attempt. Before every attempt the order desk looks the reference up in the ERP (`find_order`), adopts a matching order if there is one, and only otherwise creates it. Concurrent handoffs of one request are reduced to one by an atomic claim in the database. What a create call sends is stored first, and while a create call is unanswered the request is locked: a retry only looks the order up for `HANDOFF_RETRY_WAIT_SECONDS` (default 120) before it may create again. A duplicate cannot be ruled out if the ERP finishes an unanswered create later than that.

An ERP order that does not match what was sent, or two orders carrying one reference, puts the request in a "Check ERP order" state and nothing goes to the customer until the clerk has resolved it in the ERP. Stock and the customer's prices are read again immediately before the order is created, and what is sent must equal what the clerk approved; otherwise approval is withdrawn. When the ERP reports an order total and it differs from the approved total, the order stays submitted, the request shows both figures, and the customer confirmation waits until the clerk has checked the order and sends it.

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

With no `.env` file and no keys, the app starts in demo mode. It loads synthetic data from the `demo/` folder (a catalog of 75 products, 10 customers and 15 requests, all invented), with a simulated ERP and simulated channels. The default brand name and logo are also a sample and can be replaced in the Branding dialog. The login is `admin` / `admin`, shown on the login page only while that default login is in use. The demo data is invented sample data and is loaded only in demo mode. No model is called: the drafts are pre-written samples, returned by [`extraction/recorded.py`](src/order_desk/extraction/recorded.py). See [`demo/README.md`](demo/README.md).

`DEMO_MODE` is optional. Empty, demo mode applies when no model, ERP or channel variable is set (`LLM_PROVIDER`, `LLM_API_KEY`, `ERP_PROVIDER`, the WhatsApp variables, `WEBFORM_SECRET`, `MAILBOX_WEBHOOK_SECRET`). A half-configured setup is refused at startup instead of silently falling back to demo: if those are all empty but any other connector setting, `ADMIN_PASSWORD` or `SECRET_KEY` is set, the container exits with a message naming what is set. To run the demo on purpose with your own password, set `DEMO_MODE=true`; it accepts `ADMIN_PASSWORD` and `SECRET_KEY` but no connector settings. `DEMO_MODE=false` insists on a live installation.

Demo mode with the default login is for your own machine. `order-desk --host <address>` with an address other than loopback refuses to start in that case. Under Docker the container listens on all interfaces, so Compose passes the host side of the port mapping (from `APP_BIND`) as `PUBLISHED_BIND`, and the app applies the same rule to that address. To publish demo mode on a non-loopback address, set `DEMO_MODE=true` and your own `ADMIN_PASSWORD` first. An app started another way (for example `uvicorn order_desk.app:create_app --factory`) refuses requests that arrive on a non-loopback address while the default login is in use. The checks cannot see a firewall, a reverse proxy or a port mapping you add yourself, so putting the default login on a network by other means is still your responsibility.

### Going live

Copy `.env.example` to `.env` and fill in the values. Every value is optional in the file; an empty value means the default.

Outside demo mode the app refuses to start without an ERP (`ERP_PROVIDER`), without `ADMIN_PASSWORD` (at least 12 characters, not `admin`), or without `SECRET_KEY` (at least 32 characters).

| Variables | What they are for | Required when |
| --- | --- | --- |
| `DEMO_MODE` | `true` or `false`; see "Demo mode" | Optional |
| `SECRET_KEY` | Signs session cookies, at least 32 characters. Generate one with `python -c "import secrets; print(secrets.token_urlsafe(32))"` | Outside demo mode |
| `ADMIN_USERNAME`, `ADMIN_PASSWORD` | The admin login (username defaults to `admin`); password at least 12 characters. The admin can add more users in the app (see below) | Password outside demo mode |
| `DATABASE_URL`, `DATA_DIR` | Postgres URL; folder for uploads and the SQLite fallback | Optional. Compose sets both |
| `POSTGRES_PASSWORD` | Compose only: password of the bundled Postgres (default `orderdesk`). Letters, digits, `-`, `_` and `.` only. Set it before the first start: the database keeps the first one | Optional, recommended |
| `FORWARDED_ALLOW_IPS`, `PUBLIC_ORIGIN` | Reverse proxy settings; see "Behind a reverse proxy" | Behind a reverse proxy |
| `ERP_PROVIDER` | ERP connector to use (`priority`) | Outside demo mode |
| `PRIORITY_BASE_URL` | Service root, `https://<host>/odata/Priority/<tabula.ini>/<company>` | `ERP_PROVIDER=priority` |
| `PRIORITY_TOKEN`, or `PRIORITY_USERNAME` and `PRIORITY_PASSWORD` | Priority login | `ERP_PROVIDER=priority` |
| `PRIORITY_APP_ID`, `PRIORITY_APP_KEY`, `PRIORITY_TIMEOUT`, `PRIORITY_REFERENCE_FIELD`, `PRIORITY_BASE_PRICE_LIST`, `PRIORITY_WAREHOUSES`, `PRIORITY_PART_FILTER`, `PRIORITY_CURRENCY`, `PRIORITY_STOCK_KEY` | Licence headers, timeout and field choices for Priority | Optional |
| `PRIORITY_ORDER_STOCK_LAG_HOURS` | Hours an order can be missing from Priority's stock figure (it drops at shipment); the desk subtracts its own orders of that period (default 24) | Optional |
| `PRIORITY_TIMEZONE` | The company's time zone for price validity dates, such as `Asia/Jerusalem` (default UTC) | Optional |
| `LLM_PROVIDER`, `LLM_MODEL`, `LLM_API_KEY`, `LLM_BASE_URL` | Model used to draft orders | To draft from messages. `LLM_BASE_URL` is required for `openai_compatible` |
| `LLM_TOKEN_LIMIT_PARAM` | `openai_compatible` only: `max_tokens` or `max_completion_tokens` (default: chosen from the endpoint) | Optional |
| `WHATSAPP_VERIFY_TOKEN`, `WHATSAPP_APP_SECRET`, `WHATSAPP_ACCESS_TOKEN`, `WHATSAPP_PHONE_NUMBER_ID`, `WHATSAPP_GRAPH_VERSION` | WhatsApp channel | WhatsApp in use (the first four are all required together) |
| `WHATSAPP_CONFIRMATION_TEMPLATE`, `WHATSAPP_TEMPLATE_LANGUAGE` | Approved template (one body parameter, the order number) used when the customer's last message is over 24 hours old, and its language code (default `en`). Without a template such a confirmation fails and the clerk is told why | Optional |
| `WEBFORM_SECRET`, `WEBFORM_REQUIRE_TIMESTAMP` | Website form channel. A signed `X-Timestamp` is required unless the second is `false` | Website form in use |
| `MAILBOX_WEBHOOK_SECRET`, `MAILBOX_REQUIRE_TIMESTAMP` | Mailbox channel. Same timestamp rule | Mailbox in use |
| `MAILBOX_TRUST_SENDER` | `true` only if the mail relay accepts nothing but DMARC-authenticated mail (default `false`) | Optional |
| `SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD`, `SMTP_FROM`, `SMTP_SECURITY` | Outgoing email (`starttls`, `ssl` or `none`) | Email replies and website confirmations |
| `DEFAULT_PHONE_COUNTRY_CODE` | Country calling code, such as `972`, applied to phone numbers written with a leading 0 when recognising customers. Without it a national number matches only the same national number | Optional |
| `INBOUND_RATE_PER_SENDER` | Messages per sender per hour that get an AI draft; later ones are stored and flagged for the clerk. `0` is no limit (default 30) | Optional |
| `STOCK_MAX_AGE_MINUTES`, `MAX_LINE_QTY`, `REQUEST_ID_PREFIX` | Stock freshness (default 60), largest line quantity (default 1000), request id prefix (at most 8 letters, digits, `-` or `_`) | Optional |
| `HANDOFF_RETRY_WAIT_SECONDS` | After a create call the ERP did not answer, how long a retry only looks the order up before it may create it again (default 120) | Optional |
| `CATALOG_LINKS_FILE` | Path of a JSON file of approved accessories (`fits`) and substitutes, for ERPs such as Priority that supply none: `{"fits": {"<sku>": ["<sku>", ...]}, "substitutes": {...}}`. Checked at startup and merged onto the catalog on every sync where the ERP gave no list. Example: [`catalog-links.example.json`](catalog-links.example.json). Under Compose, uncomment the volume line in `docker-compose.yml` that mounts the file at `/config/catalog-links.json` and set `CATALOG_LINKS_FILE=/config/catalog-links.json`. Without it, accessory lines stay blocked until the clerk unlinks them, and no substitute is offered | Optional |
| `CURRENCY` | ISO 4217 code shown with amounts, such as `ILS`, `USD` or `EUR`. Display only: prices come from the ERP in its currency (default `ILS` in demo mode, none otherwise) | Optional |
| `COOKIE_SECURE` | `true` or `false`: send the session cookie only over HTTPS. Empty is automatic: `false` in demo mode, `true` otherwise. Outside demo mode, reaching the app over plain HTTP (for example `http://127.0.0.1:8000`) needs `COOKIE_SECURE=false`, or login appears to succeed but the browser drops the cookie | Optional |
| `APP_BIND` | Compose only: host address and port to publish on (default `127.0.0.1:8000`) | Optional |

### Model provider

Set `LLM_PROVIDER` to `anthropic` or `openai_compatible`, set `LLM_MODEL`, and supply your own key in `LLM_API_KEY`. For `openai_compatible`, also set `LLM_BASE_URL` to the endpoint. The provider is not hard-coded.

### Webhooks

| URL | Verification |
| --- | --- |
| `/webhooks/whatsapp` | `X-Hub-Signature-256`, HMAC-SHA256 of the raw body with the app secret; `GET` answers Meta's verify-token handshake |
| `/webhooks/web` | `X-Signature-256: sha256=<hex>`, HMAC-SHA256 of `<X-Timestamp>.<raw body>` with `WEBFORM_SECRET`; a signed `X-Timestamp` (unix seconds, at most 5 minutes old) is required by default |
| `/webhooks/email` | The same scheme with `MAILBOX_WEBHOOK_SECRET` |

A request with a missing or wrong signature is rejected with 401 (403 for a wrong WhatsApp verify token) and nothing is ingested. A body over 1 MB is refused with 413. Setting `WEBFORM_REQUIRE_TIMESTAMP` or `MAILBOX_REQUIRE_TIMESTAMP` to `false` accepts unsigned timestamps, which removes replay protection. Real webhooks need a public HTTPS address: a tunnel when running locally, or a domain with a certificate on a server. A channel's routes exist only when its settings are present.

The mailbox relay should pass `"auth": {"dmarc": "pass"}` for mail that passed DMARC. Without it, an email whose address matches a customer account only suggests that account to the clerk, who confirms it before prices apply.

### Behind a reverse proxy

The stack has no TLS termination. Put it behind an HTTPS reverse proxy before exposing it, and:

- Set `FORWARDED_ALLOW_IPS` to the proxy's address (comma-separated IPs or networks; `*` trusts every address). The app then takes the client address from `X-Forwarded-For` and the scheme from `X-Forwarded-Proto`, so the login delay counts each client by its own address. Empty trusts no proxy. If you start the app with `uvicorn order_desk.app:create_app --factory` instead, uvicorn's own `FORWARDED_ALLOW_IPS` handling applies.
- Set `PUBLIC_ORIGIN` to the address users open, such as `https://orders.example.com`, or have the proxy forward the original `Host` header. Browser requests that change data are checked against it.
- Keep `COOKIE_SECURE` on automatic (secure) once the app is reached over HTTPS.

### Users and roles

The admin from `ADMIN_USERNAME` and `ADMIN_PASSWORD` is the bootstrap account. It is not stored in the database and its password comes only from the environment. In the Users dialog (sidebar, admin only) the admin adds clerk accounts: a user name (3 to 64 characters: letters, digits, dot, dash, underscore or @; unique ignoring case; not the admin's name) and a password of at least 12 characters. The admin can reset a password, deactivate and reactivate an account, and delete it. Passwords are stored as salted scrypt hashes.

- A clerk can do everything the desk offers: the queue, drafts, clarifications and replies, approval, the ERP handoff and its retries, the catalog and activity views.
- Only the admin can manage users and the brand kit, pause or resume connections, and reset the demo data. The server refuses these for a clerk (403) and the page does not show the controls.
- Every event records the user name of whoever acted. Adding, resetting, deactivating and deleting users are events too.
- Demo mode works the same way, and "Reset demo data" keeps the users and the logouts already recorded, so a session ended before a reset stays ended.
- A database that demo mode seeded keeps its accounts only while it runs in demo mode. The first time it starts outside demo mode, every stored account is removed (one activity entry and a log line name them) and the demo marker is cleared. Accounts added after that are kept. Demo mode shows the `admin` / `admin` login on its page, so accounts made behind it are not trusted in a live installation. The sample requests stay in such a database; start a live installation on a new database.

### Network, data and branding

- `APP_BIND` sets where Compose publishes the app. The default, `127.0.0.1:8000`, is reachable from the same machine only. Put the app behind HTTPS before exposing it.
- The app container runs as an unprivileged user (uid 10001) and has a health check on `/healthz`. A `uploads` volume created by an earlier image that ran as root needs `docker compose run --rm --user root app chown -R 10001:10001 /data` once.
- Failed logins add a growing delay for each client address and user name: after 5 free failures the wait doubles from 2 seconds up to 30, and an address with 25 failures is locked for a minute (429). The counters are in memory and reset on restart. Changing `ADMIN_PASSWORD`, `ADMIN_USERNAME` or `SECRET_KEY` ends all sessions (a clerk's sessions end on a `SECRET_KEY` change; the others concern the admin), resetting a clerk's password or deactivating or deleting the account ends that clerk's sessions, and signing out ends the session on the server too. Sessions last 12 hours.
- Browser requests that change data must carry `X-Requested-With: order-desk` and come from the same origin; webhooks are exempt because they are signed. JSON bodies are limited to 64 KB, webhook bodies to 1 MB. Responses carry a Content-Security-Policy and other security headers. The interactive API docs (`/docs`, `/redoc`, `/openapi.json`) are switched off.
- Data persists in two Compose volumes: `pgdata` (Postgres) and `uploads` (mounted at `/data`, which holds uploaded brand files). Back both up yourself.
- Schema migrations (Alembic) are applied at startup.
- The Docker image installs the runtime dependencies pinned in `requirements.lock`.
- The look is white-label. In the Branding dialog (admin only) you can set the name, colours and a logo. Logos may be PNG, JPEG, WebP or SVG, up to 1 MB. SVG files are sanitised on upload. The default look can be replaced.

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

## Limits and security notes

See also [`SECURITY.md`](SECURITY.md).

- One admin account, set in the environment, and clerk accounts the admin adds in the app (Users dialog). There are two roles only. There is no self-registration, no email flow and no self-service password change: the admin resets a password. Events record the acting user name.
- A single app process is assumed: the draft queue and the login rate limiter are in memory.
- Several clerks can work at once. Changes to a request are applied one at a time, and a save made from an outdated view is refused with a message and the request is reloaded. The page does not show a colleague's changes until your next action or a reload (except while an AI draft is pending).
- No TLS termination in the stack. Run it behind an HTTPS reverse proxy.
- Customer message text, email subjects, the customer's name and catalog entries are sent to the configured model provider. Choose the provider and its data terms accordingly.
- The model only proposes lines and treats message text as data. It never sets prices, customers or stock. Whether a line is "certain" is the model's own judgement, which is why lines with any doubt need individual clerk review.
- An email's sender identity depends on the relay's DMARC result. The website form is typed by the visitor, so a matching customer is only suggested.
- Stock is the ERP's on-hand figure minus this desk's own recent orders. There is no reservation between approved-but-unsubmitted requests, and open orders made in other systems are not visible.
- WhatsApp free-form replies work only inside Meta's 24-hour customer service window; outside it a confirmation needs an approved template (`WHATSAPP_CONFIRMATION_TEMPLATE`).
- The mailbox connector takes a signed webhook and sends by SMTP. Gmail and Microsoft 365 need a relay that adapts their notifications to it.
- The website form has no thread; replies to website requests go by email only when the form gave an address.
- Priority is the only ERP connector. Behaviour that depends on the installation (unit conversion direction, which stock rows are sellable, discount handling) is listed in its README.
- An ERP can apply its own discounts or rounding. The Priority connector asks it not to; the comparison of totals is what catches it.
- Real webhooks need a public HTTPS address that you provide.
- Back up the Postgres and uploads volumes yourself.

## Licence

Free to download, run and modify for noncommercial use. Commercial use needs written permission: ask through [julianfeder.me](https://julianfeder.me). Modify it only in a fork, and credit Julian Feder with a link to this repository. The full terms are in [`LICENSE`](LICENSE). This is a source-available licence, not an open source one.
