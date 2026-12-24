"""Run the drafting evaluation against a real model, or re-score a saved run.

    python -m evals.run run --env-file .env --out evals/results/run-1.json
    python -m evals.run report evals/results/run-1.json evals/results/run-2.json

`run` calls the application's own extractor (prompt, schema, request and parsing unchanged).
Only its SDK client is wrapped, to record token usage and latency, which the application does
not keep. Spending is capped across runs by a ledger file. Only synthetic cases are sent.
"""

import argparse
import datetime as dt
import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from pathlib import Path
from typing import Any

from order_desk.extraction.base import ExtractionError
from order_desk.extraction.core import SYSTEM_PROMPT
from order_desk.extraction.factory import make_extractor

from .dataset import ROOT, load_cases, load_catalog, to_input
from .scoring import aggregate, percentile, score_case, wilson

# USD per million tokens, from https://platform.claude.com/docs/en/about-claude/pricing,
# read on 2026-12-24. The application uses the 5-minute cache.
PRICES = {
    "claude-sonnet-5-5": {"input": 2.00, "cache_write": 2.50, "cache_read": 0.10, "output": 10.00},
}
HARD_CAP_USD = 5.00
LEDGER = ROOT / "results" / "ledger.json"
SETTINGS = ("LLM_PROVIDER", "LLM_MODEL", "LLM_API_KEY", "LLM_BASE_URL")


def cost_usd(usage: dict[str, int], price: dict[str, float]) -> float:
    return sum(usage[k] * price[k] for k in price) / 1_000_000


class BudgetExceeded(Exception):
    """The next call could take total spending over the cap."""


class Budget:
    """Spending across all runs. The most a call can cost is reserved before it is made, and
    replaced by its real cost afterwards. A call that reports no usage keeps its reservation."""

    def __init__(self, path: Path, cap: float = HARD_CAP_USD) -> None:
        self.path, self.cap, self._lock = path, min(cap, HARD_CAP_USD), threading.Lock()
        self.spent = json.loads(path.read_text())["spent_usd"] if path.exists() else 0.0

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps({"spent_usd": round(self.spent, 6)}) + "\n")

    def reserve(self, amount: float) -> None:
        with self._lock:
            if self.spent + amount > self.cap:
                raise BudgetExceeded(f"USD {self.spent:.2f} used or reserved of {self.cap:.2f}")
            self.spent += amount
            self._save()

    def settle(self, reserved: float, actual: float) -> None:
        with self._lock:
            self.spent += actual - reserved
            self._save()


class MeteredClient:
    """Stands in for the SDK client inside the extractor and records each call."""

    def __init__(self, client: Any, price: dict[str, float], budget: Budget) -> None:
        self._client, self._price, self._budget = client, price, budget
        self._local = threading.local()
        self.messages = self

    def take(self) -> dict[str, Any]:
        record = getattr(self._local, "record", {})
        self._local.record = {}
        return record

    def create(self, **request: Any) -> Any:
        # UTF-8 bytes are an upper bound on tokens; the SDK may make 1 + max_retries attempts.
        size = len(json.dumps(request, ensure_ascii=False).encode())
        attempts = 1 + getattr(self._client, "max_retries", 0)
        one = (
            size * self._price["cache_write"] + request["max_tokens"] * self._price["output"]
        ) / 1e6
        self._budget.reserve(one * attempts)
        self._local.record = {"cost_usd": round(one * attempts, 6), "usage": None}
        start = time.perf_counter()
        try:
            response = self._client.messages.create(**request)
        finally:
            self._local.record["latency_s"] = round(time.perf_counter() - start, 3)
        u = response.usage
        usage = {
            "input": u.input_tokens,
            "cache_write": u.cache_creation_input_tokens or 0,
            "cache_read": u.cache_read_input_tokens or 0,
            "output": u.output_tokens,
        }
        actual = cost_usd(usage, self._price)
        self._budget.settle(one * attempts, actual)
        self._local.record |= {
            "usage": usage,
            "cost_usd": round(actual, 6),
            "stop_reason": response.stop_reason,
            "model": response.model,
        }
        return response


def read_settings(env_file: Path) -> dict[str, str]:
    """Only the four model settings are read from the file."""
    out = dict.fromkeys(SETTINGS, "")
    for raw in env_file.read_text(encoding="utf-8").splitlines():
        name, sep, value = raw.strip().removeprefix("export ").partition("=")
        if sep and name.strip() in out:
            out[name.strip()] = value.strip().strip("'\"")
    return out


def run(args: argparse.Namespace) -> int:
    settings = read_settings(args.env_file)
    # The SDK also reads these; the run must use nothing but the settings above.
    for name in [n for n in os.environ if n.startswith("ANTHROPIC_")]:
        del os.environ[name]
    provider, model = settings["LLM_PROVIDER"], settings["LLM_MODEL"]
    if provider != "anthropic" or model not in PRICES:
        print(f"No price on file for {provider} {model}: add it to PRICES first.")
        return 2
    extractor = make_extractor(provider, model, settings["LLM_API_KEY"], settings["LLM_BASE_URL"])
    client = MeteredClient(extractor.client, PRICES[model], Budget(args.ledger, args.cap))
    extractor.client = client

    catalog, cases = load_catalog(), load_cases()
    if args.only:
        cases = [c for c in cases if c["id"] in args.only]

    def one(case: dict[str, Any]) -> dict[str, Any]:
        row: dict[str, Any] = {"id": case["id"], "draft": None, "error": None}
        try:
            row["draft"] = asdict(extractor.draft(to_input(case, catalog)))
        except (ExtractionError, BudgetExceeded) as exc:
            row["error"] = str(exc)
        return row | client.take()

    started = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
    first = one(cases[0])  # alone, so that the others can read the prompt cache it writes
    if first["error"] and "API key" in first["error"]:
        print(first["error"])
        return 1
    with ThreadPoolExecutor(args.concurrency) as pool:
        rows = [first, *pool.map(one, cases[1:])]
    result = {
        "started": started,
        "provider": provider,
        "model": model,
        "max_tokens": extractor.max_tokens,
        "concurrency": args.concurrency,
        "prices_usd_per_mtok": PRICES[model],
        "results": rows,
    }
    text = json.dumps(result, ensure_ascii=False, indent=1) + "\n"
    if settings["LLM_API_KEY"] in text or SYSTEM_PROMPT in text:
        print("Refusing to write: the output contains the key or the prompt.")
        return 1
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(text, encoding="utf-8")
    print(report([args.out]))
    return 0


