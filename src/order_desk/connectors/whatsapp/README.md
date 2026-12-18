# WhatsApp connector

Receives customer messages from the WhatsApp Business Platform (Cloud API) and sends text replies.

## Receives

- `GET /webhooks/whatsapp`: Meta's verification handshake. Answers the `hub.challenge` value when `hub.mode` is `subscribe` and `hub.verify_token` matches the configured token, otherwise 403.
- `POST /webhooks/whatsapp`: event notifications. Text messages become inbound messages (message id, sender number, profile name, timestamp). Other types (image, audio, document and so on) are ingested as a short note such as `[image received]` plus any caption, so the clerk sees them. Status updates (sent, delivered, read) are ignored. The endpoint answers 200 quickly; Meta retries non-200 answers for up to 7 days, so redelivery is expected and carries the same message id.

## Signature

Meta signs every notification with `X-Hub-Signature-256: sha256=<hex>`, an HMAC-SHA256 of the raw request body keyed with the app secret. The connector checks it in constant time over the raw bytes before parsing and answers 401 on a missing or wrong signature.

## Sending

`POST https://graph.facebook.com/<version>/<phone-number-id>/messages` with a bearer access token and a `text` body. Free-form text is allowed only inside the 24-hour customer service window, which opens when the customer messages the business and resets with each new customer message. Outside it, only pre-approved template messages can be sent; this connector does not send templates, so a late confirmation raises `ChannelError`. The customer must also have opted in.

## Settings

verify token (you choose it and enter it in the Meta app dashboard), app secret, access token, phone number id, Graph API version (default `v27.0`).

## Public address

Meta must reach the webhook over public HTTPS: a tunnel when running locally, or a domain with a certificate on a server.
