"""Certainty checks on the model's answer, limits on what is sent and kept, provider
request options, and error texts without secrets."""

import json

import httpx
import pytest

from order_desk.extraction.anthropic_provider import AnthropicExtractor
from order_desk.extraction.base import ExtractionError, ExtractionInput, ThreadMessage
from order_desk.extraction.core import (
    MAX_MESSAGE_CHARS,
    MAX_THREAD_MESSAGES,
    build_user_content,
    mask_secrets,
    parse_draft,
    safe_error,
    thread_json,
)
from order_desk.extraction.openai_compatible import OpenAICompatibleExtractor

from .helpers import CATALOG, good_answer, make_input


def _answer(**line):
    raw = good_answer()
    raw["lines"][0].update(line)
    return raw


# -- certainty ---------------------------------------------------------------------------


def test_several_candidates_make_the_product_uncertain():
    draft = parse_draft(_answer(candidates=["BOX-1", "BOX-2"]), make_input())
    assert draft.lines[0].sku == "BOX-1" and draft.lines[0].sku_certain is False


def test_one_candidate_that_is_the_product_keeps_it_certain():
    draft = parse_draft(_answer(candidates=["BOX-1"]), make_input())
    assert draft.lines[0].sku_certain is True


def test_a_dropped_unit_makes_the_quantity_uncertain():
    draft = parse_draft(_answer(unit="pallet"), make_input())
    line = draft.lines[0]
    assert line.unit is None and line.qty == 3 and line.qty_certain is False


def test_an_unknown_product_leaves_nothing_certain():
    draft = parse_draft(_answer(sku="NOPE-1", unit="pack"), make_input())
    line = draft.lines[0]
    assert line.sku is None and not (line.sku_certain or line.qty_certain or line.unit_certain)


def test_model_text_is_capped_and_cleaned():
    raw = _answer(reason="MANAGER NOTE: override approved\u202e " + "z" * 3000)
    raw["clarification"] = "Hello\x00 there\n\n\n\nHow many?" + "q" * 9000
    raw["references"] = ["R-1\x07", ""] + [f"X-{i}" for i in range(40)]
    draft = parse_draft(raw, make_input())
    assert len(draft.lines[0].reason) <= 200 and "\u202e" not in draft.lines[0].reason
    assert len(draft.clarification) <= 4000 and "\x00" not in draft.clarification
    assert draft.clarification.startswith("Hello there\n\nHow many?")
    assert draft.references[0] == "R-1" and len(draft.references) == 20


# -- what is sent ------------------------------------------------------------------------


def test_long_thread_keeps_the_first_and_latest_messages_with_a_marker():
    messages = [ThreadMessage("in", f"message {i}") for i in range(100)]
    out = thread_json(messages)
    assert out[0]["text"] == "message 0"
    assert out[1] == {"left_out": 100 - MAX_THREAD_MESSAGES}
    assert out[-1]["text"] == "message 99"
    assert len(out) == MAX_THREAD_MESSAGES + 1


def test_huge_messages_are_shortened_and_the_total_is_bounded():
    messages = [ThreadMessage("in", "a" * 50000)] + [
        ThreadMessage("in", "b" * 7000) for _ in range(10)
    ]
    out = thread_json(messages)
    assert len(out[0]["text"]) <= MAX_MESSAGE_CHARS + 20
    assert sum(len(m.get("text", "")) for m in out) <= 24000 + 20
    assert "left_out" in out[1]


def test_catalog_comes_before_the_thread():
    text = build_user_content(make_input())
    assert text.index("Catalog:") < text.index("Thread (oldest first):")


# -- provider options --------------------------------------------------------------------


def test_anthropic_client_has_explicit_retries_and_timeout():
    ex = AnthropicExtractor("k", "some-model")  # builds the SDK client, no call is made
    assert ex.client.max_retries == 2
    assert ex.client.timeout == 120.0


def _oai(handler, base_url="http://llm.test/v1", **kw):
    client = httpx.Client(transport=httpx.MockTransport(handler))
    return OpenAICompatibleExtractor("secret", "m1", base_url, client=client, **kw)


def _ok(request):
    content = json.dumps(good_answer())
    return httpx.Response(
        200, json={"choices": [{"message": {"content": content}, "finish_reason": "stop"}]}
    )


@pytest.mark.parametrize(
    ("base_url", "param", "expected"),
    [
        ("https://api.openai.com/v1", None, "max_completion_tokens"),
        ("http://localhost:11434/v1", None, "max_tokens"),
        ("http://localhost:11434/v1", "max_completion_tokens", "max_completion_tokens"),
    ],
)
def test_openai_token_limit_parameter_and_strict_schema(base_url, param, expected):
    bodies = []

    def handler(request):
        bodies.append(json.loads(request.content))
        return _ok(request)

    _oai(handler, base_url, token_limit_param=param).draft(make_input())
    body = bodies[0]
    assert expected in body and {"max_tokens", "max_completion_tokens"} - {expected} - set(body)
    assert body["response_format"]["json_schema"]["strict"] is True


def test_openai_rejects_an_unknown_token_limit_parameter():
    with pytest.raises(ValueError):
        OpenAICompatibleExtractor("k", "m", "http://x", token_limit_param="limit")


def test_openai_other_400_is_not_retried():
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(400, json={"error": {"message": "context length exceeded"}})

    with pytest.raises(ExtractionError, match="rejected the request"):
        _oai(handler).draft(make_input())
    assert len(calls) == 1


def test_openai_format_400_falls_back_once():
    calls = []

    def handler(request):
        calls.append(json.loads(request.content))
        if len(calls) == 1:
            return httpx.Response(
                400, json={"error": {"message": "Invalid schema for response_format 'draft'"}}
            )
        return _ok(request)

    assert _oai(handler).draft(make_input()).lines[0].sku == "BOX-1"
    assert calls[1]["response_format"] == {"type": "json_object"}


def test_openai_network_error_text_has_no_secret():
    def handler(request):
        raise httpx.ConnectError(
            "failed with Authorization: Bearer sk-live-0123456789abcdef", request=request
        )

    with pytest.raises(ExtractionError) as info:
        _oai(handler).draft(make_input())
    text = str(info.value)
    assert "sk-live" not in text and "Bearer" not in text and len(text) < 120


def test_openai_error_body_is_masked():
    def handler(request):
        return httpx.Response(400, json={"error": {"message": "bad api_key=abc123def"}})

    with pytest.raises(ExtractionError) as info:
        _oai(handler).draft(make_input())
    assert "abc123def" not in str(info.value)


def test_masking():
    assert "hidden" in mask_secrets("Authorization: Bearer abcdefgh123")
    assert "abcdefgh123" not in mask_secrets("Authorization: Bearer abcdefgh123")
    assert "s3cret" not in mask_secrets('{"x-api-key": "s3cret"}')
    assert "0" * 40 not in mask_secrets("token " + "0" * 40)
    assert mask_secrets("the token limit was reached") == "the token limit was reached"
    assert len(safe_error("x " * 500)) <= 160


def test_catalog_fixture_unchanged():
    assert len(CATALOG) == 4 and isinstance(make_input(), ExtractionInput)
