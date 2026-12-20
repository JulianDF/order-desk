# Order desk JSON API

The front end's only reference. Everything the UI shows is computed by the server: issues, checks, prices, amounts, totals, badges and the actions currently allowed. The front end never evaluates a rule; it renders the response and calls the endpoints listed in `actions`.

## Conventions

- Base path `/api`. JSON in, JSON out. Every `/api` endpoint needs the login session cookie (`order_desk_session`, set by `POST /login`). Without it the answer is `401 {"detail": "Not authenticated"}`.
- Login and logout are outside `/api`: `POST /login` with `{"username": "...", "password": "..."}` (at most 200 and 1024 characters) answers `{"username": "admin", "role": "admin"}` (or `"role": "clerk"` for a clerk) or `401`; `POST /logout` answers `{"ok": true}`. `GET /login` is the login page; `GET /` is the app page and redirects to `/login` (303) when not logged in.
- After repeated failed logins from one address, `POST /login` answers `429 {"detail": "Too many failed logins. Try again later."}` with a `Retry-After` header (seconds) until the wait is over, whatever the password. The wait grows with each further failure, up to 30 seconds per user name; many failures from one address lock that address for a minute.
- Two roles: `admin` (the account from `ADMIN_USERNAME` and `ADMIN_PASSWORD`) and `clerk` (accounts the admin adds, see "Users"). Both can use every endpoint except those marked admin only: those answer `403 {"detail": "Only the admin can do this"}` to a clerk. The login form takes either account.
- Every `POST`, `PUT`, `PATCH` and `DELETE` outside `/webhooks/` (the API, `/login`, `/logout`) must carry the header `X-Requested-With: order-desk`. Without it the answer is `403 {"detail": "Missing X-Requested-With header"}`. A request a browser marks as cross-site (`Sec-Fetch-Site` other than `same-origin`) or whose `Origin` is not the app's own (`PUBLIC_ORIGIN` when set, otherwise the `Host` header) is also refused with `403`.
- Request bodies are limited: 64 KB for `/login`, `/logout` and the JSON API (`POST /api/brand` included), 1 MB for `/webhooks/...`. A larger body, declared or streamed, is refused with `413 {"detail": "Request body is too large"}`. `POST /api/brand/logo` has its own limit (below).
- Every clerk action is a `POST` and answers with the updated request detail (the same shape as `GET /api/requests/{id}`), so the front end can replace what it shows with the response.
- Money is a string with fixed decimals: amounts and totals have exactly 2 (`"881.00"`); unit prices per base unit have at least 3 (`"0.150"`), more only when the ERP gives more. A money field is `null` when there is no price (see "No price" below). Quantities are JSON numbers.
- Times are ISO 8601 with a UTC offset (`"2026-12-17T07:18:00+00:00"`). Show them in the browser's local time. Messages and events are already in time order (oldest first); the activity feed is newest first.
- Errors are always `{"detail": "<text>"}`, where the text is meant for the clerk as is (for blocked actions it is the rule's own reason):
  - `401` not logged in
  - `404` unknown request, line or connection
  - `409` the action is not allowed now (blocked by a rule or by the request's state), or the request changed after the caller loaded it (`expected_version`, see "Edit conflicts")
  - `403` missing `X-Requested-With` header or a cross-origin request (see above), or an admin-only endpoint called by a clerk
  - `413` request body too large
  - `415` wrong content type (brand endpoints, below)
  - `422` malformed input (wrong type, missing field, unknown customer or product)
  - `429` too many failed logins (`POST /login` only, with `Retry-After`)
  - `502` the ERP or a channel failed or refused; whatever was recorded (status `error`, an event, a failed message) is already saved, so fetch the request again
- Edit conflicts: every request has a `version` number, which rises by one with every change to it (see "Edit conflicts" under "Request actions"). Callers that track it can send `expected_version` with an action.
- In demo mode the `/api/demo/...` endpoints exist as well. Outside demo mode they answer `404`.

## Values

### Request `status`

| Value | Meaning |
| --- | --- |
| `open` | Being worked on |
| `waiting` | A message was sent to the customer and a reply is awaited |
| `held` | Put on hold by the clerk |
| `error` | The last ERP handoff was interrupted; a retry is safe |
| `reconcile` | The ERP may hold an order that is not exactly the one approved, or several orders with this request's reference. `reconcile` gives the reason; nothing moves on until the clerk resolves it (`resolve_reconciliation`) |
| `submitted` | The ERP order exists. Read-only |
| `linked` | Linked to another request as a duplicate. Read-only |

"Open requests" means every status except `submitted` and `linked`.

### `badge`

`{"text": ..., "tone": ...}`, evaluated in this order:

| Condition | `text` | `tone` |
| --- | --- | --- |
| `reconcile` is set (any status) | `Check ERP order` | `red` |
| status `submitted` | the ERP order number, for example `SO-2084` | `green` |
| status `linked` | `Linked duplicate` | `neutral` |
| status `waiting` | `Awaiting reply` | `amber` |
| status `held` | `On hold` | `neutral` |
| status `error` | `Handoff interrupted` | `red` |
| AI draft not done yet and no lines | `AI draft pending` | `neutral` |
| checks exist and an unresolved duplicate | `Possible duplicate` | `amber` |
| checks exist | `1 check` or `N checks` | `amber` |
| otherwise | `Ready to review` | `green` |

### `drafting`

`pending` (the AI draft has not run yet), `drafted`, `failed` (the model call failed; see the request's events), `unavailable` (no model is configured; the clerk adds lines by hand), `rate_limited` (the sender wrote more messages within the hour than `INBOUND_RATE_PER_SENDER` allows, so the message was stored but no draft was run; `redraft` runs it), `skipped` (the request was handed off or linked before its draft ran; nothing is left to draft). Only `pending` means a draft is still coming.

### `confirmation`

`""` (not sent yet, or no ERP order yet), `sent`, `failed` (the ERP order exists; sending its number to the customer failed and can be retried with `retry_confirmation`). `retry_confirmation` is offered whenever an ERP order exists and the confirmation is not `sent`.

`confirmation_uncertain` is `true` when an earlier attempt to send the confirmation got no clear answer from the channel (the message may have been delivered). Label the retry so the clerk knows a second copy may arrive, for example "Send again (may already have been delivered)".

### `erp_total` and `erp_total_differs`

`erp_total` is the order total before tax as the ERP reported it after the order was created or adopted (`null` when the ERP reports none, or before handoff). `erp_total_differs` is `true` when it is not equal, to the cent, to `submitted_total`, the total the clerk approved. A differing total does not undo the handoff: the request is `submitted`, an event states both figures, and the confirmation to the customer is not sent automatically (`confirmation` stays `""` and `retry_confirmation` is offered, so the clerk sends it after checking the order in the ERP). The export carries both fields too.

### Message `kind`, `direction` and `status`

`direction` is `in` (from the customer) or `out` (from the order desk). `kind` is `customer`, `clarification`, `reply` or `confirmation`. `status` is `received` (inbound), `sent` or `failed` (outbound; `error` then holds the reason). `source_request_id` is the request the message first arrived on; it differs from the request shown when a duplicate was linked into it.

### `issues` and `checks`

`issues` is everything that blocks approval, in order. `checks` is `issues` without the `Review line N` prompts: what the clerk still has to resolve. Approval is possible only when `issues` is empty. Strings:

| String | Meaning |
| --- | --- |
| `Identify the customer` | The sender is not linked to a customer account |
| `Resolve the possible duplicate` | The duplicate rule flagged this request |
| `Refresh the stock snapshot` | Stock and prices were never read or are older than `stock_max_age_minutes` |
| `Add an order line` | No lines |
| `Line N: No supported catalog match` | No catalog product |
| `Line N: Confirm product` | Product not confirmed |
| `Line N: Enter a whole quantity from 1 to 1,000` | Missing, fractional or out of range quantity (the upper limit is `max_line_qty`) |
| `Line N: Confirm selling unit` | Unit unconfirmed, or not one of the product's units |
| `Line N: Confirm requested quantity` | Quantity not confirmed |
| `Line N: Does not fit the selected product` | An accessory line that is not approved for the line it belongs to |
| `Line N: Short by X pieces` | Demand for that SKU across the order is above stock |
| `Line N: No price for this customer` | The ERP has no price for this customer and product. The line is never priced at zero. Listed after that line's other issues |
| `Review line N` | The line is not reviewed yet |
| `Waiting for customer clarification` | A reply is awaited |

Per-line `issues` in a line object use the same strings without the `Line N: ` prefix.

### Request `actions`

The actions allowed right now. Show a control only when its name is listed.

| Name | Endpoint |
| --- | --- |
| `pick_customer` | `POST /requests/{id}/customer` |
| `add_line` | `POST /requests/{id}/lines` |
| `redraft` | `POST /requests/{id}/redraft` |
| `assign_owner` | `POST /requests/{id}/owner` |
| `edit_notes` | `POST /requests/{id}/notes` |
| `refresh_stock` | `POST /requests/{id}/refresh-stock` |
| `hold` / `reopen` | `POST /requests/{id}/hold`, `POST /requests/{id}/reopen` (one of the two is listed) |
| `send_reply` | `POST /requests/{id}/reply` |
| `send_clarification` | `POST /requests/{id}/clarification` (listed when there is a suggested question and no reply is awaited) |
| `link_duplicate`, `keep_separate` | `POST /requests/{id}/link-duplicate`, `POST /requests/{id}/keep-separate` |
| `review_all` | `POST /requests/{id}/review-all` (listed when there are no checks and a line is unreviewed) |
| `approve` / `unapprove` | `POST /requests/{id}/approve`, `POST /requests/{id}/unapprove` |
| `handoff` | `POST /requests/{id}/handoff` (label it with `handoff_label`) |
| `export` | `GET /requests/{id}/export` (submitted only) |
| `retry_confirmation` | `POST /requests/{id}/confirmation/retry` |
| `mark_answered` | `POST /requests/{id}/answered` (listed while a reply is awaited: status `waiting` or `awaiting_reply`) |
| `resolve_reconciliation` | `POST /requests/{id}/resolve-reconciliation` (listed only while `reconcile` is set, and then alone) |
| `check_for_reply` | demo mode only: `POST /demo/requests/{id}/check-reply` |

A request with `reconcile` set lists only `resolve_reconciliation`. A request whose last create call went unanswered (`create_unresolved`) lists only `handoff`: it is read-only until a retry finds the order or confirms there is none, and the retry is offered even if the approval was withdrawn since (a customer message withdraws it). A `submitted` request lists only `export` (and `retry_confirmation` when `confirmation` is not `sent`); a `linked` request lists nothing. `review_all` skips lines with `individual_review`. `send_reply` and `send_clarification` are left out when the request's channel cannot send (not configured or paused).

### Line `actions`

| Name | Endpoint |
| --- | --- |
| `pick_product` | `POST /requests/{id}/lines/{line}/product` |
| `set_quantity` | `POST /requests/{id}/lines/{line}/quantity` |
| `set_unit` | `POST /requests/{id}/lines/{line}/unit` |
| `remove` | `POST /requests/{id}/lines/{line}/remove` |
| `confirm_unit` | `POST /requests/{id}/lines/{line}/confirm-unit` |
| `confirm_quantity` | `POST /requests/{id}/lines/{line}/confirm-quantity` |
| `review` | `POST /requests/{id}/lines/{line}/review` |
| `substitute` | `POST /requests/{id}/lines/{line}/substitute` (listed when the line is short and `substitutes` is not empty) |
| `unlink` | `POST /requests/{id}/lines/{line}/unlink` (listed when `for_line` is set) |

## Endpoints

### `GET /api/app`

```json
{
  "demo_mode": true,
  "user": {"username": "admin", "role": "admin"},
  "erp_provider": "simulated",
  "model_configured": true,
  "channels": ["email", "web", "whatsapp"],
  "max_line_qty": 1000,
  "currency": "ILS",
  "stock_max_age_minutes": 60
}
```

`channels` lists the configured channels. `currency` is the `CURRENCY` setting (empty string when none; `ILS` in demo mode when unset). It is for display only: amounts come from the ERP in its own currency. `GET /api/me` answers `{"username": "admin", "role": "admin"}`. `role` is `admin` or `clerk`; the page uses it only to hide controls, the server enforces it.

### `GET /api/requests`

Query: `channel` = `all` (default), `whatsapp`, `email`, `web`; `status` = `open` (default), `checks` (open with checks), `waiting`, `held`, `submitted`, `linked`, `all`; `q` = text searched (case-insensitive) in the id, subject, preview, first customer message and customer name. Items are newest first. `counts` ignore the filters: `open` (open requests), `clear_for_review` (open requests without checks), `awaiting_reply` (status `waiting`), `submitted`, and `connections_ok` (false when any connection is paused or reported a problem).

```json
{
  "items": [
    {
      "id": "K-1042",
      "version": 7,
      "channel": "whatsapp",
      "channel_label": "WhatsApp",
      "customer": {"id": "acct-1", "name": "Account name"},
      "sender": "+972555010001",
      "sender_name": "",
      "subject": "Order for tomorrow",
      "preview": "The customer's first message",
      "received_at": "2026-12-17T07:18:00+00:00",
      "status": "open",
      "badge": {"text": "4 checks", "tone": "amber"},
      "checks_count": 4,
      "erp_order_number": null,
      "submitted_total": null,
      "owner": "",
      "drafting": "drafted"
    }
  ],
  "counts": {"open": 15, "clear_for_review": 9, "awaiting_reply": 0, "submitted": 0, "connections_ok": true}
}
```

`customer` is `null` when the sender is not recognised. `preview` is the first customer message.

### `GET /api/requests/{id}`

The request detail. Example (a demo request, names replaced by placeholders, `lines` shortened to its second line):

```json
{
  "id": "K-1042",
  "version": 7,
  "channel": "whatsapp",
  "channel_label": "WhatsApp",
  "sender": "+972555010001",
  "sender_name": "",
  "subject": "Order for tomorrow",
  "preview": "The customer's first message",
  "received_at": "2026-12-17T07:18:00+00:00",
  "status": "open",
  "badge": {"text": "4 checks", "tone": "amber"},
  "customer": {"id": "acct-1", "name": "Account name", "contact": "Contact Person", "initials": "CP", "delivery": "Tomorrow 08:00 to 11:00"},
  "suggested_customer": null,
  "owner": "",
  "notes": "",
  "drafting": "drafted",
  "suggested_clarification": "Hello. How many cartons of \"matching lids\" would you like?",
  "clarification_is_ai": true,
  "awaiting_reply": false,
  "approved": false,
  "duplicate": null,
  "stock_checked_at": "2026-12-17T16:57:03.308937+00:00",
  "stock_stale": false,
  "prices_basis": "customer",
  "reference": null,
  "erp_order_number": null,
  "submitted_at": null,
  "submitted_total": null,
  "erp_total": null,
  "erp_total_differs": false,
  "confirmation": "",
  "confirmation_uncertain": false,
  "reconcile": null,
  "create_unresolved": false,
  "messages": [
    {
      "id": 1,
      "channel": "whatsapp",
      "channel_label": "WhatsApp",
      "direction": "in",
      "kind": "customer",
      "status": "received",
      "error": "",
      "address": "+972555010001",
      "subject": "",
      "text": "The customer's first message",
      "at": "2026-12-17T07:18:00+00:00",
      "source_request_id": "K-1042"
    }
  ],
  "lines": [
    {
      "id": "b",
      "position": 2,
      "sku": "LID-95",
      "product": {"sku": "LID-95", "name": "Product name", "category": "Category B"},
      "qty": 2,
      "unit": "carton",
      "units": [{"name": "carton", "base_units": 1000}, {"name": "sleeve", "base_units": 50}, {"name": "piece", "base_units": 1}],
      "sku_confirmed": true,
      "unit_confirmed": true,
      "qty_confirmed": false,
      "reviewed": false,
      "source": "the customer's own words",
      "reason": "The model's explanation for the clerk.",
      "reason_is_ai": true,
      "individual_review": false,
      "candidates": [],
      "for_line": "a",
      "substituted_from": null,
      "base_qty": 2000,
      "unit_price": "0.085",
      "amount": "170.00",
      "stock": 1000,
      "short": true,
      "issues": ["Confirm requested quantity", "Short by 1,000 pieces"],
      "substitutes": [
        {"sku": "LID-95R", "name": "Product name", "stock": 12000, "units": {"carton": 1000, "sleeve": 50, "piece": 1}, "unit_price": "0.103", "amount": "206.00"}
      ],
      "actions": ["pick_product", "set_quantity", "set_unit", "remove", "confirm_quantity", "substitute"]
    }
  ],
  "total": "845.00",
  "issues": ["Line 1: Confirm product", "Review line 1", "Line 2: Confirm requested quantity", "Line 2: Short by 1,000 pieces", "Review line 2", "Line 3: Confirm selling unit", "Review line 3"],
  "checks": ["Line 1: Confirm product", "Line 2: Confirm requested quantity", "Line 2: Short by 1,000 pieces", "Line 3: Confirm selling unit"],
  "events": [
    {"at": "2026-12-17T16:57:03.296932+00:00", "label": "WhatsApp request received", "actor": "system"},
    {"at": "2026-12-17T16:57:03.306632+00:00", "label": "AI draft created · 3 lines", "actor": "system"},
    {"at": "2026-12-17T16:57:03.306632+00:00", "label": "Stock and customer prices read from the ERP", "actor": "system"}
  ],
  "actions": ["pick_customer", "add_line", "redraft", "assign_owner", "edit_notes", "refresh_stock", "hold", "send_reply", "send_clarification"],
  "handoff_label": "Create ERP order"
}
```

Fields:

- `customer`: `null` until the sender is recognised or the clerk picks an account. `initials` are for the avatar.
- `suggested_customer`: same shape as `customer`, or `null`. Set while `customer` is `null` for a website request whose form details match an account, and for an email whose From address matches an account but which the relay did not report as authenticated (DMARC): anyone can type form details or forge a From address, so `Identify the customer` stays in `checks` until the clerk confirms it. Offer a one-click confirm that calls `POST /requests/{id}/customer` with its `id`, worded for the channel.
- `prices_basis`: `customer` (the customer's ERP prices) or `list` (list prices, shown while the customer is unknown; such a request cannot be approved).
- `stock_checked_at`, `stock_stale`: when stock and prices were last read for this request, and whether that is too old (`Refresh the stock snapshot` is then in `checks`).
- `duplicate`: `null`, or an object for the compare dialog:
  `{"of": "K-1042", "resolved": false, "this": {...}, "original": {...} or null, "same_sender": bool, "same_customer": bool, "can_link": bool, "link_blocked": "reason" or null}`. Each side is `{"id", "channel", "text", "sender", "sender_name", "customer": {"id", "name"} or null}`, where `text` is that request's first customer message. `link_blocked` says why the two may not be linked (for example, they belong to different or unconfirmed accounts); show it instead of the link control. `link_duplicate` is in `actions` only when linking is allowed.
- `reference`: the order desk reference sent to the ERP, fixed at the first handoff attempt (at most 25 characters).
- `submitted_at`, `submitted_total`, `erp_order_number`: set once the ERP order exists. For a submitted request `total` equals `submitted_total`, and each line's `unit_price` and `amount` come from the order as sent.
- `suggested_clarification`: the AI's suggested question, empty when nothing is unclear. Show it in the "Ask for clarification" dialog; the clerk may edit it before sending. `clarification_is_ai` is `true` when it is set: label it as written by the model.
- `awaiting_reply`: the customer's next message on the thread continues this request. With status `waiting` the request also waits for that reply (`Waiting for customer clarification` is in `checks`).
- `reconcile`: `null`, or why the request waits for the clerk to check the ERP (an order found by reference that is not what was sent, several orders with one reference, or a second order created by a handoff that outlived its claim). Show it prominently with the two choices of `resolve_reconciliation`.
- `create_unresolved`: `true` while the last create call went unanswered and the ERP may hold the order. The request is read-only and only `handoff` is offered.
- `handoff_label`: `Retry handoff` when status is `error` or `create_unresolved` is `true`, otherwise `Create ERP order`.

Line fields:

- `product`: `null` when there is no catalog match. `units`: the product's selling units, for the unit picker (empty without a product).
- `candidates`: products to choose from when the AI was unsure (`[{"sku", "name", "units"}]`).
- `for_line`: id of the line this one is an accessory of (it must fit that line's product).
- `base_qty`: quantity in base units (pieces). `unit_price`: per base unit. `amount`: `base_qty` times `unit_price`, rounded half-up to 2 decimals. Both `null` when there is no price.
- `stock`: available base units as last read from the ERP. `short`: demand for this SKU across the order is above stock.
- `substitutes`: approved substitutes with enough stock, offered only when the line is short; `amount` is what the line would cost with that product.
- `substituted_from`: the original SKU after a substitute was accepted.
- `reason`, `reason_is_ai`: the explanation shown with an unsure or unmatched line. It is written by the model (with the order desk's own checks added), so `reason_is_ai` is `true` whenever `reason` is set: show it as the model's note, never as an instruction.
- `individual_review`: `review_all` leaves this line for the clerk to review on its own (for example a line whose product, unit or quantity the model was not sure of).

### `GET /api/requests/{id}/export`

Submitted requests only (`409` otherwise). Offer it as a file download (for example `<erp_order_number>.json`).

```json
{
  "source": "K-1041",
  "reference": "K-1041-647c34",
  "erp_order_number": "SO-2084",
  "customer": {"id": "acct-2", "name": "Account name", "contact": "Contact Person", "initials": "CP", "delivery": "Tomorrow 09:00 to 12:00"},
  "submitted_at": "2026-12-17T16:57:03.529670+00:00",
  "currency": "ILS",
  "total_before_tax": "920.00",
  "erp_total": "920.00",
  "erp_total_differs": false,
  "lines": [
    {"line_id": "a", "sku": "BOX-750", "name": "Product name", "qty": 4, "unit": "carton", "base_qty": 2000, "unit_price": "0.390", "amount": "780.00", "substituted_from": null}
  ],
  "history": [{"at": "2026-12-17T16:57:03.530182+00:00", "label": "SO-2084 created in the ERP"}]
}
```

### Request actions

All answer with the request detail. Bodies are JSON objects; unknown fields are refused with `422`. Unless noted, an action on a `submitted` or `linked` request answers `409 {"detail": "This request is read-only after handoff or linking."}`, and while an ERP handoff of the request is running, `409 {"detail": "The ERP handoff of this request is running. Try again in a moment."}`. Every action writes an event to the request's history.

| Endpoint | Body | Effect and refusals |
| --- | --- | --- |
| `POST /api/requests/{id}/customer` | `{"customer_id": "carmel"}` | Links the account (and clears `suggested_customer`), clears all line reviews and the approval, reads that customer's prices and stock. `422` for an unknown customer |
| `POST /api/requests/{id}/lines` | `{"sku": "CUP-350", "qty": 2, "unit": "carton"}` | Adds a line the clerk decided: product, unit and quantity confirmed, not reviewed. `qty` may be `null`. `422` for an unknown product |
| `POST /api/requests/{id}/review-all` | none | Reviews every line that has no line issue; others are left as they are |
| `POST /api/requests/{id}/approve` | none | `409` with the first issue while `issues` is not empty (for example `Review line 1` or `Line 2: No price for this customer`). Records what was approved; handoff sends exactly that |
| `POST /api/requests/{id}/unapprove` | none | Withdraws approval |
| `POST /api/requests/{id}/hold` | none | Status `held`, approval withdrawn. `409` if already held |
| `POST /api/requests/{id}/reopen` | none | From `held` back to `waiting` when a reply is still awaited, otherwise `open`. `409` if not held |
| `POST /api/requests/{id}/clarification` | none, or `{"text": "edited question"}` | Sends the suggested question (or the given text) on the request's channel. Status `waiting`, approval withdrawn. `409` when the channel cannot send (for example `WhatsApp is paused. Reconnect it before sending a reply.`), `422 Write a message first.` when there is no text, `502` when the send failed (recorded as a failed message) |
| `POST /api/requests/{id}/reply` | `{"text": "..."}` | Sends a free reply; same effect and refusals as the clarification |
| `POST /api/requests/{id}/refresh-stock` | none | Reads stock and the customer's prices, clears all line reviews and the approval. `409 ERP is paused. Reconnect it in Connections.`; `502` when the ERP could not be reached |
| `POST /api/requests/{id}/link-duplicate` | none | Status `linked`; this request's messages are copied to the original request; no second order. `409` if not flagged as a duplicate, or when the two requests belong to different customer accounts |
| `POST /api/requests/{id}/keep-separate` | none | Clears the duplicate flag, clears all line reviews and the approval. `409` if not flagged |
| `POST /api/requests/{id}/owner` | `{"owner": "name"}` | Free text, at most 100 characters; empty clears it |
| `POST /api/requests/{id}/notes` | `{"notes": "..."}` | Internal note, at most 4000 characters |
| `POST /api/requests/{id}/redraft` | none | Runs the AI draft again from the whole thread and waits for it. Unchanged lines keep their review; changed lines lose it. The clerk's picked products, accepted substitutes, added lines and unlinked accessories are kept (only a new quantity or unit for the same words is taken over) |
| `POST /api/requests/{id}/handoff` | none | Creates the ERP order once, then sends its number to the customer. See below |
| `POST /api/requests/{id}/confirmation/retry` | none | Sends the order number when the confirmation is not `sent`. Allowed on submitted requests. `409` when there is no ERP order or it was already sent |
| `POST /api/requests/{id}/answered` | `{"note": "Called: three cartons"}` (1 to 300 characters) | The customer answered outside the thread (by phone, in person). Ends the wait: `awaiting_reply` is cleared, status `waiting` becomes `open`, the approval is withdrawn, and the note is recorded in the history. `409` when no reply is awaited |
| `POST /api/requests/{id}/resolve-reconciliation` | `{"erp_order_number": "SO-2084"}` or `{"erp_order_number": null}` | Only while `reconcile` is set (`409` otherwise). With a number (1 to 64 characters): the clerk checked the ERP and that order is this request's order, as it was sent; status `submitted`, and the confirmation waits for the clerk (`retry_confirmation`). With `null`: no valid ERP order exists for the request (any were cancelled there); status `open` under a new reference, approval and reviews cleared. `null` is refused with `409` when an ERP order number is already recorded. The key is required; an empty string is `422` |

### Edit conflicts

`version` is an integer, 1 for a new request. It rises by one in the same database transaction as every change a clerk could be looking at: a clerk's edit, a customer assignment, an approval or its withdrawal, a handoff step, a new message on the thread, a sent reply and the result of background drafting. Reading never changes it.

Every `POST` action under `/api/requests/{id}` (the request actions, the line actions and the handoff) accepts an optional `expected_version` in its JSON body, next to the fields listed above. For an action that otherwise takes no body, send `{"expected_version": 7}`. It must be an integer of 1 or more (`422` otherwise).

- Present and equal to the current version: the action goes ahead and its answer carries the new `version`.
- Present and different: nothing is changed and the answer is `409 {"detail": "This request was changed by <user name> a moment ago. It has been reloaded; check it and try again."}`. When the last change was automatic (a new message or a finished draft) the text says `was updated automatically` instead of naming a user. The text says "reloaded" because the bundled page then fetches the request again; another client should do the same, and send the new `version` with its next action.
- Left out: the action is not checked and works as before, so existing callers keep working. A caller that leaves it out can overwrite a colleague's change, and an edit made that way withdraws a colleague's approval as it always did.

The bundled page always sends the version it last loaded. Actions that change a request in several steps (setting a customer, then reading stock and prices) check the version once, at the start.

### Line actions

`{line}` is the line's `id` (`a`, `b`, ...). An unknown line is `404`.

| Endpoint | Body | Effect and refusals |
| --- | --- | --- |
| `POST .../lines/{line}/product` | `{"sku": "CUP-350"}` | Sets and confirms the product (from `candidates` or the catalog). Clears this line's review, the approval, and the review of accessory lines pointing at it. `422` for an unknown product |
| `POST .../lines/{line}/quantity` | `{"qty": 3}` or `{"qty": null}` | Sets and confirms the quantity. The rules still check it is a whole number in range. Clears the line's review and the approval |
| `POST .../lines/{line}/unit` | `{"unit": "sleeve"}` | Sets and confirms the unit; the rules check it is one of the product's units |
| `POST .../lines/{line}/confirm-unit` | none | Confirms the current unit |
| `POST .../lines/{line}/confirm-quantity` | none | Confirms the current quantity |
| `POST .../lines/{line}/review` | none | `409 Line N: <first line issue>` while the line has an issue |
| `POST .../lines/{line}/remove` | none | Removes the line; clears all reviews and the approval |
| `POST .../lines/{line}/unlink` | none | Takes an accessory line off the line it was drafted for (`for_line` becomes `null`), so it no longer has to fit that product. Clears the line's review and the approval. `409 This line is not an accessory of another line.` |
| `POST .../lines/{line}/substitute` | `{"sku": "LID-95R", "customer_agreed": true}` | Replaces the product with an offered substitute and records that the customer agreed. `422` when `customer_agreed` is not `true`; `409 This is not an approved substitute with enough stock for this line.` |

### Handoff

`POST /api/requests/{id}/handoff`:

- A request that already has an ERP order number answers its detail and does nothing else, even while the ERP is paused.
- `409` with the rule's reason when blocked: `Reopen this request before submitting.` (held or linked), the first issue, `Approve the completed order first.`, `ERP is paused. Reconnect it in Connections, then retry.`, or `A handoff of this request is already running.`
- Stock and the customer's prices are read again right before the order is created. If a line is now short or has no price, the answer is `409` with that issue (for example `Line N: Short by X pieces`), approval and line reviews are cleared, and nothing is created. If a price or a unit size changed since approval, the answer is `409` naming the line and the change, ending `Review the order and approve it again.`, with the same effect. What is sent is exactly what was approved.
- After a create call the ERP did not answer, the request is read-only (`create_unresolved`) and a retry within `HANDOFF_RETRY_WAIT_SECONDS` (default 120; no wait in demo mode) only looks the order up. If the ERP does not have it yet, the answer is `409` saying when it can be created again; the status stays `error`.
- An order found by reference is adopted only if it matches what was sent. Otherwise, or when several ERP orders carry the reference, the answer is `409` starting `This request waits for reconciliation with the ERP:`, the status becomes `reconcile`, and nothing is recorded or sent to the customer until the clerk calls `resolve-reconciliation`.
- `502 ERP connection interrupted. Retry the handoff: it checks the ERP for this order before creating one.` The request is now in status `error`; the "Retry handoff" button calls the same endpoint.
- `502 The ERP rejected the order: <the ERP's message>`. Nothing was created; the status is unchanged.
- On success the status is `submitted`, `erp_order_number`, `submitted_total` and `submitted_at` are set, and the confirmation is sent (`confirmation` becomes `sent` or `failed`; a failed confirmation does not affect the order).

### `GET /api/catalog`

Query: `q` (searched in SKU and name), `category` (exact), `limit` (1 to 1000, default 200). `total` counts all matches; `products` holds at most `limit`. `list_price` is per base unit.

```json
{
  "categories": ["Category A", "Category B"],
  "total": 1,
  "read_at": "2026-12-17T16:57:03.287947+00:00",
  "products": [
    {"sku": "CUP-350", "name": "Product name", "category": "Category A", "units": {"carton": 1000, "sleeve": 50, "piece": 1}, "stock": 34000, "list_price": "0.160", "fits": ["LID-95", "LID-95R"], "substitutes": [], "stock_read_at": "2026-12-17T16:57:03.338405+00:00"}
  ]
}
```

### `POST /api/catalog/sync`

Reads the catalog and customers from the ERP again and answers like `GET /api/catalog` with no filters. `409` when the ERP is paused, `502` when it could not be reached.

### `GET /api/customers`

```json
[{"id": "acct-3", "name": "Account name", "contact": "Contact Person", "initials": "CP", "delivery": "Tomorrow 07:00 to 10:00"}]
```

Sorted by name. Use it for the "Choose an account" picker.

### `GET /api/connections`, `POST /api/connections/{name}/pause`, `POST /api/connections/{name}/resume`

Pause and resume are admin only.

`name` is `whatsapp`, `email`, `web` or `erp`. Pause and resume answer the full list. A paused ERP is not called at all (handoff, stock refresh and sync are refused). A paused channel sends nothing; incoming webhooks are still accepted and queued. Pausing a channel that is not configured is `409`.

```json
[
  {"name": "whatsapp", "label": "WhatsApp", "kind": "channel", "provider": "simulated", "configured": true, "paused": false, "problem": "", "problem_at": null, "available": true}
]
```

`problem` is the last error seen talking to that system (empty when the last call worked; currently filled for the ERP). `available` is `configured` and not `paused`.

### `GET /api/activity`

Newest first; `limit` 1 to 1000, default 200. Request events carry the request id, and their label is prefixed with it.

`actor` says who caused an event, here and in a request's `events`: the username of the logged-in user for anything done through this API (including what follows from it, such as the ERP order and the confirmation after an approval and handoff), `"system"` for automatic work (messages received by webhook, AI drafts, the catalog read at startup), and `null` for events recorded before the field existed.

```json
[
  {"at": "2026-12-17T16:57:03.436186+00:00", "request_id": null, "label": "Order desk ready.", "actor": "system"},
  {"at": "2026-12-17T16:57:03.432240+00:00", "request_id": "K-1028", "label": "K-1028 · Approved for ERP handoff", "actor": "admin"}
]
```

### Users (admin only)

Accounts the admin adds. The admin from the environment is not listed and cannot be changed here. Every endpoint below answers `401` when not logged in and `403` to a clerk. A user's `role` is always `clerk`. Responses never contain the password or its hash.

| Endpoint | Body | Answer |
| --- | --- | --- |
| `GET /api/users` | none | list of users, sorted by name |
| `POST /api/users` | `{"username": "...", "password": "..."}` | `201` and the new user |
| `POST /api/users/{id}/password` | `{"password": "..."}` | the user; ends that user's sessions |
| `POST /api/users/{id}/active` | `{"active": true}` or `false` | the user; a change ends that user's sessions, and a deactivated user cannot log in |
| `DELETE /api/users/{id}` | none | `{"ok": true}`; ends that user's sessions |

```json
{"id": 2, "username": "dana", "role": "clerk", "active": true, "created_at": "2026-12-20T08:00:00+00:00", "updated_at": "2026-12-20T08:00:00+00:00"}
```

- `username`: 3 to 64 characters, letters, digits, dot, dash, underscore or `@`, starting with a letter or digit. Unique ignoring case (`409` when taken). `409` also when it equals the admin's user name or the name `system` (ignoring case), which the activity feed uses for automatic events. `422` when it does not fit the rule. The case the admin typed is kept for display; login ignores case.
- `password`: 12 to 256 characters, not only spaces (`422` otherwise).
- `404` for an unknown id.
- Each change is recorded as an event in the activity feed under the admin's name: `User created: <name>`, `Password reset: <name>`, `User deactivated: <name>`, `User reactivated: <name>`, `User deleted: <name>`. Passwords are never in an event.

### Brand kit

Served by the brand module, described in its own code: `GET /brand.json`, `GET /brand.css`, `GET /brand/logo` (no login), `POST /api/brand`, `POST /api/brand/logo`, `DELETE /api/brand` (admin only; the three that change the brand answer `401` when not logged in and `403` to a clerk).

- `POST /api/brand` takes `Content-Type: application/json`; any other type answers `415`. Its body falls under the 64 KB API limit (`413`).
- `POST /api/brand/logo` takes a `multipart/form-data` upload with one `file` field. A file over 1 MB answers `413`; a file that is not PNG, JPEG, WebP or SVG answers `415`; an image that cannot be read answers `422`.

## Demo mode only

These exist only when `GET /api/app` says `demo_mode: true`. `POST /api/demo/reset` is admin only and keeps the users and the record of sessions ended by logout; sessions still valid stay valid, so the admin who resets is not logged out.

| Endpoint | Effect |
| --- | --- |
| `POST /api/demo/requests/{id}/check-reply` | Delivers the sample customer reply to this request through the normal intake, then re-drafts. Offered as the `check_for_reply` action after a clarification was sent on a sample request that has a reply. `409` when there is none. Answers the request detail |
| `POST /api/demo/arrival` | A new sample customer message arrives under a new request id (`K-1043`, `K-1044`, ...). Answers the new request's detail; select it in the queue |
| `POST /api/demo/reset` | Restores the sample requests, stock and connections. Answers like `GET /api/requests` with default filters. Confirm with the clerk first. Answers `409` on a database that demo mode did not create |
