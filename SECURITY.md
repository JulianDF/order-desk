# Security

## Supported version

Only the current `main` branch is supported.

## Reporting a vulnerability

Please report vulnerabilities privately, through GitHub's private vulnerability reporting on this repository (Security tab, "Report a vulnerability"). Do not open a public issue for a security problem.

## Security review

On 2026-12-18 the repository's author ran an internal adversarial review: six AI reviewer agents worked in parallel, each attacking a different area of the code, and the findings were then fixed. It was not an external audit or a penetration test. The table lists the controls that came out of it and the tests that exercise them; the tests show what is checked, not that nothing else is wrong.

| Threat | Control | Tests |
| --- | --- | --- |
| Prompt injection in customer messages | The prompt tells the model that message text is data. The model's output is validated against the catalog (an unknown SKU or unit is dropped and flagged), the model has no field for prices, customers or stock, and a clerk approves every order. Messages from other senders in a thread are marked as context only. | [`test_limits_and_errors.py`](tests/extraction/test_limits_and_errors.py), [`test_drafting_model_output.py`](tests/service/test_drafting_model_output.py) |
| Forged or replayed webhooks | HMAC-SHA256 over the raw body, compared in constant time. The website form and mailbox hooks also sign a timestamp and reject requests more than a few minutes old. The WhatsApp hook uses Meta's body-only signature, so it has no timestamp check. | [`test_channels.py`](tests/connectors/channels/test_channels.py), [`test_channel_hardening.py`](tests/connectors/channels/test_channel_hardening.py) |
| Duplicate ERP orders on retry or concurrent approval | The handoff is claimed with a compare-and-set that writes a claim token and a lease. Only one caller reaches the ERP, a late handoff cannot overwrite the one that took over, and a retry first looks for the order it may already have created. An unclear outcome goes to a reconcile state instead of a second create. | [`test_concurrency.py`](tests/service/test_concurrency.py), [`test_handoff_safety.py`](tests/service/test_handoff_safety.py), [`test_handoff_rules.py`](tests/service/test_handoff_rules.py) |
| Spoofed sender recognised as a customer | An email sender is linked to a customer only when the relay reports a DMARC pass; otherwise the match is only a suggestion. Phone numbers are matched exactly after normalising, and a number shared by two customers matches neither. Messages per sender are rate limited. | [`test_intake_hardening.py`](tests/service/test_intake_hardening.py), [`test_customer_contacts.py`](tests/service/test_customer_contacts.py), [`test_channel_hardening.py`](tests/connectors/channels/test_channel_hardening.py) |
| Price, unit or stock tampering from the browser or the model | API bodies carry only SKU, quantity, unit or customer id, and unknown fields are refused. Prices and stock come from the ERP. Approval is refused while checks fail, any edit withdraws it, and the handoff re-reads stock and prices and sends only what was approved. | [`test_handoff_safety.py`](tests/service/test_handoff_safety.py), [`test_handoff_rules.py`](tests/service/test_handoff_rules.py), [`test_erp_total.py`](tests/service/test_erp_total.py) |
| Login brute force and session handling | The admin (from the environment) and clerks (added by the admin, scrypt-hashed passwords) log in through one form. Every outcome that reaches the password check, including an unknown user name, costs one scrypt run. A bounded limiter adds a growing delay and is consulted first: a client that must wait is answered 429 without any hashing, whatever the user name, and a correct password is refused too until the wait is over. Signed cookie sessions carry the user and role, expire after 12 hours and are revoked on logout (also across restarts and across a demo data reset, which keeps the logout records). A clerk's session also ends when the admin resets that password, deactivates or deletes the account; the admin's ends when the admin password, user name or the secret changes. Admin-only endpoints (users, branding, pausing connections, demo reset) answer 403 to a clerk. The user name `system`, which marks automatic events in the activity feed, cannot be used for an account. Accounts made in demo mode, behind the published demo login, are removed the first time the same database starts outside demo mode. State-changing requests need the `X-Requested-With` header and a same-origin source. | [`test_auth.py`](tests/test_auth.py), [`test_accounts.py`](tests/test_accounts.py), [`test_http_security.py`](tests/test_http_security.py) |
| Two clerks changing the same request | Changes to a request are applied one at a time under a row lock, and each request has a version number that rises with every change, including a new message on the thread and the result of background drafting. An action that carries the version it was made from is refused with 409, and changes nothing, when the request has changed since. So a clerk cannot overwrite a colleague's edit or customer choice unawares, approve a draft a colleague changed after it was loaded, or withdraw a colleague's approval by editing from an old view. The page sends the version with every action and reloads the request after a refusal. Callers that leave the version out are not checked (the JSON API documents this). | [`test_edit_conflicts.py`](tests/service/test_edit_conflicts.py), [`test_edit_conflicts_api.py`](tests/api/test_edit_conflicts_api.py), [`test_concurrency.py`](tests/service/test_concurrency.py) |
| Oversized requests | Body limits are enforced while streaming (413), including chunked bodies and webhooks; login fields, message text and model input are length-bounded. | [`test_http_security.py`](tests/test_http_security.py), [`test_intake_hardening.py`](tests/service/test_intake_hardening.py) |
| Malicious brand-kit uploads | Logos are limited by type, size and pixel dimensions. SVG is rebuilt from an allow-list: scripts, event handlers, external references, styles, entities and deep nesting are rejected or removed, and logos are served with a restrictive policy. | [`test_brand.py`](tests/brand/test_brand.py), [`test_brand_hardening.py`](tests/brand/test_brand_hardening.py) |
| Secrets and half-configured start-up | Outside demo mode the app refuses to start without an ERP, a secret key of sufficient length and an admin password that is not the default and is long enough. Partial WhatsApp settings and connector settings in demo mode are refused. The demo login is refused on a non-loopback address. | [`test_config.py`](tests/test_config.py), [`test_auth.py`](tests/test_auth.py), [`test_api_production.py`](tests/api/test_api_production.py) |

