"""Frame.io V4 over HTTPS, for the Frame.io worker only. Standard library only.

`FrameioApi.get`, `.pages` and `.post` send the worker's access token. A 401 gets one
token refresh and one more try; a second 401 is `SignInRequired`. A 429 waits
and tries again (Frame.io allows 100 calls a minute on most routes).
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
import json
import re
import time
from typing import Any, Protocol
import urllib.error
import urllib.parse
import urllib.request

from t6.integrations.frameio.tokens import USER_AGENT
from t6.integrations.frameio.worker import SignInRequired

BASE_URL = "https://api.frame.io"
PAGE_SIZE = 100
RATE_LIMIT_TRIES = 5
RATE_LIMIT_WAIT_SECONDS = 15.0
ERROR_SUMMARY_LENGTH = 300
REQUEST_ID_HEADERS = ("x-request-id", "x-frameio-request-id", "x-amzn-requestid", "x-amz-cf-id")
SECRET_LIKE = re.compile(r"(?i)\b(bearer|basic)\s+\S+|\beyJ[\w-]+\.[\w-]+(\.[\w-]*)?|\b[\w-]{32,}\b")

Fetch = Callable[[str, Mapping[str, str]], tuple[int, Mapping[str, str], dict[str, Any]]]
"""GETs a URL with headers. Returns the status, the response headers and the JSON object answered."""


Send = Callable[[str, Mapping[str, str], dict[str, Any]], tuple[int, Mapping[str, str], dict[str, Any]]]
"""POSTs a JSON object to a URL with headers. Returns the status, the response headers and the JSON object answered."""


class AccessTokens(Protocol):
    def access_token(self) -> str: ...

    def refresh(self) -> None: ...


class FrameioError(Exception):
    """Frame.io answered something other than the data asked for."""

    def __init__(self, status: int, path: str, detail: str = "") -> None:
        super().__init__(f"Frame.io answered {status} for {path}" + (f": {detail}" if detail else ""))
        self.status = status


def error_summary(headers: Mapping[str, str], body: Mapping[str, Any]) -> str:
    """The error code, title and detail Frame.io gave, and its request id, cut short.

    Never the request headers, never comment text, never anything that looks like a token.
    """
    parts: list[str] = []
    errors = body.get("errors")
    entries: list[Mapping[str, Any]] = [item for item in errors if isinstance(item, dict)] if isinstance(errors, list) else [body]
    for entry in entries[:3]:
        for key in ("code", "title", "detail", "message", "error"):
            value = entry.get(key)
            if isinstance(value, (str, int)) and str(value):
                parts.append(f"{key}={value}")
    text = SECRET_LIKE.sub("[redacted]", "; ".join(parts))[:ERROR_SUMMARY_LENGTH]
    lowered = {name.lower(): value for name, value in headers.items()}
    for name in REQUEST_ID_HEADERS:
        if lowered.get(name):
            text += f" (request id {SECRET_LIKE.sub('[redacted]', lowered[name])[:80]})"
            break
    return text.strip()


def http_fetch(url: str, headers: Mapping[str, str]) -> tuple[int, Mapping[str, str], dict[str, Any]]:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, **headers}, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=30.0) as response:
            status, answered, raw = response.status, dict(response.headers), response.read()
    except urllib.error.HTTPError as error:
        status, answered, raw = error.code, dict(error.headers), error.read()
    try:
        body = json.loads(raw or b"{}")
    except ValueError:
        body = {}
    return status, answered, body if isinstance(body, dict) else {}


def http_send(url: str, headers: Mapping[str, str], body: dict[str, Any]) -> tuple[int, Mapping[str, str], dict[str, Any]]:
    request = urllib.request.Request(
        url, data=json.dumps(body).encode(), headers={"User-Agent": USER_AGENT, "Content-Type": "application/json", **headers}, method="POST"
    )
    try:
        with urllib.request.urlopen(request, timeout=30.0) as response:
            status, answered, raw = response.status, dict(response.headers), response.read()
    except urllib.error.HTTPError as error:
        status, answered, raw = error.code, dict(error.headers), error.read()
    try:
        parsed = json.loads(raw or b"{}")
    except ValueError:
        parsed = {}
    return status, answered, parsed if isinstance(parsed, dict) else {}


class FrameioApi:
    def __init__(
        self,
        tokens: AccessTokens,
        fetch: Fetch | None = None,
        sleep: Callable[[float], None] = time.sleep,
        send: Send | None = None,
    ) -> None:
        self._tokens = tokens
        self._fetch = fetch or http_fetch
        self._sleep = sleep
        self._send = send or http_send

    def get(self, path: str, params: Mapping[str, str | int] | None = None) -> dict[str, Any]:
        """The JSON object at `path` (a path that starts with `/v4/`, with or without its own query)."""
        if params:
            path += ("&" if "?" in path else "?") + urllib.parse.urlencode(params)
        refreshed = False
        waits = 0
        while True:
            headers = {"Authorization": f"Bearer {self._tokens.access_token()}", "Accept": "application/json"}
            status, answered, body = self._fetch(BASE_URL + path, headers)
            if status == 200:
                return body
            shown = path.split("?")[0]
            if status == 401:
                if refreshed:
                    raise SignInRequired("Frame.io refused a fresh token")
                self._tokens.refresh()
                refreshed = True
            elif status == 429 and waits < RATE_LIMIT_TRIES:
                waits += 1
                self._sleep(_retry_after(answered))
            else:
                raise FrameioError(status, shown, error_summary(answered, body))

    def post(self, path: str, data: Mapping[str, Any]) -> dict[str, Any]:
        """Create something: POST `{"data": data}` to `path` and return the JSON object answered (a 200 or 201).

        The same 401 and 429 rules as `get`. A POST that failed in any other way is raised and never sent again
        here: whoever asks again must look first (see `CreateProjectFolders`).
        """
        refreshed = False
        waits = 0
        while True:
            headers = {"Authorization": f"Bearer {self._tokens.access_token()}", "Accept": "application/json"}
            status, answered, body = self._send(BASE_URL + path, headers, {"data": dict(data)})
            if status in (200, 201):
                return body
            if status == 401:
                if refreshed:
                    raise SignInRequired("Frame.io refused a fresh token")
                self._tokens.refresh()
                refreshed = True
            elif status == 429 and waits < RATE_LIMIT_TRIES:
                waits += 1
                self._sleep(_retry_after(answered))
            else:
                raise FrameioError(status, path, error_summary(answered, body))

    def pages(self, path: str, params: Mapping[str, str | int] | None = None) -> Iterator[dict[str, Any]]:
        """Every item of a paged list, following `links.next` to the end."""
        seen: set[str] = set()
        body = self.get(path, {"page_size": PAGE_SIZE, **(params or {})})
        while True:
            for item in body.get("data") or ():
                if isinstance(item, dict):
                    yield item
            links = body.get("links")
            following = links.get("next") if isinstance(links, dict) else None
            if not isinstance(following, str) or not following.startswith("/") or following in seen:
                return
            seen.add(following)
            body = self.get(following)


def _retry_after(headers: Mapping[str, str]) -> float:
    for name, value in headers.items():
        if name.lower() == "retry-after":
            try:
                return min(max(float(value), 1.0), 60.0)
            except ValueError:
                break
    return RATE_LIMIT_WAIT_SECONDS
