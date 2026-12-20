# WhatsApp connector

Receives customer messages from the WhatsApp Business Platform (Cloud API) and sends text replies.

## Receives

- `GET /webhooks/whatsapp`: Meta's verification handshake. Answers the `hub.challenge` value when `hub.mode` is `subscribe` and `hub.verify_token` matches the configured token, otherwise 403.
- `POST /webhooks/whatsapp`: event notifications. Text messages become inbound messages (message id, sender number, profile name, timestamp). Quick-reply buttons and interactive replies (`button.text`, `interactive.button_reply.title`, `interactive.list_reply.title`) become the text the customer chose. Media and other types (image, audio, document and so on) are ingested as a short note such as `[image received]` plus any caption, so the clerk sees them. Reactions, system notices, unsupported content and status updates (sent, delivered, read) are ignored, as are messages addressed to a phone number id other than the configured one. A signed notification is always answered 200: an entry that cannot be read is logged and skipped, because Meta retries non-200 answers for up to 7 days. Redelivery is expected and carries the same message id.

The sender's number is verified by the platform, so a number that matches a customer links the request to that account directly.

## Signature

Meta signs every notification with `X-Hub-Signature-256: sha256=<hex>`, an HMAC-SHA256 of the raw request body keyed with the app secret. The connector checks it in constant time over the raw bytes before parsing and answers 401 on a missing or wrong signature.

## Sending

`POST https://graph.facebook.com/<version>/<phone-number-id>/messages` with a bearer access token and a `text` body. Free-form text is allowed only inside the 24-hour customer service window, which opens when the customer messages the business and resets with each new customer message. Outside it, only pre-approved template messages can be sent. The customer must also have opted in.

For the order confirmation, set `WHATSAPP_CONFIRMATION_TEMPLATE` to the name of an approved template whose body has one text parameter, the order number (and `WHATSAPP_TEMPLATE_LANGUAGE` to its language code, default `en`). When the customer's last message is more than 24 hours old, the confirmation is sent as that template. The payload follows Meta's documented message-template format and has not been tried against a live WhatsApp Business account. Without a template, such a confirmation is not attempted and the clerk is told why.

A send that fails before reaching Meta (connection refused) is reported as not sent. A send whose answer is lost (read timeout, a 5xx answer, an unreadable answer) is reported as an unknown outcome, because Meta may already have delivered it; the clerk is told before retrying.

## Settings

verify token (you choose it and enter it in the Meta app dashboard), app secret, access token, phone number id, Graph API version (default `v27.0`), confirmation template name and language (optional).

## Public address

Meta must reach the webhook over public HTTPS: a tunnel when running locally, or a domain with a certificate on a server.
