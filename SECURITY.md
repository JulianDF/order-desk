# Security

## Supported version

Only the current `main` branch is supported.

## Reporting a vulnerability

Please report vulnerabilities privately, through GitHub's private vulnerability reporting on this repository (Security tab, "Report a vulnerability"). Do not open a public issue for a security problem.

## Security model in short

- Login: one admin account, a signed HTTP-only session cookie (12 hours, ended on the server at logout), a growing delay after failed logins, and startup checks that refuse weak or missing secrets outside demo mode.
- Requests that change data from the browser need the `X-Requested-With: order-desk` header and a same-origin source (CSRF).
- Webhooks are verified by HMAC-SHA256 signature over the raw body, with a signed timestamp required by default.
- Request bodies are size-limited (413 over the limit).
- Responses carry a Content-Security-Policy, `X-Frame-Options`, `nosniff` and related headers.
- Uploaded SVG logos are sanitised.
- The model only proposes order lines and treats message text as data. Prices, units, customers, stock and approval are decided by rules and the ERP, and a clerk approves every order.
- The demo login (`admin` / `admin`) is refused on a non-loopback address.

The stack has no TLS termination; run it behind an HTTPS reverse proxy. The README section "Limits and security notes" lists what the design does not cover.
