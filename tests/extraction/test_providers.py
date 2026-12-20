import json
from types import SimpleNamespace

import anthropic
import httpx
import httpx2
import pytest

from order_desk.extraction.anthropic_provider import AnthropicExtractor
from order_desk.extraction.base import ExtractionError
from order_desk.extraction.openai_compatible import OpenAICompatibleExtractor

from .helpers import good_answer, make_input

# ---- Anthropic ------------------------------------------------------------------------

# Shape of a real structured-output reply (stop_reason "end_turn", one text block of JSON).
RECORDED_TEXT = (
    '{"subject":"Order: 2 packs small boxes and tape","references":[],'
    '"clarification":"How many rolls of packing tape would you like?","lines":['
    '{"source":"2 packs of the small boxes","sku":"BOX-1","candidates":[],"qty":2,'
    '"unit":"pack","sku_certain":true,"qty_certain":true,"unit_certain":true,'
    '"for_line":null,"reason":""},'
    '{"source":"some tape to go with them","sku":"TAPE-1","candidates":[],"qty":null,'
    '"unit":null,"sku_certain":true,"qty_certain":false,"unit_certain":false,'
    '"for_line":0,"reason":"No quantity given."}]}'
)


def text_response(text, stop="end_turn"):
    return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)], stop_reason=stop)


def json_response(payload, stop="end_turn"):
    return text_response(json.dumps(payload), stop)


class FakeMessages:
    def __init__(self, *results):
        self.results = list(results)
        self.calls = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


def anth(*results):
    messages = FakeMessages(*results)
    client = SimpleNamespace(messages=messages)
    return AnthropicExtractor("k", "some-model", client=client), messages


def status_error(cls, status, message):
    request = httpx2.Request("POST", "http://test/v1/messages")
    response = httpx2.Response(status, request=request, json={"error": {"message": message}})
    return cls(message, response=response, body=None)


def test_anthropic_request_uses_structured_output_not_forced_tool():
    ex, messages = anth(json_response(good_answer()))
    draft = ex.draft(make_input())
    assert draft.lines[0].sku == "BOX-1"
    call = messages.calls[0]
    assert call["model"] == "some-model"
    fmt = call["output_config"]["format"]
    assert fmt["type"] == "json_schema" and fmt["schema"]["required"]
    assert fmt["schema"]["additionalProperties"] is False
    assert "tools" not in call and "tool_choice" not in call
    assert call["max_tokens"] >= 4096
    catalog, request = call["messages"][0]["content"]
    # The catalog comes first and is marked for prompt caching; the request follows.
    assert catalog["text"].startswith("Catalog:") and catalog["cache_control"] == {
        "type": "ephemeral"
    }
    assert "cache_control" not in request and "Thread" in request["text"]
    for block in (catalog, request):
        low = block["text"].lower()
        assert "price" not in low and "stock" not in low


def test_anthropic_recorded_reply_shape():
    ex, _ = anth(text_response(RECORDED_TEXT))
    draft = ex.draft(make_input("2 packs of the small boxes and some tape to go with them"))
    assert [x.sku for x in draft.lines] == ["BOX-1", "TAPE-1"]
    tape = draft.lines[1]
    assert tape.for_line == 0 and tape.qty is None and not tape.qty_certain
    assert draft.clarification.startswith("How many rolls")


def test_anthropic_requires_model():
    with pytest.raises(ValueError):
        AnthropicExtractor("k", "", client=object())


def test_anthropic_bad_request_is_extraction_error_without_retry():
    ex, messages = anth(status_error(anthropic.BadRequestError, 400, "model not found"))
    with pytest.raises(ExtractionError, match="rejected the request"):
        ex.draft(make_input())
    assert len(messages.calls) == 1


@pytest.mark.parametrize(
    "error, text",
    [
        (status_error(anthropic.AuthenticationError, 401, "invalid x-api-key"), "API key"),
        (status_error(anthropic.PermissionDeniedError, 403, "no"), "not allowed"),
        (status_error(anthropic.NotFoundError, 404, "model: x"), "model name"),
        (status_error(anthropic.RateLimitError, 429, "slow down"), "rate limiting"),
        (status_error(anthropic.InternalServerError, 500, "boom"), "HTTP 500"),
        (anthropic.APITimeoutError(request=httpx2.Request("POST", "http://t")), "in time"),
        (anthropic.APIConnectionError(request=httpx2.Request("POST", "http://t")), "reached"),
    ],
)
def test_anthropic_api_errors_become_clerk_safe_messages(error, text):
    ex, _ = anth(error)
    with pytest.raises(ExtractionError, match=text) as info:
        ex.draft(make_input())
    assert "x-api-key" not in str(info.value) and "http://" not in str(info.value)


