"""Serve `WebhookApp` over real sockets (standard library `http.server`).

Run `t6 server run` on the VPS. Two listeners: the public one on
`T6_PUBLIC_BIND` (default 127.0.0.1:8080, behind the Caddy edge) and the
tailnet one on `T6_TAILNET_BIND` (default 127.0.0.1:8081; set it to the
VPS's Tailscale address). Secrets come from the environment.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading

from t6.apps.crm_web.pages import SECURITY_HEADERS
from t6.apps.server.app import CONCERNS_EXPORT_PUSH_PATH, CRM_PATH, Request, Response, WebhookApp

MAX_BODY_BYTES = 1_000_000
CATALOG_SNAPSHOT_PATH = "/v1/drive/catalog-snapshot"
CATALOG_BODY_BYTES = 16_000_000
"""A Drive scan lists every file (100 to 250 bytes each, so 1 to 2 MB for 8,000), and preview and confirm each send it whole.
Only the tailnet listener raises the limit for that one path (#549); every other path keeps `MAX_BODY_BYTES`."""
PHOTO_ADD_PATH = "/v1/movement/photo-add"
PHOTO_BODY_BYTES = 14_500_000
"""A movement photo may be 10 MB (t6-core #669), about 14 MB once base64-encoded in the request."""
CONCERNS_EXPORT_PATH = CONCERNS_EXPORT_PUSH_PATH
CONCERNS_EXPORT_BODY_BYTES = 8_000_000
"""The Concerns sheet export (#732) is one CSV of every open Concern, pushed whole with `PUT`."""
TAILNET_BODY_LIMITS = {CATALOG_SNAPSHOT_PATH: CATALOG_BODY_BYTES, PHOTO_ADD_PATH: PHOTO_BODY_BYTES, CONCERNS_EXPORT_PATH: CONCERNS_EXPORT_BODY_BYTES}
"""The only paths the tailnet listener lets past `MAX_BODY_BYTES`."""

PUBLIC_BODY_LIMITS = {"/panel": 0, "/panel/open": 8_000, "/panel/act": 8_000, "/panel/pipeline": 0, "/panel/pipeline/open": 8_000}
"""The lists panel (#749) takes small bodies on the public listener (see `t6.apps.server.panel.PANEL_BODY_BYTES`): the page is a GET with none, the two calls carry initData."""
PUBLIC_BODY_LIMITS.update({CRM_PATH: 0, CRM_PATH + "/sign-in": 0, CRM_PATH + "/callback": 0, CRM_PATH + "/data": 8_000, CRM_PATH + "/sign-out": 8_000})

__all__ = ["PUBLIC_BODY_LIMITS", "make_server"]


def make_server(
    address: tuple[str, int],
    handle: Callable[[Request], Response],
    *,
    body_limits: Mapping[str, int] | None = None,
) -> ThreadingHTTPServer:
    """A server that passes every request to `handle`. Call `serve_forever` on it.

    A request body may be `MAX_BODY_BYTES`; `body_limits` raises that for the exact paths it names."""
    limits = dict(body_limits or {})

    class Handler(BaseHTTPRequestHandler):
        def _respond(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            if length > limits.get(self.path.split("?", 1)[0], MAX_BODY_BYTES):
                answer = Response(413)
            else:
                body = self.rfile.read(length) if length else b""
                answer = handle(Request(self.command, self.path, dict(self.headers.items()), body))
            payload = answer.raw if answer.raw is not None else json.dumps(answer.body).encode()
            self.send_response(answer.status)
            self.send_header("Content-Type", answer.content_type)
            self.send_header("Content-Length", str(len(payload)))
            for name, value in answer.headers:
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(payload)

        do_GET = do_POST = do_PUT = do_DELETE = _respond  # noqa: N815

        def end_headers(self) -> None:
            # Every answer under the CRM web app carries its headers, also the ones this class makes itself (413, 501).
            path = getattr(self, "path", "").split("?", 1)[0]
            if path == CRM_PATH or path.startswith(CRM_PATH + "/"):
                for name, value in SECURITY_HEADERS:
                    self.send_header(name, value)
            super().end_headers()

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return  # request lines can carry ids; log nothing by default

    return ThreadingHTTPServer(address, Handler)


def serve(app: WebhookApp, public: tuple[str, int], tailnet: tuple[str, int]) -> None:
    servers = [make_server(public, app.public), make_server(tailnet, app.tailnet)]
    threads = [threading.Thread(target=s.serve_forever, daemon=True) for s in servers[1:]]
    for thread in threads:
        thread.start()
    servers[0].serve_forever()