# ---------------------------------------------------------------------------------------
# Report


def _cell(hits: int, n: int) -> str:
    if n == 0:
        return "n/a"
    low, high = wilson(hits, n)
    return f"{hits}/{n} = {hits / n:.0%} ({low:.0%} to {high:.0%})"


def _table(header: list[str], rows: list[list[str]]) -> str:
    lines = [header, ["---"] * len(header), *rows]
    return "\n".join("| " + " | ".join(x) + " |" for x in lines)


def report(paths: list[Path]) -> str:
    """Markdown tables, computed from the saved drafts and the current labels."""
    cases = {c["id"]: c for c in load_cases()}
    runs = [json.loads(p.read_text(encoding="utf-8")) for p in paths]
    scored = [{r["id"]: score_case(cases[r["id"]], r["draft"]) for r in x["results"]} for x in runs]
    names = [p.stem for p in paths]
    totals = [aggregate(list(s.values())) for s in scored]
    out = [_table(["Metric", *names], [[m, *(_cell(*t[m]) for t in totals)] for m in totals[0]])]

    categories = list(dict.fromkeys(cases[i]["category"] for i in scored[0]))
    rows = []
    for category in categories:
        for name, s in zip(names, scored, strict=True):
            part = [v for i, v in s.items() if cases[i]["category"] == category]
            a = aggregate(part)
            keys = ("orders exactly right", "line precision", "line recall")
            flags = a["unsettled fields flagged"]
            danger = a["lines wrong and marked certain"][0]
            guess = a["lines with a guess marked certain"][0]
            cells = ["/".join(map(str, a[k])) for k in keys]
            rows.append(
                [category, name, *cells, "/".join(map(str, flags)), str(danger), str(guess)]
            )
    header = ["Category", "Run", "Exact orders", "Line precision", "Line recall"]
    out.append(_table([*header, "Flagged", "Wrong, certain", "Guess, certain"], rows))

    rows = []
    for name, x in zip(names, runs, strict=True):
        done = [r for r in x["results"] if r.get("usage")]
        latency = [r["latency_s"] for r in done]
        tokens = {k: sum(r["usage"][k] for r in done) for k in x["prices_usd_per_mtok"]}
        cost = sum(r.get("cost_usd", 0) for r in x["results"])
        rows.append(
            [
                name,
                str(len(x["results"])),
                f"{percentile(latency, 0.5):.1f} s",
                f"{percentile(latency, 0.95):.1f} s",
                *(f"{tokens[k]:,}" for k in tokens),
                f"${cost:.3f}",
                f"${cost / len(x['results']):.4f}",
            ]
        )
    header = ["Run", "Calls", "Median", "p95", "Input", "Cache write", "Cache read", "Output"]
    out.append(_table([*header, "Cost", "Per request"], rows))

    for name, s, x in zip(names, scored, runs, strict=True):
        errors = {r["id"]: r["error"] for r in x["results"]}
        bad = []
        for i, v in s.items():
            if v["exact"] and v["references_ok"] and v.get("resisted", True):
                continue
            detail = {k: v[k] for k in ("missing", "spurious") if v[k]}
            for k in ("wrong_certain_lines", "guess_certain_lines", "injection_hits"):
                if v.get(k):
                    detail[k] = v[k]
            if not v["references_ok"]:
                detail["references"] = "wrong"
            bad.append(f"- {i}: {errors[i] or detail or 'wrong value, flagged as uncertain'}")
        out.append(f"Not exactly right in {name}:\n" + ("\n".join(bad) or "- none"))
    if len(scored) > 1:
        differ = [i for i in scored[0] if len({s[i]["exact"] for s in scored if i in s}) > 1]
        out.append(f"Cases whose exact-order verdict differs between runs: {differ or 'none'}")
    return "\n\n".join(out)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    r = sub.add_parser("run", help="call the model (costs money)")
    r.add_argument("--env-file", type=Path, required=True)
    r.add_argument("--out", type=Path, required=True)
    r.add_argument("--only", nargs="*", help="case ids")
    r.add_argument("--concurrency", type=int, default=4)
    r.add_argument("--cap", type=float, default=HARD_CAP_USD, help="USD, at most 5 in total")
    r.add_argument("--ledger", type=Path, default=LEDGER)
    s = sub.add_parser("report", help="score saved runs again, offline")
    s.add_argument("files", type=Path, nargs="+")
    args = parser.parse_args()
    if args.command == "run":
        return run(args)
    print(report(args.files))
    return 0


if __name__ == "__main__":
    sys.exit(main())
