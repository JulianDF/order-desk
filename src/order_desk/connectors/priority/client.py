"""Thin httpx client for Priority's OData REST API.

Docs: https://prioritysoftware.github.io/restapi/ (authenticate, request, query, modify).

The client knows nothing about orders or products. It authenticates, sends JSON, pages
collections and turns failures into the connector errors from `connectors.base`:

- network errors, timeouts, 5xx and 429 (fair use throttle or login lock) -> ErpUnavailable
- other 4xx -> ErpRejected, carrying the ERP's own message (see `error_message` for the
  body shapes)

A failed login is never retried here. The docs describe a lock after 3 failed attempts in
10 minutes (HTTP 429 for 30 minutes), so this client makes exactly one attempt per call.
"""

import json
import re
from collections.abc import Iterator
from decimal import Decimal
from typing import Any

import httpx

from order_desk.connectors.base import ErpRejected, ErpUnavailable

# The docs cap one response at the server's MAXAPILINES constant (default 2,000 from 25.1,
# MAXFORMLINES before). A page size below that keeps every page complete.
DEFAULT_PAGE_SIZE = 500
MAX_PAGES = 10_000  # guard against a server that ignores $skip and repeats a page


class PriorityClient:
    def __init__(
        self,
        base_url: str,
        username: str = "",
        password: str = "",
        *,
        token: str = "",
        app_id: str = "",
        app_key: str = "",
        timeout: float = 30.0,
        page_size: int = DEFAULT_PAGE_SIZE,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        """`base_url` is the service root including the company segment, for example
        https://host/odata/Priority/<tabula.ini>/<company>. Authentication is Basic with
        `username` and `password`, or with a personal access token: the docs say to send
        the token as the user name and the literal password "PAT". `app_id` and `app_key`
        are the optional X-App-Id and X-App-Key licence headers.
        """
        if token:
            username, password = token, "PAT"
        headers = {"Accept": "application/json", "OData-Version": "4.0"}
        if app_id:
            headers["X-App-Id"] = app_id
        if app_key:
            headers["X-App-Key"] = app_key
        self._page_size = page_size
        self._http = httpx.Client(
            base_url=base_url.rstrip("/") + "/",
            auth=(username, password),
            headers=headers,
            timeout=timeout,
            transport=transport,
        )

    def close(self) -> None:
        self._http.close()

    # -- requests -------------------------------------------------------------------------

    def get(self, path: str, params: dict[str, str] | None = None) -> dict[str, Any]:
        return self._send("GET", path, params=params)

    def post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        return self._send("POST", path, json=body)

    def patch(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        return self._send("PATCH", path, json=body)

    def get_all(self, path: str, params: dict[str, str] | None = None) -> Iterator[dict[str, Any]]:
        """Yield every record of a collection, paging with $top and $skip.

        The docs describe $top and $skip for paging and do not describe a next link, so
        paging ends on an empty page. Callers should pass a stable $orderby.
        """
        skip = 0
        for _ in range(MAX_PAGES):
            query = dict(params or {})
            query["$top"] = str(self._page_size)
            query["$skip"] = str(skip)
            data = self.get(path, query)
            rows = data.get("value", [])
            if not rows:
                return
            yield from rows
            skip += len(rows)
        raise ErpUnavailable(f"Priority paging did not end for {path}")

    def _send(
        self, method: str, path: str, *, expect_body: bool = True, **kwargs: Any
    ) -> dict[str, Any]:
        try:
            response = self._http.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            detail = f"{exc.__class__.__name__}: {exc}"
            raise ErpUnavailable(f"Priority request failed: {detail}") from exc
        status = response.status_code
        if status >= 500 or status == 429:
            raise ErpUnavailable(f"Priority answered {status}: {error_message(response)}")
        if status >= 400:
            raise ErpRejected(f"Priority answered {status}: {error_message(response)}")
        if not expect_body:
            return {}
        try:
            # Decimals stay exact: money and quantities are read as Decimal, not float.
            data = json.loads(response.text, parse_float=Decimal)
        except ValueError as exc:
            raise ErpUnavailable("Priority answered with a body that is not JSON") from exc
        if not isinstance(data, dict):
            raise ErpUnavailable("Priority answered with an unexpected JSON shape")
        return data


def _interface_error_texts(node: Any) -> list[str]:
    """The `text` entries under any `InterfaceErrors` key of a decoded error body."""
    found: list[str] = []
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "InterfaceErrors":
                found.extend(_texts(value))
            else:
                found.extend(_interface_error_texts(value))
    elif isinstance(node, list):
        for item in node:
            found.extend(_interface_error_texts(item))
    return found


def _texts(node: Any) -> list[str]:
    if isinstance(node, dict):
        return _texts(node.get("text"))
    if isinstance(node, list):
        return [t for item in node for t in _texts(item)]
    return [str(node).strip()] if node not in (None, "") else []


def error_message(response: httpx.Response) -> str:
    """The ERP's message from an error body.

    A business-rule failure on a write answers 400 with the form's interface errors. Seen
    against a 19.x+ server: a JSON body shaped like the XML payload,
    {"FORM": {"InterfaceErrors": {"text": "..."}}}, where `text` may also be a list. Older
    servers return the XML itself (<InterfaceErrors><text>...). Other errors use the OData
    shape {"error": {"message": ...}}. The text is in the API user's language. A proxy in
    front of the server can answer with an HTML page, which is reduced to its text.
    """
    text = response.text
    try:
        data = response.json()
    except ValueError:
        data = None
    if data is not None:
        texts = _interface_error_texts(data)
        if texts:
            return " ".join(texts)
        error = data.get("error") if isinstance(data, dict) else None
        if isinstance(error, dict) and error.get("message"):
            return str(error["message"])
        if isinstance(error, str):
            return error
    found = re.findall(r"<text>(.*?)</text>", text, flags=re.S)
    if found:
        return " ".join(part.strip() for part in found)
    plain = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text)).strip()
    return plain[:300] or response.reason_phrase


def quote(value: str) -> str:
    """A string literal for $filter: single quotes, with embedded quotes doubled."""
    return "'" + value.replace("'", "''") + "'"
