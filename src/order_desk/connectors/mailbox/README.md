# Mailbox connector

Orders sent by email.

## Receives

`POST /webhooks/email` with a normalised new-mail notification: `{message_id, from, from_name, subject, text, thread_id or in_reply_to/references, received_at, auth}`. The thread key is `thread_id`, else the first reference, else `in_reply_to`, else the message's own id. A redelivery has the same `message_id`.

Refused with 400: a `from` that is not exactly one email address (a header with several addresses would make every reply go to all of them), a `message_id` longer than 300 characters and a thread key longer than 500.

## Who the sender is

Anyone can put any address in an email's From header, so the From address alone does not identify a customer. The relay reports what it checked in the signed body:

- `"auth": {"dmarc": "pass"}`: the message passed DMARC for its From domain. A bare SPF or DKIM pass is not enough, because neither ties the visible From address to the domain that was checked.
- `"authenticated": true`: the relay vouches for the From address by its own means.

With either, a From address that matches a customer opens the request linked to that account. Without them, the matching account is only a suggestion and the clerk confirms the customer before prices apply or the order can be approved, as with the website form. A reply on an existing thread from an unauthenticated address is attached, with a note for the clerk to check it.

Set `MAILBOX_TRUST_SENDER=true` only when the relay itself rejects every message that fails DMARC; every sender then counts as authenticated.

This is a generic signed webhook for an inbound-mail relay or a small forwarder to post to. Gmail's own mechanism is `users.watch` with Cloud Pub/Sub, and Microsoft Graph uses change notifications. A relay that adapts either of those to this webhook is outside this module.

## Signature

Same scheme as the website form connector: `X-Signature-256: sha256=<hex>`, HMAC-SHA256 of `<X-Timestamp>.<raw body>` with the shared secret. The signed `X-Timestamp` (unix seconds, at most 5 minutes off) is required unless `MAILBOX_REQUIRE_TIMESTAMP=false`, in which case a request without it is signed over the raw body alone. 401 on failure.

## Sending

SMTP with the standard library (STARTTLS, SSL or none). With STARTTLS and SSL the server's certificate and host name are verified against the system's trusted certificate authorities. Security `none` with an SMTP login is refused unless the host is this machine (`localhost`, `127.0.0.1`, `::1`), because the password would travel in clear text. The recipient must be exactly one address. `thread` is set as `In-Reply-To` and `References` so the reply lands on the same thread. SMTP errors raise `ChannelError`; a connection lost while the message was being handed over is reported as an unknown outcome, because the server may already have accepted it.

## Settings

webhook secret; whether the timestamp is required (default yes); whether to trust the relay's senders (default no); SMTP host, port, username, password, from address, security mode.

## Public address

Real webhooks need a public HTTPS address: a tunnel locally, or a domain with a certificate on a server.
