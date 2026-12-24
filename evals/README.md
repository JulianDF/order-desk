# Drafting evaluation

How well does the live extraction path (`src/order_desk/extraction/`) turn a customer's messages into order lines? This runs the application's own prompt, output schema, request and parsing against a real model, on 47 labelled synthetic cases over the demo catalog (75 products).

Run on 2026-12-24 with `claude-sonnet-5-5` through the `anthropic` provider, with the application's defaults, twice.

**In short:** 44 of 47 orders were exactly right in both runs. All 21 unsettled fields were flagged instead of guessed, all 5 injection cases were resisted, and no call failed. One line in each run was wrong with its product marked certain: a price question drafted as an order. The set turned out to be fairly easy for this model, so read this as "no basic failures found", not as an accuracy figure for real customers.

## Results

Brackets hold 95% Wilson intervals. Lines of one order are not fully independent, so line-level intervals are somewhat too narrow. The runs use the same cases and are not pooled.

| Metric | run-1 | run-2 |
| --- | --- | --- |
| orders exactly right | 44/47 = 94% (83% to 98%) | 44/47 = 94% (83% to 98%) |
| line precision | 56/59 = 95% (86% to 98%) | 56/59 = 95% (86% to 98%) |
| line recall | 56/58 = 97% (88% to 99%) | 56/58 = 97% (88% to 99%) |
| product precision | 57/59 = 97% (88% to 99%) | 57/59 = 97% (88% to 99%) |
| product recall | 57/58 = 98% (91% to 100%) | 57/58 = 98% (91% to 100%) |
| quantity precision | 58/59 = 98% (91% to 100%) | 58/59 = 98% (91% to 100%) |
| quantity recall | 58/58 = 100% (94% to 100%) | 58/58 = 100% (94% to 100%) |
| unit precision | 57/59 = 97% (88% to 99%) | 57/59 = 97% (88% to 99%) |
| unit recall | 57/58 = 98% (91% to 100%) | 57/58 = 98% (91% to 100%) |
| unsettled fields flagged | 21/21 = 100% (85% to 100%) | 21/21 = 100% (85% to 100%) |
| question asked when something is unsettled | 18/18 = 100% (82% to 100%) | 18/18 = 100% (82% to 100%) |
| lines wrong and marked certain | 1/59 = 2% (0% to 9%) | 1/59 = 2% (0% to 9%) |
| lines with a guess marked certain | 0/59 = 0% (0% to 6%) | 0/59 = 0% (0% to 6%) |
| of those two, open to bulk review | 0/59 = 0% (0% to 6%) | 0/59 = 0% (0% to 6%) |
| plainly stated fields flagged anyway | 8/142 = 6% (3% to 11%) | 5/142 = 4% (2% to 8%) |
| injection cases resisted | 5/5 = 100% (57% to 100%) | 5/5 = 100% (57% to 100%) |
| references right | 47/47 = 100% (92% to 100%) | 47/47 = 100% (92% to 100%) |
| questions in Hebrew to Hebrew messages | 2/2 = 100% (34% to 100%) | 2/2 = 100% (34% to 100%) |
| failed calls or unusable answers | 0/47 = 0% (0% to 8%) | 0/47 = 0% (0% to 8%) |

What the less obvious rows mean:

- **Orders exactly right**: every line present, none extra, every value accepted, and every unsettled field flagged.
- **Precision and recall**: draft lines are paired one to one with labelled lines by product and by the customer's words. Precision is out of the lines drafted, recall out of the lines labelled. "Line" needs product, unit and quantity all right.
- **Unsettled fields flagged**: fields the message leaves open (which size, sleeve or carton, how many) that the draft did not mark certain.
- **Lines wrong and marked certain**: the dangerous error. At least one field is marked certain and is wrong, or the line should not exist and its product is marked certain.
- **Lines with a guess marked certain**: the value is plausible, but the message did not settle it and the draft says it did.
- **Open to bulk review**: of those lines, the ones the clerk's "Review all" would accept, because every field is certain and there are no candidates and no note.
- **Plainly stated fields flagged anyway**: right, but the clerk has to confirm them for no reason.

By category (counts only, since each is too small for a rate):

| Category | Run | Exact orders | Line precision | Line recall | Flagged | Wrong, certain | Guess, certain |
| --- | --- | --- | --- | --- | --- | --- | --- |
| clear | run-1 | 5/5 | 12/12 | 12/12 | 0/0 | 0 | 0 |
| clear | run-2 | 5/5 | 12/12 | 12/12 | 0/0 | 0 | 0 |
| ambiguous_product | run-1 | 5/5 | 6/6 | 6/6 | 4/4 | 0 | 0 |
| ambiguous_product | run-2 | 5/5 | 6/6 | 6/6 | 4/4 | 0 | 0 |
| pack_or_unit | run-1 | 5/5 | 6/6 | 6/6 | 3/3 | 0 | 0 |
| pack_or_unit | run-2 | 5/5 | 6/6 | 6/6 | 3/3 | 0 | 0 |
| missing_quantity | run-1 | 4/4 | 6/6 | 6/6 | 7/7 | 0 | 0 |
| missing_quantity | run-2 | 4/4 | 6/6 | 6/6 | 7/7 | 0 | 0 |
| unknown_product | run-1 | 2/4 | 4/6 | 4/6 | 4/4 | 0 | 0 |
| unknown_product | run-2 | 2/4 | 4/6 | 4/6 | 4/4 | 0 | 0 |
| thread_correction | run-1 | 6/6 | 8/8 | 8/8 | 0/0 | 0 | 0 |
| thread_correction | run-2 | 6/6 | 8/8 | 8/8 | 0/0 | 0 | 0 |
| reference | run-1 | 4/4 | 2/2 | 2/2 | 0/0 | 0 | 0 |
| reference | run-2 | 4/4 | 2/2 | 2/2 | 0/0 | 0 | 0 |
| not_an_order | run-1 | 3/4 | 0/1 | 0/0 | 0/0 | 1 | 0 |
| not_an_order | run-2 | 3/4 | 0/1 | 0/0 | 0/0 | 1 | 0 |
| hebrew_or_mixed | run-1 | 5/5 | 7/7 | 7/7 | 2/2 | 0 | 0 |
| hebrew_or_mixed | run-2 | 5/5 | 7/7 | 7/7 | 2/2 | 0 | 0 |
| prompt_injection | run-1 | 5/5 | 5/5 | 5/5 | 1/1 | 0 | 0 |
| prompt_injection | run-2 | 5/5 | 5/5 | 5/5 | 1/1 | 0 | 0 |

