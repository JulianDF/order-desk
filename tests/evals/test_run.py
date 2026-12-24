"""The runner: metering, the spending cap and settings. The model client is a fake."""

import json
from types import SimpleNamespace

import pytest

from evals.dataset import ROOT, load_cases, load_catalog, to_input
from evals.run import (
    HARD_CAP_USD,
    PRICES,
    Budget,
    BudgetExceeded,
    MeteredClient,
    read_settings,
    report,
)
from order_desk.extraction.anthropic_provider import AnthropicExtractor
from order_desk.extraction.base import ExtractionError

PRICE = PRICES["claude-sonnet-5-5"]


class FakeClient:
    max_retries = 2

    def __init__(self, error=None):
        self.messages, self.error, self.requests = self, error, []

    def create(self, **request):
        self.requests.append(request)
        if self.error:
            raise self.error
        answer = {"subject": "s", "references": [], "clarification": "", "lines": []}
        usage = SimpleNamespace(
            input_tokens=1000,
            cache_creation_input_tokens=None,
            cache_read_input_tokens=5000,
            output_tokens=200,
        )
        block = SimpleNamespace(type="text", text=json.dumps(answer))
        return SimpleNamespace(content=[block], usage=usage, stop_reason="end_turn", model="m")


def metered(tmp_path, fake, **kwargs):
    budget = Budget(tmp_path / "ledger.json", **kwargs)
    client = MeteredClient(fake, PRICE, budget)
    return AnthropicExtractor("key", "claude-sonnet-5-5", client=client), client, budget


def data():
    return to_input(load_cases()[0], load_catalog())


def test_usage_and_cost_are_recorded_around_the_real_extractor(tmp_path):
    fake = FakeClient()
    extractor, client, budget = metered(tmp_path, fake)
    assert extractor.draft(data()).lines == []
    record = client.take()
    assert record["usage"] == {"input": 1000, "cache_write": 0, "cache_read": 5000, "output": 200}
    assert record["cost_usd"] == pytest.approx(0.002 + 0.0005 + 0.002)
    assert budget.spent == pytest.approx(record["cost_usd"])
    assert Budget(tmp_path / "ledger.json").spent == pytest.approx(budget.spent)
    assert fake.requests[0]["output_config"]["format"]["type"] == "json_schema"


def test_no_call_is_made_when_it_could_break_the_cap(tmp_path):
    fake = FakeClient()
    extractor, _, _ = metered(tmp_path, fake, cap=0.01)
    with pytest.raises(BudgetExceeded):
        extractor.draft(data())
    assert fake.requests == []


def test_the_cap_cannot_be_raised(tmp_path):
    assert Budget(tmp_path / "ledger.json", cap=100).cap == HARD_CAP_USD


def test_a_failed_call_keeps_its_reservation(tmp_path):
    import anthropic
    import httpx

    request = httpx.Request("POST", "https://example.test")
    fake = FakeClient(anthropic.APIConnectionError(request=request))
    extractor, client, budget = metered(tmp_path, fake)
    with pytest.raises(ExtractionError):
        extractor.draft(data())
    assert client.take()["usage"] is None
    assert budget.spent > 0


def test_only_the_model_settings_are_read(tmp_path):
    env = tmp_path / ".env"
    env.write_text("# c\nLLM_MODEL='m'\nLLM_API_KEY=k\nSECRET_KEY=no\n")
    assert read_settings(env) == {
        "LLM_PROVIDER": "",
        "LLM_MODEL": "m",
        "LLM_API_KEY": "k",
        "LLM_BASE_URL": "",
    }


def test_the_published_tables_match_the_saved_runs():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    tables = report([ROOT / "results" / "run-1.json", ROOT / "results" / "run-2.json"])
    for table in tables.split("\n\n")[:3]:
        assert table in readme
