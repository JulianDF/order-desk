# Demo data

Everything in this folder is synthetic data, invented for the demo. No real company, customer, product or message appears here. The files are loaded only in demo mode, which is what you get when no model key, ERP or channel is configured. Nothing in this folder is read in any other mode.

The files:

- `catalog.json`: 75 sample products. Each has a SKU, name, category, the selling units it comes in (how many pieces in a carton and in a sleeve), pieces in stock, a list price per piece as a text decimal, `fits` (SKUs approved to be ordered with this product, such as lids for a cup) and `substitutes` (SKUs approved as replacements).
- `customers.json`: 10 sample customer accounts. Each has a contact person, a delivery window, a `price_factor` (the simulated ERP multiplies list prices by it to get that customer's price) and an invented phone number and email address (on a `.example` domain) so the sender of a message can be matched to the account.
- `requests.json`: 15 sample customer requests across WhatsApp, email and the website form. Each has the original message, the sender, and a pre-written draft of the order lines. Demo mode calls no model: the recorded extractor returns these samples, and the app labels them as sample drafts. A few carry extras that the simulated ERP and recorded extractor use: `duplicate_of` (the request this one repeats), `stale` (stock data is out of date), `fail_once` (the simulated ERP fails the first handoff), and `clarification` (the customer's sample reply to a question, with the line changes it makes).