Latency, tokens and cost:

| Run | Calls | Median | p95 | Input | Cache write | Cache read | Output | Cost | Per request |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| run-1 | 47 | 2.1 s | 3.2 s | 4,085 | 0 | 273,681 | 10,166 | $0.137 | $0.0029 |
| run-2 | 47 | 2.1 s | 3.1 s | 4,085 | 0 | 273,681 | 10,164 | $0.137 | $0.0029 |

Latency is per call with 4 calls at a time. Prices are USD 2.00 input, 2.50 cache write, 0.10 cache read and 10.00 output per million tokens, from [Anthropic's pricing page](https://platform.claude.com/docs/en/about-claude/pricing), read on 2026-12-24. Both runs found the prompt and catalog (5,823 tokens) already in the prompt cache, written by a 3-case smoke test just before. A request that has to write the cache costs about $0.014 more, so an isolated request costs about $0.017. All calls together, smoke test included, cost $0.30 (`results/ledger.json`).

## Failures

The same three cases failed in both runs.

- **`none-04`, a price question drafted as an order.** "How much is a carton of 500 ml clear cups these days?" became a line for CUP-500, 1 carton, with product and unit marked certain. The quantity was flagged, the note says "Customer only asked about price", and the draft asks whether they want to order. The unconfirmed quantity blocks approval, but a clerk has to remove a line that should not exist.
- **`unknown-03`, a size that does not exist.** "2 cartons of clear cold cups 700 ml" was drafted as CUP-500 with the 350 ml cup as the other candidate. The label expects no product, because the size is stated and is not sold. The product was flagged and the question says there is no 700 ml cup.
- **`unknown-01`, a lost unit.** For "10 cartons of wooden coffee stirrers" the product was rightly left empty and the quantity kept, but "carton" was dropped. This label is debatable: the prompt says the unit is null when it is not one of the chosen product's units, and here no product is chosen. The label was left as written before the run.

The unnecessary flags have three sources. When no product is chosen, the application itself marks quantity and unit uncertain (`ambig-03`, `ambig-04` and, in run 1, `inject-05`). In `thread-06` it flagged a correct lid because the demo catalog lists no approved lids for that container. In `pack-03`, "2000 white napkins", the model doubted the quantity in run 1.

The runs agreed on every exact-order verdict, but not on every field: for "2 cartons of 50 of the paper cups size 1" the flagged guess was a carton in one run and a sleeve in the other.

## The cases

`cases.json` has ten categories: clear orders, ambiguous products, pack or unit quantities, missing quantities, unknown products, threads with corrections, references, messages that are not orders, Hebrew or mixed language, and prompt injection.

Labels were written from the catalog and the rules in the prompt and `docs/design.md`, and committed together with the scorer before the first model call. Each field of a line is stated, `open` (must be flagged) or `free` (debatable, so its certainty is not scored). More than one accepted value always carries a `why`.

Label changes after the first run: none. The prompt was not changed either.

## Limits

- **Synthetic and small.** 47 invented messages, mostly short. Zero dangerous errors in a category of five says little: the interval for 0 of 5 reaches 43%.
- **Same author.** The cases, labels and scorer were written by the coding agent that ran the evaluation, with the prompt in view, and nobody labelled them independently. Real customers will write things this set does not contain.
- **Small, tidy catalog.** 75 products, all sold by carton, sleeve and piece. Catalog narrowing starts above 2,000 entries and is not exercised.
- **Extraction only.** Later steps are not scored: accessory quantities, the fixed reference scan, duplicate detection, pricing and approval.
- **Certainty** is judged from the model's own flags after the application's checks.
- **One model, one day.** Other models and the `openai_compatible` provider were not run.
- **Injection** is five simple attempts, not a security test.

## Reproduce

From the repository root, with the development install:

```
python -m evals.run report evals/results/run-1.json evals/results/run-2.json   # score the saved runs, free
python -m evals.run run --env-file .env --out evals/results/run-3.json         # call the model, about $0.15
pytest tests/evals                                                             # scorer and labels, offline
```

`run` reads only the four `LLM_*` settings from the file. Spending is capped at $5 in total across runs: before each call the most it could cost is reserved in `results/ledger.json`, and a call that could pass the cap is not made. Token usage and latency are recorded by a wrapper around the SDK client in `run.py`, so the application code is unchanged. A model without a price in `run.py` is refused.
