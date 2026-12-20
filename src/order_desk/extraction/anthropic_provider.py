"""Extractor using the Anthropic Messages API with structured outputs.

Call shape (anthropic Python SDK, `client.messages.create`): `system`, `messages` and
`output_config={"format": {"type": "json_schema", "schema": ...}}`. The API constrains the
model's reply to the schema, and the reply is one JSON text block. This is the documented way
to get schema-conforming JSON (https://platform.claude.com/docs/en/build-with-claude/structured-outputs).
Forced `tool_choice` is not used: current models reject it with a 400.

The user turn is two text blocks: the catalog first, marked with `cache_control`
(`{"type": "ephemeral"}`, a field of `TextBlockParam` in the installed SDK), then the
customer and the thread. The system prompt and the catalog form a prefix that repeats from
call to call, so the API can serve it from its prompt cache. A prefix shorter than the
model's minimum cacheable length is simply not cached.

Every failure is raised as `ExtractionError` with a message that is safe to show a clerk.
"""

import json
from typing import Any

from .base import Draft, ExtractionError, ExtractionInput
from .core import OUTPUT_SCHEMA, SYSTEM_PROMPT, build_user_parts, parse_draft, safe_error

DEFAULT_TIMEOUT = 120.0  # seconds for one attempt
DEFAULT_MAX_RETRIES = 2  # the SDK retries connection errors, 408, 409, 429 and 5xx


def _safe(text: str, limit: int = 160) -> str:
    """Trim an API message and mask anything that looks like a key."""
    return safe_error(text, limit)


def describe_api_error(exc: Exception) -> str:
    """A short description of a failed call, without secrets or request contents."""
    import anthropic

    if isinstance(exc, anthropic.APITimeoutError):
        return "the model service did not answer in time"
    if isinstance(exc, anthropic.APIConnectionError):
        return "the model service could not be reached"
    if isinstance(exc, anthropic.AuthenticationError):
        return "the model service rejected the API key"
    if isinstance(exc, anthropic.PermissionDeniedError):
        return "the API key is not allowed to use this model"
    if isinstance(exc, anthropic.RateLimitError):
        return "the model service is rate limiting requests"
    if isinstance(exc, anthropic.NotFoundError):
        return "the model was not found; check the configured model name"
    if isinstance(exc, anthropic.BadRequestError):
        return f"the model service rejected the request ({_safe(getattr(exc, 'message', ''))})"
    status = getattr(exc, "status_code", None)
    if isinstance(status, int) and status >= 500:
        return f"the model service had an error (HTTP {status})"
    return "the model service returned an error"


class AnthropicExtractor:
    name = "anthropic"

    def __init__(
        self,
        api_key: str,
        model: str,
        base_url: str = "",
        timeout: float = DEFAULT_TIMEOUT,
        max_tokens: int = 8192,
        client: Any = None,
        max_retries: int = DEFAULT_MAX_RETRIES,
    ) -> None:
        if not model:
            raise ValueError("model is required")
        self.model = model
        self.max_tokens = max_tokens
        if client is None:
            import anthropic

            kwargs: dict[str, Any] = {
                "api_key": api_key,
                "timeout": timeout,
                "max_retries": max_retries,
            }
            if base_url:
                kwargs["base_url"] = base_url
            client = anthropic.Anthropic(**kwargs)
        self.client = client

    def _create(self, catalog: str, request: str) -> Any:
        content = [
            {"type": "text", "text": catalog, "cache_control": {"type": "ephemeral"}},
            {"type": "text", "text": request},
        ]
        return self.client.messages.create(
            model=self.model,
            max_tokens=self.max_tokens,
            system=SYSTEM_PROMPT,
            messages=[{"role": "user", "content": content}],
            output_config={"format": {"type": "json_schema", "schema": OUTPUT_SCHEMA}},
        )

    def draft(self, data: ExtractionInput) -> Draft:
        import anthropic

        try:
            response = self._create(*build_user_parts(data))
        except anthropic.APIError as exc:
            raise ExtractionError(f"Model request failed: {describe_api_error(exc)}.") from exc
        return parse_draft(self._answer(response), data)

    @staticmethod
    def _answer(response: Any) -> Any:
        stop = getattr(response, "stop_reason", None)
        if stop == "refusal":
            raise ExtractionError("the model declined the request")
        if stop == "max_tokens":
            raise ExtractionError("the model's answer was cut off")
        text = "".join(
            getattr(b, "text", "") or ""
            for b in getattr(response, "content", None) or []
            if getattr(b, "type", None) == "text"
        )
        if not text.strip():
            raise ExtractionError("the model did not return a draft")
        try:
            return json.loads(text)
        except ValueError as exc:
            raise ExtractionError("the model's answer is not valid JSON") from exc