def test_anthropic_bad_request_message_hides_key_like_text():
    err = status_error(anthropic.BadRequestError, 400, "bad value sk-ant-api03-abcdefghijklmnop")
    ex, _ = anth(err)
    with pytest.raises(ExtractionError) as info:
        ex.draft(make_input())
    assert "sk-ant" not in str(info.value)


@pytest.mark.parametrize(
    "response",
    [
        SimpleNamespace(content=[], stop_reason="end_turn"),
        SimpleNamespace(content=[SimpleNamespace(type="thinking")], stop_reason="end_turn"),
        text_response("   "),
        text_response("not json at all"),
        text_response("[1, 2]"),
        text_response(json.dumps({"nonsense": True})),
        SimpleNamespace(content=[], stop_reason="refusal"),
        json_response(good_answer(), stop="max_tokens"),
        text_response('{"lines": [', stop="max_tokens"),
    ],
)
def test_anthropic_unusable_responses(response):
    ex, _ = anth(response)
    with pytest.raises(ExtractionError):
        ex.draft(make_input())


def test_anthropic_text_after_thinking_block_is_used():
    blocks = [SimpleNamespace(type="thinking", thinking=""), *text_response(RECORDED_TEXT).content]
    ex, _ = anth(SimpleNamespace(content=blocks, stop_reason="end_turn"))
    assert ex.draft(make_input()).lines[0].sku == "BOX-1"


# ---- OpenAI-compatible ----------------------------------------------------------------


def chat(content, finish="stop", **message):
    return {
        "choices": [
            {
                "message": {"role": "assistant", "content": content, **message},
                "finish_reason": finish,
            }
        ]
    }


def oai(handler):
    client = httpx.Client(transport=httpx.MockTransport(handler))
    return OpenAICompatibleExtractor("secret", "m1", "http://llm.test/v1/", client=client)


def test_openai_request_shape_and_result():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json=chat(json.dumps(good_answer())))

    draft = oai(handler).draft(make_input())
    assert draft.lines[0].unit == "pack"
    req = seen[0]
    assert str(req.url) == "http://llm.test/v1/chat/completions"
    assert req.headers["authorization"] == "Bearer secret"
    body = json.loads(req.content)
    assert body["model"] == "m1"
    assert body["response_format"]["type"] == "json_schema"
    assert body["response_format"]["json_schema"]["schema"]["required"]
    assert "price" not in body["messages"][1]["content"].lower()


def test_openai_text_with_fence_is_parsed():
    text = "Here you go:\n```json\n" + json.dumps(good_answer()) + "\n```"
    ex = oai(lambda r: httpx.Response(200, json=chat(text)))
    assert ex.draft(make_input()).lines[0].sku == "BOX-1"


def test_openai_falls_back_to_json_object_on_400():
    bodies = []

    def handler(request):
        bodies.append(json.loads(request.content))
        if len(bodies) == 1:
            return httpx.Response(400, json={"error": "response_format unsupported"})
        return httpx.Response(200, json=chat(json.dumps(good_answer())))

    assert oai(handler).draft(make_input()).lines[0].sku == "BOX-1"
    assert bodies[1]["response_format"] == {"type": "json_object"}
    assert "JSON schema" in bodies[1]["messages"][0]["content"]


@pytest.mark.parametrize(
    "handler",
    [
        lambda r: httpx.Response(500, text="oops"),
        lambda r: httpx.Response(401, json={"error": "bad key"}),
        lambda r: httpx.Response(200, text="<html>"),
        lambda r: httpx.Response(200, json={"choices": []}),
        lambda r: httpx.Response(200, json=chat(None)),
        lambda r: httpx.Response(200, json=chat("")),
        lambda r: httpx.Response(200, json=chat("I cannot help")),
        lambda r: httpx.Response(200, json=chat("", refusal="no")),
        lambda r: httpx.Response(200, json=chat(json.dumps(good_answer()), finish="length")),
        lambda r: httpx.Response(200, json=chat('{"lines": 3}')),
    ],
)
def test_openai_failures(handler):
    with pytest.raises(ExtractionError):
        oai(handler).draft(make_input())


def test_openai_network_error():
    def handler(request):
        raise httpx.ConnectError("down", request=request)

    with pytest.raises(ExtractionError):
        oai(handler).draft(make_input())


def test_openai_requires_model_and_base_url():
    with pytest.raises(ValueError):
        OpenAICompatibleExtractor("k", "", "http://x")
    with pytest.raises(ValueError):
        OpenAICompatibleExtractor("k", "m", "")
