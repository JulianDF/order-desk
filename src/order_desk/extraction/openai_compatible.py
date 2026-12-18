"""Extractor for any OpenAI-compatible chat completions endpoint, using plain httpx.

POSTs to `{base_url}/chat/completions` asking for a JSON-schema response format. If the
endpoint rejects that (HTTP 400), the call is repeated once with `json_object` mode and the
schema stated in the prompt. The answer text is parsed leniently for a JSON object.
"""

from typing import Any

import httpx

from .base import Draft, ExtractionError, ExtractionInput
from .core import (
    OUTPUT_SCHEMA,
    SYSTEM_PROMPT,
    _dumps,
    build_user_content,
    extract_json_object,
    parse_draft,
)


class OpenAICompatibleExtractor:
    name = "openai_compatible"

    def __init__(
        self,
        api_key: str,
        model: str,
        base_url: str,
        timeout: float = 60.0,
        max_tokens: int = 4096,
        client: httpx.Client | None = None,
    ) -> None:
        if not model:
            raise ValueError("model is required")
        if not base_url:
            raise ValueError("base_url is required")
        self.model = model
        self.url = base_url.rstrip("/") + "/chat/completions"
        self.api_key = api_key
        self.max_tokens = max_tokens
        self.client = client or httpx.Client(timeout=timeout)

    def _post(self, user_content: str, schema_mode: bool) -> httpx.Response:
        system = SYSTEM_PROMPT
        if schema_mode:
            response_format: dict[str, Any] = {
                "type": "json_schema",
                "json_schema": {"name": "draft", "schema": OUTPUT_SCHEMA},
            }
        else:
            response_format = {"type": "json_object"}
            system += "\n\nAnswer with one JSON object matching this JSON schema:\n"
            system += _dumps(OUTPUT_SCHEMA)
        body = {
            "model": self.model,
            "max_tokens": self.max_tokens,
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
            if response.status_code == 400:
                response = self._post(content, schema_mode=False)
        except httpx.HTTPError as exc:
            raise ExtractionError(f"request failed: {exc}") from exc
        if response.status_code >= 400:
            raise ExtractionError(f"the endpoint returned HTTP {response.status_code}")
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
