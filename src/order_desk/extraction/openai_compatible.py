"""Extractor for any OpenAI-compatible chat completions endpoint, using plain httpx.

POSTs to `{base_url}/chat/completions` asking for a strict JSON-schema response format. If
the endpoint answers HTTP 400 with an error about the response format or the schema, the
call is repeated once with `json_object` mode and the schema stated in the prompt; any other
400 is an error, so a bad request is not paid for twice. The answer text is parsed leniently
for a JSON object.

The output token limit is sent as `max_completion_tokens` to api.openai.com, whose newer
models refuse `max_tokens`, and as `max_tokens` elsewhere, the name local and hosted
OpenAI-compatible servers accept. `token_limit_param` overrides the choice.

Every failure is raised as `ExtractionError` with a short message that is safe to show a
clerk: no key, no Authorization value and no request contents.
"""

from typing import Any
from urllib.parse import urlparse

import httpx

from .base import Draft, ExtractionError, ExtractionInput
from .core import (
    OUTPUT_SCHEMA,
    SYSTEM_PROMPT,
    _dumps,
    build_user_content,
    extract_json_object,
    parse_draft,
    safe_error,
)

DEFAULT_TIMEOUT = 120.0
DEFAULT_MAX_RETRIES = 2  # connection failures only; httpx does not retry HTTP answers
TOKEN_LIMIT_PARAMS = ("max_tokens", "max_completion_tokens")
_FORMAT_WORDS = ("response_format", "json_schema", "schema", "strict", "structured")


def default_token_limit_param(base_url: str) -> str:
    host = (urlparse(base_url).hostname or "").lower()
    return "max_completion_tokens" if host == "api.openai.com" else "max_tokens"


def _error_text(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except ValueError:
        return response.text[:500]
    error = payload.get("error") if isinstance(payload, dict) else None
    if isinstance(error, dict):
        return str(error.get("message") or error.get("code") or error)
    return str(error if error is not None else payload)[:500]


def _about_format(response: httpx.Response) -> bool:
    """Whether a 400 answer complains about the response format or the schema."""
    text = _error_text(response).lower()
    return any(word in text for word in _FORMAT_WORDS)


def _describe_status(response: httpx.Response) -> str:
    status = response.status_code
    if status == 401:
        return "the model service rejected the API key"
    if status == 403:
        return "the API key is not allowed to use this model"
    if status == 404:
        return "the model or endpoint was not found; check the model name and base URL"
    if status == 429:
        return "the model service is rate limiting requests"
    if status >= 500:
        return f"the model service had an error (HTTP {status})"
    detail = safe_error(_error_text(response))
    return f"the model service rejected the request (HTTP {status}: {detail})"


def _describe_http_error(exc: httpx.HTTPError) -> str:
    if isinstance(exc, httpx.TimeoutException):
        return "the model service did not answer in time"
    if isinstance(exc, httpx.ConnectError | httpx.NetworkError):
        return "the model service could not be reached"
    return f"the request to the model service failed ({type(exc).__name__})"


class OpenAICompatibleExtractor:
    name = "openai_compatible"

    def __init__(
        self,
        api_key: str,
        model: str,
        base_url: str,
        timeout: float = DEFAULT_TIMEOUT,
        max_tokens: int = 4096,
        client: httpx.Client | None = None,
        token_limit_param: str | None = None,
        max_retries: int = DEFAULT_MAX_RETRIES,
    ) -> None:
        if not model:
            raise ValueError("model is required")
        if not base_url:
            raise ValueError("base_url is required")
        param = token_limit_param or default_token_limit_param(base_url)
        if param not in TOKEN_LIMIT_PARAMS:
            raise ValueError(f"token_limit_param must be one of {', '.join(TOKEN_LIMIT_PARAMS)}")
        self.model = model
        self.url = base_url.rstrip("/") + "/chat/completions"
        self.api_key = api_key
        self.max_tokens = max_tokens
        self.token_limit_param = param
        self.client = client or httpx.Client(
            timeout=timeout, transport=httpx.HTTPTransport(retries=max_retries)
        )

    def _post(self, user_content: str, schema_mode: bool) -> httpx.Response:
        system = SYSTEM_PROMPT
        if schema_mode:
            # OUTPUT_SCHEMA meets strict mode: every object lists all its properties as
            # required and sets additionalProperties to false.
            response_format: dict[str, Any] = {
                "type": "json_schema",
                "json_schema": {"name": "draft", "schema": OUTPUT_SCHEMA, "strict": True},
            }
        else:
            response_format = {"type": "json_object"}
            system += "\n\nAnswer with one JSON object matching this JSON schema:\n"
            system += _dumps(OUTPUT_SCHEMA)
        body = {
            "model": self.model,
            self.token_limit_param: self.max_tokens,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user_content},
            ],
            "response_format": response_format,
        }
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        return self.client.post(self.url, json=body, headers=headers)

    def draft(self, data: ExtractionInput) -> Draft:
        content = build_user_content(data)
        try:
            response = self._post(content, schema_mode=True)
            if response.status_code == 400 and _about_format(response):
                response = self._post(content, schema_mode=False)
        except httpx.HTTPError as exc:
            raise ExtractionError(f"Model request failed: {_describe_http_error(exc)}.") from exc
        if response.status_code >= 400:
            raise ExtractionError(f"Model request failed: {_describe_status(response)}.")
        try:
            payload = response.json()
            choice = payload["choices"][0]
            message = choice["message"]
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise ExtractionError("unexpected response from the endpoint") from exc
        if message.get("refusal"):
            raise ExtractionError("the model declined the request")
        if choice.get("finish_reason") == "length":
            raise ExtractionError("the model's answer was cut off")
        return parse_draft(extract_json_object(message.get("content") or ""), data)
