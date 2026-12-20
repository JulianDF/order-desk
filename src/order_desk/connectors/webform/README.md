# Website form connector

A generic webhook for a website order form (or a form service that can post JSON).

## Receives

`POST /webhooks/web` with JSON `{name, email, phone (optional), message, reference (optional), submitted_at (optional)}`. `message` and one of `email` or `phone` are required; `email` must be exactly one address and `phone` at most 32 characters. The sender is the email (else the phone).

A redelivery is recognised by its message id. With a `reference`, the id is derived from the sender and the reference, so one visitor cannot reuse another visitor's reference to have their order ignored; send a reference that is unique per submission and the same on every retry. Without one, the id is derived from the signed timestamp and the raw body: two identical orders sent at different times are both taken in, and a retry is recognised only if it repeats the same timestamp.

What the form says about who is writing is typed by the visitor, so a matching customer account is only a suggestion until the clerk confirms it.

## Signature

`X-Signature-256: sha256=<hex>`, the HMAC-SHA256 of the raw body with the shared secret. Verified in constant time over the raw bytes before parsing; 401 on a missing or wrong signature.

Replay protection: the request carries `X-Timestamp: <unix seconds>`, the signed message is `<timestamp>.<raw body>`, and requests more than 5 minutes off are rejected. The timestamp is required by default; `WEBFORM_REQUIRE_TIMESTAMP=false` also accepts requests without it, signed over the raw body alone, which can then be replayed.

## Sending

A web form has no thread, so `send` raises `ChannelError`. Replies to website requests go by email through the mailbox connector.

## Settings

shared secret; whether the timestamp is required (default yes) and the maximum age.

## Public address

Real webhooks need a public HTTPS address: a tunnel locally, or a domain with a certificate on a server.
