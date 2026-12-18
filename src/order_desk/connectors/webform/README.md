# Website form connector

A generic webhook for a website order form (or a form service that can post JSON).

## Receives

`POST /webhooks/web` with JSON `{name, email, phone (optional), message, reference (optional), submitted_at (optional)}`. `message` and one of `email` or `phone` are required. The sender is the email (else the phone). The message id is `reference` if given, otherwise a hash of the raw body, so a redelivery of the same body is recognised.

## Signature

`X-Signature-256: sha256=<hex>`, the HMAC-SHA256 of the raw body with the shared secret. Verified in constant time over the raw bytes before parsing; 401 on a missing or wrong signature.

Replay protection: if the request carries `X-Timestamp: <unix seconds>`, the signed message is `<timestamp>.<raw body>` and requests more than 5 minutes off are rejected. Set `require_timestamp=True` to demand it on every request.

## Sending

A web form has no thread, so `send` raises `ChannelError`. Replies to website requests go by email through the mailbox connector.

## Settings

shared secret; optionally require timestamp and the maximum age.

## Public address

Real webhooks need a public HTTPS address: a tunnel locally, or a domain with a certificate on a server.
