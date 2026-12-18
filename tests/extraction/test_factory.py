import pytest

from order_desk.extraction.anthropic_provider import AnthropicExtractor
from order_desk.extraction.factory import make_extractor
from order_desk.extraction.openai_compatible import OpenAICompatibleExtractor


def test_makes_anthropic():
    ex = make_extractor("anthropic", "some-model", "key")
    assert isinstance(ex, AnthropicExtractor) and ex.name == "anthropic"


def test_makes_openai_compatible():
    ex = make_extractor("openai_compatible", "m", "key", "http://llm.test/v1")
    assert isinstance(ex, OpenAICompatibleExtractor)


@pytest.mark.parametrize(
    "args, text",
    [
        (("nope", "m", "k"), "unknown LLM provider"),
        (("", "m", "k"), "unknown LLM provider"),
        (("anthropic", "", "k"), "model"),
        (("anthropic", "m", ""), "API key"),
        (("openai_compatible", "m", "k"), "base URL"),
    ],
)
def test_factory_errors(args, text):
    with pytest.raises(ValueError, match=text):
        make_extractor(*args)


def test_openai_compatible_allows_an_empty_key_for_local_endpoints():
    ex = make_extractor("openai_compatible", "m", "", "http://localhost:11434/v1")
    assert isinstance(ex, OpenAICompatibleExtractor)
