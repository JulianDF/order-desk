"""Choose an extractor from settings."""

from .base import Extractor

PROVIDERS = ("anthropic", "openai_compatible")


def make_extractor(
    provider: str, model: str, api_key: str, base_url: str = "", *, token_limit_param: str = ""
) -> Extractor:
    """Build the extractor for `provider`. Raises ValueError with a clear message."""
    provider = (provider or "").strip().lower()
    if provider not in PROVIDERS:
        raise ValueError(
            f"unknown LLM provider {provider!r}; choose one of: {', '.join(PROVIDERS)}"
        )
    if not model:
        raise ValueError("LLM model is not set")
    if not api_key and provider == "anthropic":
        raise ValueError("LLM API key is not set")  # local OpenAI-compatible servers may need none
    if provider == "anthropic":
        from .anthropic_provider import AnthropicExtractor

        return AnthropicExtractor(api_key=api_key, model=model, base_url=base_url)
    if not base_url:
        raise ValueError("LLM base URL is required for the openai_compatible provider")
    from .openai_compatible import OpenAICompatibleExtractor

    return OpenAICompatibleExtractor(
        api_key=api_key,
        model=model,
        base_url=base_url,
        token_limit_param=token_limit_param or None,
    )
