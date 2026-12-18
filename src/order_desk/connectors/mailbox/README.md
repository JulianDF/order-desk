# Mailbox connector

Orders sent by email.

## Receives

`POST /webhooks/email` with a normalised new-mail notification: `{message_id, from, from_name, subject, text, thread_id or in_reply_to/references, received_at}`. The thread key is `thread_id`, else the first reference, else `in_reply_to`, else the message's own id. A redelivery has the same `message_id`.

This is a generic signed webhook for an inbound-mail relay or a small forwarder to post to. Gmail's own mechanism is `users.watch` with Cloud Pub/Sub, and Microsoft Graph uses change notifications. A relay that adapts either of those to this webhook is outside this module.

## Signature

Same scheme as the website form connector: `X-Signature-256: sha256=<hex>`, HMAC-SHA256 of the raw body with the shared secret, optional `X-Timestamp` replay protection (5 minutes). 401 on failure.

## Sending

SMTP with the standard library (STARTTLS, SSL or none). `thread` is set as `In-Reply-To` and `References` so the reply lands on the same thread. SMTP errors raise `ChannelError`.

## Settings

webhook secret; SMTP host, port, username, password, from address, security mode.

## Public address

Real webhooks need a public HTTPS address: a tunnel locally, or a domain with a certificate on a server.