### Second review, 2026-12-20

After user accounts were added, the author ran a second internal review with AI reviewer agents. One attacked accounts, roles, sessions and login, as a clerk and as an outsider. One tested two clerks working on the same request at the same moment, 50 rounds per scenario. It was not an external audit or a penetration test.

What held:

- No route let a clerk reach an admin function or act as another user.
- Sessions could not be forged or reused across accounts.
- Every login path costs one password hash and answers the same.
- Usernames cannot carry markup.
- In every concurrent round exactly one ERP order was created, and the order sent matched what was approved.

What was found and fixed, each with a test in [`test_accounts.py`](tests/test_accounts.py) or the new edit-conflict tests:

- Logged-out sessions became valid again after a demo reset.
- A rate-limited login still hashed the password, so a flood slowed other users.
- A user could be named `system`, the name automatic events use.
- On Postgres, a user created after a demo reset was refused as a duplicate.
- Accounts made under the demo login stayed active when the same database went live.
- Simultaneous edits by two clerks overwrote each other without warning. Requests now carry a version and a stale save is refused (see the table row "Two clerks changing the same request").

### Known gaps

- There is one admin account, set in the environment, and two roles (admin and clerk). Clerks have their own logins, but there is no self-service password change, no password reset by email, no multi-factor sign-in and no lockout of an account beyond the login delay.
- The draft queue and the login limiter are in memory, so a single app process is assumed.
- The page does not refresh on its own, except while an AI draft is pending. A clerk sees a colleague's change at the next action (which is refused if the request changed, and reloads it) or after a reload.
- No TLS in the stack; run it behind an HTTPS reverse proxy.
- Whether a model-proposed line is "certain" is the model's own judgement; lines with any doubt need clerk review.
- No stock reservation between approved but unsubmitted requests, and orders made in other systems are not visible.
- The WhatsApp webhook has no replay window.
- Message text, subjects, customer names and catalog entries go to the configured model provider.

## Security model in short

- Login: the admin account from the environment and clerk accounts the admin adds in the app (passwords hashed with scrypt, at least 12 characters), a signed HTTP-only session cookie (12 hours, ended on the server at logout, on a password reset, and when an account is deactivated or deleted), a growing delay after failed logins, accounts made in demo mode removed when the database first starts outside it, and startup checks that refuse weak or missing secrets outside demo mode. Only the admin can manage users, branding and connections; the server enforces this.
- Requests that change data from the browser need the `X-Requested-With: order-desk` header and a same-origin source (CSRF).
- Webhooks are verified by HMAC-SHA256 signature over the raw body, with a signed timestamp required by default.
- Request bodies are size-limited (413 over the limit).
- Responses carry a Content-Security-Policy, `X-Frame-Options`, `nosniff` and related headers.
- Uploaded SVG logos are sanitised.
- The model only proposes order lines and treats message text as data. Prices, units, customers, stock and approval are decided by rules and the ERP, and a clerk approves every order.
- The demo login (`admin` / `admin`) is refused on a non-loopback address.

The stack has no TLS termination; run it behind an HTTPS reverse proxy. The README section "Limits and security notes" lists what the design does not cover.
