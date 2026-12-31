"""The webhook server's request handling, with no sockets (see `t6.apps.server.http`).

Two listeners, two entry points:

- `WebhookApp.public(request)` is the internet-facing path. It serves only
  `/webhook` and `/webhook/*` (Frame.io and Notion) and `GET /frameio/callback`
  (the Frame.io sign-in redirect). Everything else is 404, so the tap and queue
  routes are not reachable from the internet.
- `WebhookApp.tailnet(request)` is for tailnet peers only. It serves the tap
  endpoint (`POST /tap`, the gateway), the queue routes (`/queue/*`, workers
  and callers), the Project registry routes (`/registry/*`) and
  `POST /review/timers` (the Frame.io worker).

The server only answers requests. It never connects to a worker.

Payload shapes below follow the provider documentation as summarised in
t6-core#13 and are NOT yet checked against live deliveries:
Frame.io `{"type": "comment.created", "resource": {"id": ...}, "project": {"id": ...}, "account": {"id": ...}}`
and Notion `{"id", "timestamp", "type": "page.properties_updated",
"entity": {"id", "type": "page"}, "data": {"updated_properties": [...]}}`.
Notion's `page.created`, `page.deleted` and `page.undeleted` have the same
envelope (Notion webhook event reference, read 2026-11-10).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import hmac
import json
import logging
import os
import secrets
import time
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import parse_qs, urlsplit

from t6.domain.events import (
    EventSource,
    FrameioCommentCreated,
    Job,
    JobKind,
    JsonValue,
)
from t6.domain.studio_people import operator_ids
from t6.integrations.frameio.hold import HeldActivity
from t6.studios import asks
from t6.apps.ops.operator import PREFIX as OPERATOR_PREFIX
from t6.apps.ops.operator import Card, OperatorService, TapResult
from t6.projects.registry import (
    AuditEntry,
    Changed,
    ChangeOutcome,
    CodeHeld,
    KeyReused,
    NotFound,
    PageAlreadyBound,
    ProjectRegistry,
    Registered,
    RegisteredProject,
    RegistryError,
    RegistryUnavailable,
    ReviewItem,
    RevisionConflict,
    Rotation,
    Shown,
)
from t6.projects.registry.sqlite import SqliteProjectRegistry
from t6.apps.server.routes import Route
from t6.apps.server.queue import DIAGNOSTIC_QUEUE, FRAMEIO_QUEUE, MAIN_QUEUE, JobQueue, Submitted
from t6.apps.server.signatures import WebhookRejected, verify_frameio, verify_notion, verify_sheet
from t6.verbs import VERBS, Done, Outcome, Refused

LOG = logging.getLogger(__name__)

REVIEW_QUIET_SECONDS = 15 * 60.0
REVIEW_LOOP_ALLOWANCE_SECONDS = 8 * 60.0
"""Added to the clip time left after a comment: the time to watch the clip through once more."""
DEFAULT_LEASE_SECONDS = 60.0
MAX_SIGN_IN_PARAM_CHARS = 4096

NOTION_PAGE_EVENTS = frozenset({"page.properties_updated", "page.created", "page.deleted", "page.undeleted"})
"""Notion events that queue a `notion.page_changed` job. The event only says a
page changed; the worker reads the page's current state."""

CONCERNS_EXPORT_PUSH_PATH = "/concerns/export"
"""Tailnet: the API pushes the Concerns export here (bearer secret)."""
CONCERNS_EXPORT_READ_PATH = "/concerns/export.csv"
"""Public, in edge mode: serves the export to the read token. Everything else about it is 404."""

__all__ = ["Grant", "Request", "Response", "ServerConfig", "WebhookApp"]


def _is_read_verb(noun: str, verb: str) -> bool:
    """Whether the catalogue marks this verb read only; a name it does not list (an admin route) is not."""
    return any(entry.read_only for entry in VERBS if (entry.noun, entry.verb) == (noun, verb))


PANEL_PATH = "/panel"
"""The lists panel (spec #739, #749) and its two calls, `/panel/open` and `/panel/act`, are served on the public listener once `mount_panel` is called."""
CRM_PATH = "/crm"
"""The CRM web app (spec #978) and everything under it, served on the public listener once `mount_crm_web` is called."""


def is_crm_path(target: str) -> bool:
    """Whether a request target, as received, is the CRM web app's to answer."""
    path = urlsplit(target).path
    return path == CRM_PATH or path.startswith(CRM_PATH + "/")


@dataclass(frozen=True, slots=True)
class Request:
    method: str
    path: str
    """Path and optional query string, as received."""
    headers: Mapping[str, str] = field(default_factory=dict)
    body: bytes = b""

    def headers_lower(self) -> dict[str, str]:
        return {key.lower(): value for key, value in self.headers.items()}

    def header(self, name: str) -> str:
        return self.headers_lower().get(name, "")


@dataclass(frozen=True, slots=True)
class Response:
    status: int
    body: Mapping[str, JsonValue] = field(default_factory=dict)
    raw: bytes | None = None
    """Bytes to send as they are, with `content_type`, instead of the JSON `body`."""
    content_type: str = "application/json"
    headers: tuple[tuple[str, str], ...] = ()
    """Further headers, such as `Location` and `Set-Cookie`."""


@dataclass(frozen=True, slots=True)
class Grant:
    """What one bearer secret may do on the queue and registry routes."""

    secret: str
    claim: frozenset[str] = frozenset()
    """Queues this holder may claim from, ack and fail."""
    submit: frozenset[str] = frozenset()
    """Queues this holder may submit to and read results from."""
    registry_read: bool = False
    registry_write: bool = False
    registry_sync: bool = False
    """May report Notion sync results and page observations. Changes no Project."""
    operator: bool = False
    """May offer operator cards and deliver them (read a card, record that it was sent)."""
    review_timer: bool = False
    """May start review timers (`POST /review/timers`). Only the Frame.io worker needs it."""
    actor: str = ""
    """Who this holder is in the registry's audit history."""


@dataclass(frozen=True, slots=True)
class ServerConfig:
    """Secrets, from the environment. An empty secret turns that route off (503)."""

    edge_routes: tuple[Route, ...] | None = None
    frameio_webhook_secret: str = ""
    notion_webhook_token: str = ""
    tap_secret: str = ""
    grants: tuple[Grant, ...] = ()
    review_quiet_seconds: float = REVIEW_QUIET_SECONDS
    review_loop_allowance_seconds: float = REVIEW_LOOP_ALLOWANCE_SECONDS
    operator_ids: tuple[int, ...] = ()
    """Telegram user IDs allowed to tap operator cards. The first one receives the cards."""
    operator_ttl_seconds: float = 7 * 24 * 3600.0
    concerns_export_push_secret: str = ""
    """The bearer secret of the tailnet push of the Concerns export (`PUT /concerns/export`). Empty turns the push off (503)."""
    concerns_export_read_token: str = ""
    """The token the public `GET /concerns/export.csv` needs in `X-T6-Read-Token`. Empty turns the read off (404)."""
    concerns_export_file: str = "t6-concerns-export.csv"
    """Where the latest export is stored; in the server's data volume."""

    @classmethod
    def from_env(cls, environ: Mapping[str, str]) -> ServerConfig:
        diagnostic_secret = environ.get("T6_DIAGNOSTIC_SECRET")
        other_secrets = ("T6_WORKER_SECRET", "T6_FRAMEIO_WORKER_SECRET", "T6_FRAMEIO_CALLER_SECRET", "T6_REGISTRY_SECRET", "T6_REGISTRY_READ_SECRET", "T6_TAP_SECRET", "T6_FRAMEIO_WEBHOOK_SECRET", "T6_NOTION_WEBHOOK_TOKEN")
        if diagnostic_secret and any(environ.get(name) == diagnostic_secret for name in other_secrets):
            raise ValueError("T6_DIAGNOSTIC_SECRET must be distinct from other secrets")
        main, frameio = frozenset({MAIN_QUEUE}), frozenset({FRAMEIO_QUEUE})
        grants: list[Grant] = []
        if environ.get("T6_WORKER_SECRET"):
            grants.append(
                Grant(
                    environ["T6_WORKER_SECRET"],
                    claim=main,
                    submit=main | frameio,
                    registry_read=True,
                    registry_sync=True,
                    operator=True,
                    actor="main-worker",
                )
            )
        if environ.get("T6_FRAMEIO_WORKER_SECRET"):
            grants.append(Grant(environ["T6_FRAMEIO_WORKER_SECRET"], claim=frameio, review_timer=True))
        if environ.get("T6_FRAMEIO_CALLER_SECRET"):
            grants.append(Grant(environ["T6_FRAMEIO_CALLER_SECRET"], submit=frameio))
        if environ.get("T6_DIAGNOSTIC_SECRET"):
            diagnostic = frozenset({DIAGNOSTIC_QUEUE})
            grants.append(Grant(environ["T6_DIAGNOSTIC_SECRET"], claim=diagnostic, submit=diagnostic))
        if environ.get("T6_REGISTRY_SECRET"):
            grants.append(
                Grant(environ["T6_REGISTRY_SECRET"], registry_read=True, registry_write=True, actor="registry-writer")
            )
        if environ.get("T6_REGISTRY_READ_SECRET"):
            grants.append(Grant(environ["T6_REGISTRY_READ_SECRET"], registry_read=True, actor="registry-reader"))
        return cls(
            frameio_webhook_secret=environ.get("T6_FRAMEIO_WEBHOOK_SECRET", ""),
            notion_webhook_token=environ.get("T6_NOTION_WEBHOOK_TOKEN", ""),
            tap_secret=environ.get("T6_TAP_SECRET", ""),
            grants=tuple(grants),
            operator_ids=operator_ids(environ),
            operator_ttl_seconds=float(environ.get("T6_OPERATOR_TTL_SECONDS") or 7 * 24 * 3600.0),
            concerns_export_push_secret=environ.get("T6_CONCERNS_EXPORT_PUSH_SECRET", ""),
            concerns_export_read_token=environ.get("T6_CONCERNS_EXPORT_READ_TOKEN", ""),
            concerns_export_file=environ.get("T6_CONCERNS_EXPORT_FILE") or "t6-concerns-export.csv",
            review_quiet_seconds=_positive_seconds(environ, "T6_REVIEW_QUIET_SECONDS", REVIEW_QUIET_SECONDS),
            review_loop_allowance_seconds=_positive_seconds(
                environ, "T6_REVIEW_LOOP_ALLOWANCE_SECONDS", REVIEW_LOOP_ALLOWANCE_SECONDS
            ),
        )


def _positive_seconds(environ: Mapping[str, str], name: str, default: float) -> float:
    """A positive number of seconds from the environment, or `default` when it is unset or empty."""
    raw = environ.get(name)
    if not raw or not raw.strip():
        return default
    try:
        seconds = float(raw)
    except ValueError:
        raise ValueError(f"{name} must be a number of seconds, got {raw!r}") from None
    if not seconds > 0 or seconds == float("inf"):
        raise ValueError(f"{name} must be a positive number of seconds, got {raw!r}")
    return seconds


def _same(a: str, b: str) -> bool:
    return bool(a) and hmac.compare_digest(a.encode(), b.encode())


def _bearer(request: Request) -> str:
    value = request.header("authorization")
    return value[7:] if value.lower().startswith("bearer ") else ""


class Submitter(Protocol):
    """Where a job goes: the queue file, or the internal job table in the t6 database."""

    def submit(
        self, queue: str, kind: str, dedupe_key: str, payload: Mapping[str, JsonValue] | None = None, run_at: float | None = None
    ) -> Submitted: ...


class WebhookApp:
    def __init__(
        self,
        queue: JobQueue,
        config: ServerConfig,
        clock: Callable[[], float] = time.time,
        on_notion_verification: Callable[[str], None] = lambda token: None,
        registry: ProjectRegistry | None = None,
        operator: OperatorService | None = None,
        inside: Submitter | None = None,
        bills_on: bool = False,
    ) -> None:
        """`inside` takes the `main` jobs this server starts itself (the four sync kinds, card delivery, taps and reconcile).

        The full-mode server passes the internal job table in the t6 database (ADR 0006), which the main
        worker polls. Without it those jobs go to `queue`, as in a one-server setup that has no t6 database.
        Outside events (webhooks) and the Frame.io jobs always go to `queue`.
        """
        self._registry = registry
        self._bills_on = bills_on  # whether a move or a Stage edit makes bills (#991)
        self._operator = operator
        self._queue = queue
        self._inside: Submitter = inside if inside is not None else queue
        self._config = config
        self._clock = clock
        self._on_notion_verification = on_notion_verification
        self._panel: Callable[[Request], Response] | None = None
        self._crm_web: Callable[[Request], Response] | None = None
        self._dispatch_sync()  # jobs for changes accepted before a restart
        self._redeliver_cards()
        self.release_held_activity()  # Frame.io activity whose project was linked before a restart
        self.close_linked_frameio_cards()

    # -- public listener --------------------------------------------------------

    def mount_panel(self, handler: Callable[[Request], Response]) -> None:
        """Serve `PANEL_PATH` and everything under it on the public listener with `handler`."""
        self._panel = handler

    def mount_crm_web(self, handler: Callable[[Request], Response]) -> None:
        """Serve `CRM_PATH` and everything under it on the public listener with `handler`."""
        self._crm_web = handler

    def public(self, request: Request) -> Response:
        path = urlsplit(request.path).path
        if self._crm_web is not None and is_crm_path(request.path):
            return self._crm_web(request)
        if self._panel is not None and (path == PANEL_PATH or path.startswith(PANEL_PATH + "/")):
            return self._panel(request)
        if self._config.edge_routes is not None:
            if path == "/health":
                return Response(200) if request.method == "GET" else Response(405)
            if path == "/frameio/callback":
                return self._frameio_callback(request)
            if path == CONCERNS_EXPORT_READ_PATH:
                return self._concerns_export_read(request)
            route = next((r for r in self._config.edge_routes if r.path == path), None)
            return self._edge_webhook(request, route) if route else Response(404)
        if path == "/frameio/callback":
            return self._frameio_callback(request)
        if path != "/webhook" and not path.startswith("/webhook/"):
            return Response(404)
        if request.method != "POST":
            return Response(405)
        try:
            if request.header("x-frameio-signature"):
                return self._frameio(request)
            if request.header("x-notion-signature") or b"verification_token" in request.body:
                return self._notion(request)
        except WebhookRejected as rejection:
            return Response(401, {"error": rejection.reason})
        return Response(401, {"error": "unknown sender"})

    def _edge_webhook(self, request: Request, route: Route) -> Response:
        if request.method != "POST":
            return Response(405)
        headers = request.headers_lower()
        body = _json_object(request.body)
        if route.verifier == "notion" and not route.secret and body and isinstance(body.get("verification_token"), str) and body["verification_token"]:
            self._on_notion_verification(str(body["verification_token"]))
            return Response(200)
        try:
            # These two routes have dedicated handlers that verify the signature themselves.
            if route.verifier == "frameio_v0" and route.queue == "frameio" and route.job_kind == JobKind.FRAMEIO_RESOLVE_COMMENT.value:
                return self._frameio(request, route.secret)
            if route.verifier == "notion" and route.queue == "main" and route.job_kind == JobKind.NOTION_PAGE_CHANGED.value:
                return self._notion(request, route.secret, handshake=False)
            if route.verifier == "frameio_v0":
                verify_frameio(route.secret, headers, request.body, self._clock())
            elif route.verifier == "sheets_hmac":
                verify_sheet(route.secret, headers, request.body, self._clock())
            elif route.verifier == "notion":
                if not route.secret:
                    return Response(503, {"error": "notion webhook token not configured"})
                verify_notion(route.secret, headers, request.body, self._clock())
            elif not _same(route.secret, headers.get("x-goog-channel-token", "")):
                raise WebhookRejected("bad channel token")
        except WebhookRejected as rejection:
            return Response(401, {"error": rejection.reason})
        if route.verifier != "google_channel" and body is None:
            return Response(400, {"error": "body is not a JSON object"})
        payload: dict[str, JsonValue]
        if route.verifier == "google_channel":
            channel, number = headers.get("x-goog-channel-id", ""), headers.get("x-goog-message-number", "")
            if not channel or not number:
                return Response(400, {"error": "missing channel id or message number"})
            metadata: dict[str, JsonValue] = {key: value for key, value in headers.items() if key.startswith("x-goog-") and key != "x-goog-channel-token"}
            payload = {"headers": metadata}
            identity = channel + ":" + number
        else:
            payload = body or {}
            event_id = payload.get("id")
            identity = str(event_id) if isinstance(event_id, str) and event_id else hashlib.sha256(request.body).hexdigest()
        key = f"edge:{route.path}:{identity}"
        made = self._queue.submit(route.queue, route.job_kind, key, payload)
        return Response(200, {"job_id": made.job_id, "created": made.created})

    def _frameio_callback(self, request: Request) -> Response:
        """Adobe sends the browser here after sign-in. The authorization code goes
        to the Frame.io worker as a job; this server never exchanges it for a token."""
        if request.method != "GET":
            return Response(405)
        if not any(FRAMEIO_QUEUE in grant.claim for grant in self._config.grants):
            return Response(503, {"error": "no Frame.io worker configured"})
        query = parse_qs(urlsplit(request.path).query)
        code, state = (query.get("code") or [""])[0], (query.get("state") or [""])[0]
        if not code or not state or max(len(code), len(state)) > MAX_SIGN_IN_PARAM_CHARS:
            return Response(400, {"error": "sign-in was not completed"})
        key = "sign-in:" + hashlib.sha256(code.encode()).hexdigest()[:32]
        self._queue.submit(FRAMEIO_QUEUE, JobKind.FRAMEIO_SIGN_IN.value, key, {"code": code, "state": state})
        return Response(200, {"received": True, "message": "Sign-in received. You can close this page."})

    def _frameio(self, request: Request, secret: str | None = None) -> Response:
        secret = self._config.frameio_webhook_secret if secret is None else secret
        if not secret:
            return Response(503, {"error": "frameio webhook secret not configured"})
        now = self._clock()
        verify_frameio(secret, request.headers_lower(), request.body, now)
        body = _json_object(request.body)
        if body is None:
            return Response(400, {"error": "body is not a JSON object"})
        if body.get("type") != "comment.created":
            return Response(200, {"ignored": str(body.get("type"))})
        comment_id = _get(body, "resource", "id")
        project_id = _get(body, "project", "id")
        account_id = _get(body, "account", "id")
        if not comment_id or not project_id or not account_id:
            return Response(400, {"error": "comment event without ids"})
        event = FrameioCommentCreated(
            comment_id=comment_id,
            frameio_project_id=project_id,
            source=EventSource.WEBHOOK,
        )
        # The webhook names only the comment. The Frame.io worker reads it, then starts the
        # (file, author) review timer. One job per comment, so a redelivery changes nothing.
        made = self._queue.submit(
            FRAMEIO_QUEUE,
            JobKind.FRAMEIO_RESOLVE_COMMENT.value,
            event.dedupe_key,
            {"comment_id": comment_id, "account_id": account_id, "frameio_project_id": project_id},
        )
        return Response(200, {"created": made.created})

    def _notion(self, request: Request, secret: str | None = None, *, handshake: bool = True) -> Response:
        secret = self._config.notion_webhook_token if secret is None else secret
        body = _json_object(request.body)
        if handshake and (not request.header("x-notion-signature") or not secret) and body and "verification_token" in body:
            # Setup handshake: Notion sends its token once and the operator stores it as a secret.
            self._on_notion_verification(str(body["verification_token"]))
            return Response(200)
        if not secret:
            return Response(503, {"error": "notion webhook token not configured"})
        verify_notion(secret, request.headers_lower(), request.body, self._clock())
        if body is None:
            return Response(400, {"error": "body is not a JSON object"})
        if body.get("type") not in NOTION_PAGE_EVENTS:
            return Response(200, {"ignored": str(body.get("type"))})
        event_id, page_id = body.get("id"), _get(body, "entity", "id")
        if not isinstance(event_id, str) or not page_id:
            return Response(400, {"error": "page event without ids"})
        properties = _get(body, "data", "updated_properties", default=[])
        job = Job(
            kind=JobKind.NOTION_PAGE_CHANGED,
            dedupe_key=f"notion:event:{event_id}",
            payload={
                "page_id": page_id,
                "updated_properties": properties if isinstance(properties, list) else [],
                "event_id": event_id,
                "event_type": body["type"],
                "authors": body.get("authors") if isinstance(body.get("authors"), list) else [],
                "timestamp": body.get("timestamp") if isinstance(body.get("timestamp"), str) else None,
            },
        )
        made = self._queue.submit(MAIN_QUEUE, job.kind.value, job.dedupe_key, job.payload)
        return Response(200, {"job_id": made.job_id, "created": made.created})

    # -- tailnet listener ---------------------------------------------------------

    def tailnet(self, request: Request) -> Response:
        parts = urlsplit(request.path)
        if self._config.edge_routes is not None:
            if parts.path == "/health":
                return Response(200) if request.method == "GET" else Response(405)
            if parts.path.startswith("/queue/"):
                return self._queue_route(parts.path[len("/queue/") :], parts.query, request)
            if parts.path == "/review/timers":
                return self._review_timer(request)
            if parts.path == CONCERNS_EXPORT_PUSH_PATH:
                return self._concerns_export_push(request)
            return Response(404)
        if parts.path == "/tap":
            return self._tap(request)
        if parts.path.startswith("/queue/"):
            return self._queue_route(parts.path[len("/queue/") :], parts.query, request)
        if parts.path.startswith("/registry/"):
            answer = self._registry_route(parts.path[len("/registry/") :], request)
            self._dispatch_sync()
            return answer
        if parts.path.startswith("/operator/"):
            return self._operator_route(parts.path[len("/operator/") :], request)
        if parts.path == "/review/timers":
            return self._review_timer(request)
        return Response(404)

    def _concerns_export_push(self, request: Request) -> Response:
        """Store the Concerns export the API pushed (#734), replacing the last one in one step."""
        secret = self._config.concerns_export_push_secret
        if not secret:
            return Response(503, {"error": "concerns export push not configured"})
        if not _same(secret, _bearer(request)):
            return Response(401, {"error": "bad secret"})
        if request.method != "PUT":
            return Response(405)
        if not request.body:
            return Response(400, {"error": "empty export"})
        target = Path(self._config.concerns_export_file)
        temporary = target.with_name(f".{target.name}.{secrets.token_hex(4)}.tmp")
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            with open(temporary, "wb") as handle:
                handle.write(request.body)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, target)
        except OSError:
            temporary.unlink(missing_ok=True)
            return Response(500, {"error": "could not store the export"})
        return Response(200, {"bytes": len(request.body)})

    def _concerns_export_read(self, request: Request) -> Response:
        """The latest export, only for the read token; every other case is the same 404 as an unknown path."""
        if request.method != "GET" or not _same(self._config.concerns_export_read_token, request.header("x-t6-read-token")):
            return Response(404)
        try:
            data = Path(self._config.concerns_export_file).read_bytes()
        except OSError:
            return Response(404)
        return Response(200, raw=data, content_type="text/csv; charset=utf-8")

    def _review_timer(self, request: Request) -> Response:
        """Start or restart the quiet timer for one (Frame.io file, commenting user)."""
        grant = next((g for g in self._config.grants if _same(g.secret, _bearer(request))), None)
        if grant is None:
            return Response(401, {"error": "bad secret"})
        if not grant.review_timer:
            return Response(403, {"error": "review timers not allowed"})
        if request.method != "POST":
            return Response(405)
        body = _json_object(request.body) or {}
        texts = {name: body.get(name) for name in ("comment_id", "file_id", "frameio_project_id", "user_id", "created_at")}
        name = body.get("user_name")
        if not all(isinstance(value, str) and value.strip() for value in texts.values()) or not (
            name is None or isinstance(name, str)
        ):
            return Response(400, {"error": "comment_id, file_id, frameio_project_id, user_id and created_at are required"})
        remaining = body.get("remaining_seconds")
        if remaining is not None and not (
            isinstance(remaining, (int, float)) and not isinstance(remaining, bool) and 0 <= remaining < float("inf")
        ):
            return Response(400, {"error": "remaining_seconds must be a number of seconds, 0 or more"})
        timecodes: dict[str, str] = {}
        for field_name in ("comment_timecode", "total_timecode"):
            raw_tc = body.get(field_name)
            if raw_tc is not None:
                if not isinstance(raw_tc, str) or not raw_tc.strip():
                    return Response(400, {"error": f"{field_name} must be a non-empty string"})
                timecodes[field_name] = raw_tc.strip()
        try:
            moment = datetime.fromisoformat(str(texts["created_at"]))
        except ValueError:
            return Response(400, {"error": "created_at must be an ISO 8601 time"})
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        job_payload: dict[str, JsonValue] = {
            "file_id": texts["file_id"],
            "frameio_project_id": texts["frameio_project_id"],
            "user_id": texts["user_id"],
            "user_name": name,
            **timecodes,
        }
        counted = self._queue.arm_timer(
            MAIN_QUEUE,
            f"frameio.review:{texts['file_id']}:{texts['user_id']}",
            JobKind.FRAMEIO_REVIEW_DONE.value,
            self._config.review_quiet_seconds
            if remaining is None
            else float(remaining) + self._config.review_loop_allowance_seconds,
            job_payload,
            event_key=f"frameio:review:{texts['comment_id']}",
            at=moment.timestamp(),
        )
        return Response(200, {"counted": counted})

    def _dispatch_sync(self) -> None:
        """Queue a `registry.sync` job for every sync intent that has none yet.

        The intent was committed with its change, so a crash before this point
        loses nothing: the next call (a restart, a registry request or a claim)
        queues it. Queueing twice is harmless: the job is deduped by intent.
        """
        if self._registry is None:
            return
        try:
            intents = self._registry.undispatched_sync()
            for intent in intents:
                self._inside.submit(
                    MAIN_QUEUE,
                    JobKind.REGISTRY_SYNC.value,
                    f"registry.sync:{intent.id}",
                    {"project_id": intent.project_id, "revision": intent.revision},
                )
                self._inside.submit(MAIN_QUEUE, JobKind.PRIVACY_REGISTRY_REBUILD.value, f"privacy_registry.rebuild:{intent.id}", {})  # no name in the payload
            deliverable_intents = self._registry.undispatched_deliverable_sync()
            for intent in deliverable_intents:
                self._inside.submit(MAIN_QUEUE, 'deliverable.sync', f'deliverable.sync:{intent.id}', {'intent_id': intent.id})
            jo_intents = self._registry.undispatched_jo_sync()
            for intent in jo_intents:
                self._inside.submit(MAIN_QUEUE, JobKind.JO_SYNC.value, f"jo.sync:{intent.id}", {"intent_id": intent.id})
            status_intents = self._registry.undispatched_status_sync()
            for intent in status_intents:
                self._inside.submit(MAIN_QUEUE, 'project.status_sync', f'project.status_sync:{intent.id}', {'intent_id': intent.id})
            crm_intents = self._registry.undispatched_crm_status()
            for intent in crm_intents:
                self._inside.submit(MAIN_QUEUE, 'project.status_sync', f'project.status_sync:{intent.id}', {'crm_intent_id': intent.id})
            self._registry.mark_dispatched(intent.id for intent in (*intents, *jo_intents, *status_intents, *deliverable_intents, *crm_intents))
            if isinstance(self._registry, SqliteProjectRegistry):
                waiting = asks.undispatched(self._registry)
                for ask_id, closed in waiting:
                    self._inside.submit(MAIN_QUEUE, JobKind.CRM_ASK.value, f'crm.ask:{ask_id}:{closed}', {'ask': ask_id})
                asks.mark_dispatched(self._registry, waiting)
        except RegistryUnavailable:
            return

    def release_held_activity(self) -> int:
        """Send the Frame.io review activity that waited for a link, now that its project is linked (#272).

        Safe to run any time and as often as wanted: each held row goes out once, whatever linked the project.
        """
        if not isinstance(self._registry, SqliteProjectRegistry):
            return 0
        try:
            return HeldActivity(self._registry).release_linked(self._inside.submit)
        except RegistryUnavailable:
            return 0

    def close_linked_frameio_cards(self) -> None:
        """Close the "needs a show" cards of Frame.io projects that are linked now, and update them in Telegram like a tap does (#419)."""
        if self._operator is None:
            return
        try:
            for action in self._operator.close_linked_frameio_cards():
                self._deliver(action.token, action.version)
        except RegistryUnavailable:
            return

    def after_verb(self, noun: str, verb: str, outcome: Outcome) -> None:
        """The effects a verb has outside the t6 database, once it has committed: they follow the verb, not the API that ran it.

        A read verb changed nothing, so nothing follows it. A refused write verb may still have committed earlier steps (a
        `project start` that stops at a late step), so its sync intents are queued, but nothing else follows a refusal (#562). An error here is logged and swallowed: the verb
        has committed, and its answer must not turn into a failure the caller would retry.

        Review activity that waited for a Frame.io link is released after any verb that is `Done` (#272): the link data decides,
        not the verb's name, so `frameio project link`, `media link` and `project start` are covered, and so is any later way to
        link. It is one cheap query when nothing waits. Sync intents a verb committed are queued here (queueing twice is
        harmless), so no restart or other call is needed (#358). A confirmed Project Start gives the Approval it created its card (#267).
        """
        if _is_read_verb(noun, verb):
            return
        try:
            self._dispatch_sync()  # a write through a verb queues its sync job before the request answers
            if not isinstance(outcome, Done):
                return
            self.release_held_activity()
            self.close_linked_frameio_cards()
            if (noun, verb) == ("project", "start") and outcome.result.get("approval_id"):
                self._redeliver_cards()
        except Exception:
            LOG.exception("after_verb failed for %s %s; the verb had already committed", noun, verb)

    def _redeliver_cards(self) -> None:
        """Queue delivery again for cards Telegram never confirmed (a restore may have lost the job)."""
        if self._operator is None:
            return
        try:
            for action in self._operator.recover_approvals():
                self._deliver(action.token, action.version)
            for action in self._operator.undelivered():
                self._deliver(action.token, action.version)
        except RegistryUnavailable:
            return

    def _tap(self, request: Request, *, authenticated: bool = False) -> Response:
        if request.method != "POST":
            return Response(405)
        if not authenticated and not self._config.tap_secret:
            return Response(503, {"error": "tap secret not configured"})
        if not authenticated and not _same(self._config.tap_secret, _bearer(request)):
            return Response(401, {"error": "bad secret"})
        body = _json_object(request.body)
        key = request.header("idempotency-key") or (body or {}).get("idempotency_key")
        if body is None or not isinstance(key, str) or not key.strip():
            return Response(400, {"error": "tap needs a JSON body and an idempotency key"})
        if body.get("kind") == "command":
            return self._operator_command(body, key)
        sender = body.get("from")
        raw = body.get("data")
        data = raw if isinstance(raw, str) else ""
        if data.startswith(OPERATOR_PREFIX):
            return self._operator_tap(data, body, key)
        job = Job(
            kind=JobKind.TAP,
            dedupe_key=f"tap:{key}",
            payload={
                "data": data,
                "from_id": sender.get("id") if isinstance(sender, dict) else None,
                "chat": body.get("chat"),
                "message_id": body.get("message_id"),
                "project_id": self._project_of_tap(data),
            },
        )
        made = self._inside.submit(MAIN_QUEUE, job.kind.value, job.dedupe_key, job.payload)
        return Response(200, {"job_id": made.job_id, "created": made.created})

    def _project_of_tap(self, data: str) -> str | None:
        """The T6 Project ID for a Project Start tap (`approve:<page>`, `retry:<page>`), else None."""
        action, _, page = data.partition(":")
        if self._registry is None or action not in {"approve", "retry"} or not page:
            return None
        try:
            project = self._registry.get_by_page(page)
        except RegistryUnavailable:
            return None
        return None if project is None else project.id

    # -- operator actions -----------------------------------------------------------

    def _operator_tap(self, data: str, body: dict[str, Any], key: str) -> Response:
        if self._operator is None:
            return Response(503, {"error": "operator actions not configured"})
        sender = body.get("from")
        who = sender.get("id") if isinstance(sender, dict) else None
        result = self._operator.tap(
            data,
            operator=who if isinstance(who, int) and not isinstance(who, bool) else None,
            chat=body.get("chat"),
            message_id=body.get("message_id"),
            tap_key=key,
        )
        return self._operator_answer(result)

    def _operator_command(self, body: dict[str, Any], key: str) -> Response:
        """A command the gateway pushed. Only `/project` means something here; the rest is dropped."""
        if body.get("command") != "project":
            return Response(200, {"outcome": "ignored"})
        if self._operator is None:
            return Response(503, {"error": "operator actions not configured"})
        sender = body.get("from")
        who = sender.get("id") if isinstance(sender, dict) else None
        args = body.get("args")
        result = self._operator.command(
            args if isinstance(args, str) else "",
            operator=who if isinstance(who, int) and not isinstance(who, bool) else None,
            chat=body.get("chat"),
            key=key,
        )
        return self._operator_answer(result)

    def _operator_answer(self, result: TapResult) -> Response:
        if not result.accepted:
            return Response(503, {"error": result.outcome})
        if result.changed and result.action is not None:
            self._deliver(result.action.token, result.action.version)
        self._dispatch_sync()
        self.release_held_activity()
        if result.outcome == "start_requested":
            self._redeliver_cards()  # the Approval the card's Project Start asked for gets its own card
        return Response(200, {"outcome": result.outcome})

    def _deliver(self, token: str, version: int) -> None:
        self._inside.submit(
            MAIN_QUEUE,
            JobKind.OPERATOR_DELIVER.value,
            f"operator.deliver:{token}:{version}",
            {"token": token, "version": version},
        )

    def _operator_route(self, name: str, request: Request) -> Response:
        if self._operator is None:
            return Response(503, {"error": "operator actions not configured"})
        grant = next((g for g in self._config.grants if _same(g.secret, _bearer(request))), None)
        if grant is None:
            return Response(401, {"error": "bad secret"})
        if not (grant.operator or grant.registry_write):
            return Response(403, {"error": "operator actions not allowed"})
        steps = name.split("/")
        try:
            if steps == ["offers"]:
                return self._operator_offer(self._operator, request)
            if len(steps) == 3 and steps[0] == "actions" and steps[1] and grant.operator:
                if steps[2] == "card" and request.method == "GET":
                    card = self._operator.card(steps[1])
                    return Response(404) if card is None else Response(200, {"card": _card_body(card)})
                if steps[2] == "delivered" and request.method == "POST":
                    body = _json_object(request.body) or {}
                    ref, mid = body.get("message_ref"), body.get("message_id")
                    if not (isinstance(ref, int) and isinstance(mid, int)):
                        return Response(400, {"error": "message_ref and message_id are required"})
                    return Response(200 if self._operator.delivered(steps[1], ref, mid) else 404)
        except RegistryUnavailable:
            return Response(503, {"error": "registry_unavailable"})
        return Response(404)

    def _operator_offer(self, operator: OperatorService, request: Request) -> Response:
        if request.method != "POST":
            return Response(405)
        body = _json_object(request.body)
        if body is None:
            return Response(400, {"error": "body is not a JSON object"})
        if body.get("kind") == "unbound_page" and isinstance(body.get("page_id"), str):
            offered = operator.offer_unbound_page(body["page_id"], str(body.get("label") or ""))
        elif body.get("kind") == "classify" and isinstance(body.get("project_id"), str):
            maybe = operator.offer_classification(body["project_id"])
            if maybe is None:
                return Response(200, {"offered": False})
            offered = maybe
        elif body.get("kind") == "frameio_link" and isinstance(body.get("frameio_project_id"), str) and body["frameio_project_id"].strip():
            try:
                offered = operator.offer_frameio_link(body["frameio_project_id"].strip())
            except ValueError as error:
                return Response(503, {"error": str(error)})
        else:
            return Response(400, {"error": "kind is unbound_page (page_id), classify (project_id) or frameio_link (frameio_project_id)"})
        action, created = offered
        self._deliver(action.token, action.version)
        return Response(200, {"offered": True, "created": created, "token": action.token})

    def _queue_route(self, name: str, query: str, request: Request) -> Response:
        grant = next((g for g in self._config.grants if _same(g.secret, _bearer(request))), None)
        if grant is None:
            return Response(401, {"error": "bad secret"})
        if name == "result":
            if request.method != "GET":
                return Response(405)
            wanted = parse_qs(query)
            wanted_id, named = (wanted.get("job_id") or [""])[0], (wanted.get("queue") or [""])[0]
            if not wanted_id.isdigit() or named not in grant.submit:
                return Response(403 if wanted_id.isdigit() else 400, {"error": "not allowed or bad id"})
            found = self._queue.result(int(wanted_id), named)
            if found is None:
                return Response(200, {"done": False})
            return Response(200, {"done": True, "status": found.status, "value": found.value})
        if request.method != "POST":
            return Response(405)
        body = _json_object(request.body)
        if body is None:
            return Response(400, {"error": "body is not a JSON object"})
        queue = body.get("queue")
        if name == "submit":
            kind, key, payload = body.get("kind"), body.get("dedupe_key"), body.get("payload", {})
            if not (isinstance(queue, str) and isinstance(kind, str) and isinstance(key, str)):
                return Response(400, {"error": "queue, kind and dedupe_key are required"})
            if queue not in grant.submit:
                return Response(403, {"error": "queue not allowed"})
            if not isinstance(payload, dict):
                return Response(400, {"error": "payload must be an object"})
            made = self._queue.submit(queue, kind, key, payload)
            return Response(200, {"job_id": made.job_id, "created": made.created})
        if name == "claim":
            lease = _number(body.get("lease_seconds"), DEFAULT_LEASE_SECONDS)
            if not isinstance(queue, str) or lease is None:
                return Response(400, {"error": "queue and lease_seconds are required"})
            if queue not in grant.claim:
                return Response(403, {"error": "queue not allowed"})
            if queue != DIAGNOSTIC_QUEUE:
                self._dispatch_sync()
            kinds = body.get("kinds")
            if kinds is not None and not (isinstance(kinds, list) and all(isinstance(kind, str) for kind in kinds)):
                return Response(400, {"error": "kinds must be a list of names"})
            claim = self._queue.claim(queue, lease, kinds)
            if claim is None:
                return Response(200, {"job": None})
            return Response(
                200,
                {
                    "job": {
                        "job_id": claim.job_id,
                        "kind": claim.kind,
                        "dedupe_key": claim.dedupe_key,
                        "payload": dict(claim.payload),
                        "token": claim.token,
                        "lease_until": claim.lease_until,
                        "attempt": claim.attempt,
                    }
                },
            )
        if name in {"ack", "fail", "extend"}:
            job_id, token = body.get("job_id"), body.get("token")
            if not isinstance(job_id, int) or not isinstance(token, str) or not isinstance(queue, str):
                return Response(400, {"error": "queue, job_id and token are required"})
            if queue not in grant.claim:
                return Response(403, {"error": "queue not allowed"})
            if not self._queue.owns(job_id, queue):
                return Response(404, {"error": "no such job on this queue"})
            if name == "ack":
                accepted = self._queue.ack(job_id, token, body.get("result"))
            elif name == "fail":
                retry = _number(body.get("retry_in"), None)
                accepted = self._queue.fail(job_id, token, str(body.get("reason", "failed")), retry)
            else:
                lease = _number(body.get("lease_seconds"), DEFAULT_LEASE_SECONDS) or DEFAULT_LEASE_SECONDS
                accepted = self._queue.extend(job_id, token, lease)
            return Response(200 if accepted else 409, {"accepted": accepted})
        return Response(404)


    def _registry_route(self, name: str, request: Request) -> Response:
        if self._registry is None:
            return Response(503, {"error": "registry not configured"})
        grants = [g for g in self._config.grants if _same(g.secret, _bearer(request))]
        if not grants:
            return Response(401, {"error": "bad secret"})
        try:
            return self._registry_answer(self._registry, grants, name.split("/"), request)
        except RegistryUnavailable:
            return Response(503, {"error": "registry_unavailable"})
        except RegistryError as problem:
            return Response(400, {"error": str(problem)})

    def _registry_answer(
        self, registry: ProjectRegistry, grants: list[Grant], steps: list[str], request: Request
    ) -> Response:
        if len(steps) == 2 and steps[0] == "review-version":
            if request.method != "GET":
                return Response(405)
            if not any(g.registry_read for g in grants):
                return Response(403, {"error": "registry read not allowed"})
            from t6.projects.registry.sqlite import SqliteProjectRegistry
            if not isinstance(registry, SqliteProjectRegistry):
                return Response(503, {"error": "versions unavailable"})
            with registry._transaction() as db:
                row = db.execute(
                    "SELECT v.id, d.code, v.note, EXISTS(SELECT 1 FROM version_locks l WHERE l.version_id = v.id) "
                    "FROM versions v JOIN deliverables d ON d.id = v.deliverable_id WHERE v.frameio_file_id = ?", (steps[1],)
                ).fetchone()
            if row is None:
                return Response(404)
            return Response(200, {"version": {"id": row[0], "deliverable": row[1], "note": row[2], "locked": bool(row[3])}})
        if len(steps) in (2, 3) and steps[0] == "media-links":
            if request.method != "GET":
                return Response(405)
            if not any(g.registry_read for g in grants):
                return Response(403, {"error": "registry read not allowed"})
            from t6.deliverables.media import active_links
            from t6.projects.registry.sqlite import SqliteProjectRegistry
            if not isinstance(registry, SqliteProjectRegistry):
                return Response(503, {"error": "media locations unavailable"})
            return Response(200, {"links": [
                {"id": l.id, "owner": l.owner, "project": l.project_id, "kind": l.kind, "ref": l.ref, "role": l.role, "pages": list(l.pages)}
                for l in active_links(registry, steps[1], steps[2] if len(steps) == 3 else None)]})
        if len(steps) == 2 and steps[0] == "review-chat":
            if request.method != "GET":
                return Response(405)
            if not any(g.registry_read for g in grants):
                return Response(403, {"error": "registry read not allowed"})
            from t6.projects.registry.sqlite import SqliteProjectRegistry
            if not isinstance(registry, SqliteProjectRegistry):
                return Response(503, {"error": "chat links unavailable"})
            project = registry.get_by_page(steps[1])
            if project is None:
                return Response(404)
            with registry._transaction() as db:
                rows = db.execute(
                    "SELECT l.chat_id, l.topic_id, t.name, p.code_form FROM chat_links l JOIN projects p ON p.id = l.project_id "
                    "LEFT JOIN linked_chat_topics t ON t.chat_id = l.chat_id AND t.topic_id = l.topic_id "
                    "WHERE l.project_id = ? AND l.state = 'active' ORDER BY l.rowid", (project.id,)
                ).fetchall()
            from t6.lookup.normalize import Normalizers
            # The topic whose name carries the Project's code goes first; the sort keeps link order otherwise.
            rows.sort(key=lambda row: not (row[2] and row[3] and row[3] in Normalizers().code(row[2])))
            return Response(200, {"links": [{"chat": row[0], "topic": row[1]} for row in rows]})
        if len(steps) == 2 and steps[0] == 'status-sync':
            if not any(g.registry_sync for g in grants):
                return Response(403)
            try:
                intent_id = int(steps[1])
            except ValueError:
                return Response(400)
            if request.method == 'GET':
                state = registry.status_sync_state(intent_id)
                return Response(200, {'state': state}) if state is not None else Response(404)
            if request.method == 'POST':
                registry.report_status_sync(intent_id)
                return Response(200, {})
            return Response(405)
        if len(steps) == 2 and steps[0] == 'crm-status':
            if not any(g.registry_sync for g in grants):
                return Response(403)
            from t6.projects.registry.sqlite import SqliteProjectRegistry
            from t6.studios import moves
            if not isinstance(registry, SqliteProjectRegistry):
                return Response(503, {'error': 'CRM Status writes unavailable'})
            if request.method == 'GET' and steps[1].isdecimal():
                state = moves.write_state(registry, int(steps[1]))
                return Response(200, {'state': state}) if state is not None else Response(404)
            if request.method != 'POST':
                return Response(405)
            report = _json_object(request.body) or {}
            intent, status_id, status_name = report.get('intent'), report.get('status_id'), report.get('status_name')
            editor_id = report.get('editor_id')
            if type(intent) is not int or not all(v is None or isinstance(v, str) for v in (status_id, status_name, editor_id)):
                return Response(400, {'error': 'invalid CRM Status report'})
            if report.get('replaced') is True:
                dropped = moves.replaced(registry, steps[1], status_id, status_name, editor_id, bills_on=self._bills_on)
                from t6.apps.server.crm_cards import show_replaced
                show_replaced(registry, self._inside, dropped)
            else:
                moves.written(registry, steps[1], intent)
            return Response(200, {})
        if len(steps) == 2 and steps[0] == "notion-project-dates":
            if not any(g.registry_sync for g in grants):
                return Response(403, {"error": "registry sync not allowed"})
            if request.method != 'POST':
                return Response(405)
            dates_body = _json_object(request.body) or {}
            dates, coordinators = dates_body.get('dates'), dates_body.get('coordinators')
            if not isinstance(dates, dict) or not all(k in ('playdate', 'submission_deadline', 'archival_deadline') and (v is None or isinstance(v, str)) for k, v in dates.items()) or not isinstance(coordinators, list) or not all(isinstance(p, str) for p in coordinators):
                return Response(400, {'error': 'invalid Project dates'})
            from t6.integrations.notion.edits import NotionEdits
            from t6.projects.registry.sqlite import SqliteProjectRegistry
            if not isinstance(registry, SqliteProjectRegistry):
                return Response(503, {'error': 'Notion edits unavailable'})
            return Response(200, NotionEdits(registry).project_dates(steps[1], dates, coordinators))
        if len(steps) == 2 and steps[0] == "notion-project-status":
            if not any(g.registry_sync for g in grants):
                return Response(403, {"error": "registry sync not allowed"})
            if request.method != "POST":
                return Response(405)
            notion_body = _json_object(request.body) or {}
            status, editor, event, editor_id = notion_body.get("status"), notion_body.get("editor"), notion_body.get("event"), notion_body.get("editor_id")
            field, option_id = notion_body.get("field", "status"), notion_body.get("option_id")
            if field not in ("status", "health") or not (option_id is None or isinstance(option_id, str)) or not (status is None or isinstance(status, str)) or not isinstance(editor, str) or not isinstance(event, str) or not (editor_id is None or isinstance(editor_id, str)):
                return Response(400, {"error": "invalid Notion observation"})
            from t6.integrations.notion.edits import NotionEdits
            from t6.projects.registry.sqlite import SqliteProjectRegistry
            if not isinstance(registry, SqliteProjectRegistry):
                return Response(503, {"error": "Notion edits unavailable"})
            return Response(200, NotionEdits(registry, bills_on=self._bills_on).project_status(steps[1], status, editor, event, editor_id, field, option_id))
        if len(steps) == 2 and steps[0] == 'notion-crm-edit':
            if not any(g.registry_sync for g in grants):
                return Response(403, {'error': 'registry sync not allowed'})
            if request.method != 'POST':
                return Response(405)
            notion_body = _json_object(request.body) or {}
            label, names, editor, event = notion_body.get('property'), notion_body.get('names'), notion_body.get('editor'), notion_body.get('event')
            from t6.integrations.notion.projection import CRM_RELATIONS
            if label not in {name for _, name in CRM_RELATIONS} or not isinstance(editor, str) or not isinstance(event, str) \
                    or not isinstance(names, list) or not all(isinstance(name, str) for name in names):
                return Response(400, {'error': 'invalid CRM edit'})
            from t6.integrations.notion.edits import NotionEdits
            from t6.projects.registry.sqlite import SqliteProjectRegistry
            if not isinstance(registry, SqliteProjectRegistry):
                return Response(503, {'error': 'Notion edits unavailable'})
            return Response(200, NotionEdits(registry).crm_edit(steps[1], label, names, editor, event))
        if len(steps) == 2 and steps[0] == 'notion-production-stage':
            if not any(g.registry_sync for g in grants):
                return Response(403, {'error': 'registry sync not allowed'})
            if request.method != 'POST':
                return Response(405)
            notion_body = _json_object(request.body) or {}
            option, editor, event, editor_id = (notion_body.get(name) for name in ('option', 'editor', 'event', 'editor_id'))
            if not (option is None or isinstance(option, dict)) or not isinstance(editor, str) or not isinstance(event, str) \
                    or not (editor_id is None or isinstance(editor_id, str)):
                return Response(400, {'error': 'invalid Notion observation'})
            from t6.integrations.notion.edits import NotionEdits
            from t6.projects.registry.sqlite import SqliteProjectRegistry
            if not isinstance(registry, SqliteProjectRegistry):
                return Response(503, {'error': 'Notion edits unavailable'})
            return Response(200, NotionEdits(registry, bills_on=self._bills_on).production_stage(steps[1], option, editor, event, editor_id))
        if len(steps) == 2 and steps[0] == "notion-projection":
            if not any(g.registry_sync for g in grants):
                return Response(403, {"error": "registry sync not allowed"})
            if request.method != "POST":
                return Response(405)
            notion_body = _json_object(request.body) or {}
            values = notion_body.get("values")
            if not isinstance(values, dict) or not all(isinstance(k, str) and (v is None or isinstance(v, str)) for k, v in values.items()):
                return Response(400, {"error": "invalid projection"})
            from t6.integrations.notion.edits import NotionEdits
            from t6.projects.registry.sqlite import SqliteProjectRegistry
            if not isinstance(registry, SqliteProjectRegistry):
                return Response(503, {"error": "Notion edits unavailable"})
            return Response(200, NotionEdits(registry).projection(steps[1], values, record=notion_body.get("record") is True, initialize=notion_body.get("initialize") is True))
        if len(steps) == 2 and steps[0] == 'notion-deliverable':
            if not any(g.registry_sync for g in grants):
                return Response(403, {'error': 'registry sync not allowed'})
            if request.method != 'POST':
                return Response(405)
            observation = _json_object(request.body) or {}
            shown, changed, editor, event = observation.get('shown'), observation.get('changed'), observation.get('editor'), observation.get('event')
            if not isinstance(shown, dict) or not isinstance(changed, list) or not all(isinstance(v, str) for v in changed) or not isinstance(editor, str) or not isinstance(event, str):
                return Response(400, {'error': 'invalid Notion observation'})
            from t6.integrations.notion.edits import NotionEdits
            from t6.projects.registry.sqlite import SqliteProjectRegistry
            if not isinstance(registry, SqliteProjectRegistry):
                return Response(503, {'error': 'Notion edits unavailable'})
            editor_id = observation.get('editor_id')
            return Response(200, NotionEdits(registry).deliverable(steps[1], shown, changed, editor, event, editor_id=editor_id if isinstance(editor_id, str) else None))
        if len(steps) == 2 and steps[0] == "notion-jo":
            if not any(g.registry_sync for g in grants):
                return Response(403, {"error": "registry sync not allowed"})
            if request.method != "POST":
                return Response(405)
            notion_body = _json_object(request.body) or {}
            shown, changed, editor, event = notion_body.get("shown"), notion_body.get("changed"), notion_body.get("editor"), notion_body.get("event")
            if not isinstance(shown, dict) or not isinstance(changed, list) or not all(isinstance(v, str) for v in changed) or not isinstance(editor, str) or not isinstance(event, str):
                return Response(400, {"error": "invalid Notion observation"})
            from t6.integrations.notion.edits import NotionEdits
            from t6.projects.registry.sqlite import SqliteProjectRegistry
            if not isinstance(registry, SqliteProjectRegistry):
                return Response(503, {"error": "Notion edits unavailable"})
            return Response(200, NotionEdits(registry).job_order(steps[1], shown, changed, editor, event, editor_id=notion_body.get("editor_id") if isinstance(notion_body.get("editor_id"), str) else None))
        if len(steps) == 2 and steps[0] == 'deliverable-sync':
            if not any(g.registry_sync for g in grants):
                return Response(403, {'error': 'registry sync not allowed'})
            try:
                intent_id = int(steps[1])
            except ValueError:
                return Response(400, {'error': 'invalid intent'})
            if request.method == 'GET':
                state = registry.deliverable_sync_state(intent_id)
                return Response(200, {'state': state}) if state else Response(404)
            if request.method != 'POST':
                return Response(405)
            deliverable_body = _json_object(request.body) or {}
            if deliverable_body.get('begin'):
                return Response(200, {'started': registry.begin_deliverable_create(intent_id)})
            return Response(200 if registry.report_deliverable_sync(intent_id, page_id=deliverable_body.get('page_id'), error=deliverable_body.get('error')) else 404, {})
        if len(steps) == 2 and steps[0] == "jo-sync":
            if not any(g.registry_sync for g in grants):
                return Response(403, {"error": "registry sync not allowed"})
            try:
                intent_id = int(steps[1])
            except ValueError:
                return Response(400, {"error": "invalid intent"})
            if request.method == "GET":
                state = registry.jo_sync_state(intent_id)
                return Response(404) if state is None else Response(200, {"state": state})
            if request.method != "POST":
                return Response(405)
            body = _json_object(request.body)
            if body is None:
                return Response(400, {"error": "body is not a JSON object"})
            if body.get("begin") is True:
                return Response(200, {"started": registry.begin_jo_create(intent_id)})
            page_id, error = body.get("page_id"), body.get("error")
            if not (page_id is None or isinstance(page_id, str)) or not (error is None or isinstance(error, str)):
                return Response(400, {"error": "invalid sync result"})
            return Response(200 if registry.report_jo_sync(intent_id, page_id=page_id, error=error) else 404, {})
        if steps == ["review-items"]:
            if request.method != "GET":
                return Response(405)
            if not any(g.registry_read for g in grants):
                return Response(403, {"error": "registry read not allowed"})
            return Response(200, {"items": [_review_body(item) for item in registry.review_items()]})
        if len(steps) == 3 and steps[1] and (steps[0], steps[2]) in _REGISTRY_SYNC_ROUTES:
            return self._registry_sync_answer(registry, grants, steps, request)
        if steps == ["unclassified"]:
            if request.method != "GET":
                return Response(405)
            if not any(g.registry_read for g in grants):
                return Response(403, {"error": "registry read not allowed"})
            found = registry.list_projects(Rotation.UNCLASSIFIED)
            return Response(200, {"projects": [_project_body(project) for project in found]})
        if steps == ["projects"]:
            reads = False
        elif len(steps) == 2 and steps[0] in {"projects", "pages"} and steps[1]:
            reads = True
        elif len(steps) == 3 and steps[0] == "projects" and steps[1] and steps[2] in {"audit", *_REGISTRY_CHANGES}:
            reads = steps[2] == "audit"
        else:
            return Response(404)
        if request.method != ("GET" if reads else "POST"):
            return Response(405)

        if reads:
            if not any(g.registry_read for g in grants):
                return Response(403, {"error": "registry read not allowed"})
            project = registry.get_by_page(steps[1]) if steps[0] == "pages" else registry.get(steps[1])
            if project is None:
                return Response(404, {"error": "no such project"})
            if steps[2:]:
                return Response(200, {"entries": [_audit_body(entry) for entry in registry.audit(project.id, billing=False)]})
            return Response(200, {"project": _project_body(project)})

        writer = next((g for g in grants if g.registry_write), None)
        if writer is None:
            return Response(403, {"error": "registry write not allowed"})
        body = _json_object(request.body)
        if body is None:
            return Response(400, {"error": "body is not a JSON object"})
        key = request.header("idempotency-key")
        page, code, rotation = body.get("notion_page_id"), body.get("code"), body.get("rotation")

        if steps == ["projects"]:
            if not (page is None or isinstance(page, str)) or not (code is None or isinstance(code, str)):
                return Response(400, {"error": "notion_page_id and code are strings"})
            if rotation is not None and rotation not in {r.value for r in Rotation}:
                return Response(400, {"error": "rotation is in, out or unclassified"})
            made = registry.register(
                actor=writer.actor,
                idempotency_key=key,
                notion_page_id=page,
                code=code,
                rotation=Rotation(rotation or Rotation.OUT),
            )
            if isinstance(made, Registered):
                return Response(
                    201 if made.created else 200, {"project": _project_body(made.project), "created": made.created}
                )
            return _refusal(made)

        revision = body.get("expected_revision")
        if not isinstance(revision, int) or isinstance(revision, bool):
            return Response(400, {"error": "expected_revision is required"})
        outcome: ChangeOutcome
        if steps[2] == "code":
            if "code" not in body or not (code is None or isinstance(code, str)):
                return Response(400, {"error": "code is a string, or null to clear it"})
            outcome = registry.set_code(
                steps[1], code, actor=writer.actor, idempotency_key=key, expected_revision=revision
            )
        elif steps[2] == "rotation":
            if rotation not in {Rotation.IN.value, Rotation.OUT.value}:
                return Response(400, {"error": "rotation is in or out"})
            outcome = registry.set_rotation(
                steps[1], Rotation(rotation), actor=writer.actor, idempotency_key=key, expected_revision=revision
            )
        else:
            if not isinstance(page, str):
                return Response(400, {"error": "notion_page_id is required"})
            outcome = registry.bind_page(
                steps[1], page, actor=writer.actor, idempotency_key=key, expected_revision=revision
            )
        if isinstance(outcome, Changed):
            return Response(
                200,
                {"project": _project_body(outcome.project), "changed": outcome.changed, "replayed": outcome.replayed},
            )
        return _refusal(outcome)

    def _registry_sync_answer(
        self, registry: ProjectRegistry, grants: list[Grant], steps: list[str], request: Request
    ) -> Response:
        """Routes for the Notion sync worker, plus an operator's request to reconcile a page."""
        if request.method != "POST":
            return Response(405)
        body = _json_object(request.body)
        if steps[2] == "reconcile":
            if not any(g.registry_write for g in grants):
                return Response(403, {"error": "registry write not allowed"})
            key = request.header("idempotency-key")
            if not key.strip():
                return Response(400, {"error": "idempotency key is required"})
            made = self._inside.submit(
                MAIN_QUEUE,
                JobKind.NOTION_PAGE_CHANGED.value,
                f"registry.reconcile:{key}",
                {"page_id": steps[1], "event_type": "reconcile"},
            )
            return Response(200, {"job_id": made.job_id, "created": made.created})
        syncer = next((g for g in grants if g.registry_sync), None)
        if syncer is None:
            return Response(403, {"error": "registry sync not allowed"})
        if body is None:
            return Response(400, {"error": "body is not a JSON object"})
        if steps[2] == "register":
            event, status, option_id, relations = body.get("event"), body.get("status"), body.get("option_id"), body.get("relations") or {}
            if not isinstance(event, str) or not event or not all(v is None or isinstance(v, str) for v in (status, option_id)):
                return Response(400, {"error": "event is required; status and option_id are strings or null"})
            if not isinstance(relations, dict) or not all(isinstance(names, list) and all(isinstance(n, str) for n in names) for names in relations.values()):
                return Response(400, {"error": "relations are lists of names by label"})
            from t6.integrations.notion.projection import CRM_RELATIONS
            if not set(relations) <= {label for _, label in CRM_RELATIONS}:
                return Response(400, {"error": "relations are lists of names by label"})
            from t6.integrations.notion.edits import NotionEdits
            from t6.projects.registry.sqlite import SqliteProjectRegistry
            if not isinstance(registry, SqliteProjectRegistry):
                return Response(503, {"error": "Notion edits unavailable"})
            return Response(200, NotionEdits(registry, bills_on=self._bills_on).register_created_page(steps[1], event, status, option_id, syncer.actor, relations))
        if steps[2] == "sync":
            revision, ok, attempt = body.get("revision"), body.get("ok"), body.get("attempt", 1)
            if not (isinstance(revision, int) and isinstance(ok, bool) and isinstance(attempt, int)):
                return Response(400, {"error": "revision, ok and attempt are required"})
            project = registry.report_sync(
                steps[1],
                revision,
                ok=ok,
                detail=str(body.get("detail", "")),
                final=bool(body.get("final")) or attempt >= self._queue.max_attempts,
            )
            if project is None:
                return Response(404, {"error": "no such project"})
            if self._operator is not None:
                for moved in self._operator.sync_changed(project.id):
                    self._deliver(moved.token, moved.version)
            return Response(200, {"project": _project_body(project)})
        available, shown = body.get("available"), body.get("shown")
        if not isinstance(available, bool) or not (shown is None or isinstance(shown, dict)):
            return Response(400, {"error": "available is required; shown is an object"})
        seen = None
        if shown is not None:
            values = [shown.get(name) for name in ("t6_id", "code", "rotation")]
            if not all(value is None or isinstance(value, str) for value in values):
                return Response(400, {"error": "shown values are strings or null"})
            seen = Shown(*values)
        editor = body.get("editor")
        changed = body.get("changed")
        editor_id = body.get("editor_id")
        if editor_id is not None and not isinstance(editor_id, str):
            return Response(400, {"error": "invalid editor id"})
        if editor is not None and not isinstance(editor, str):
            return Response(400, {"error": "invalid editor"})
        if changed is not None and (not isinstance(changed, list) or not all(isinstance(v, str) for v in changed)):
            return Response(400, {"error": "invalid changed properties"})
        observed = registry.observe_page(steps[1], actor=syncer.actor, available=available, shown=seen,
                                         editor=editor, changed=None if changed is None else tuple(changed), editor_id=editor_id)
        return Response(
            200,
            {
                "outcome": observed.outcome,
                "project": None if observed.project is None else _project_body(observed.project),
            },
        )


_REGISTRY_CHANGES = frozenset({"code", "rotation", "bindings"})
_REGISTRY_SYNC_ROUTES = frozenset({("projects", "sync"), ("pages", "observed"), ("pages", "reconcile"), ("pages", "register")})


def _card_body(card: Card) -> dict[str, JsonValue]:
    return {
        "token": card.token,
        "version": card.version,
        "chat": card.chat,
        "message_ref": card.message_ref,
        "message_id": card.message_id,
        "text": card.text,
        "buttons": [[{"text": b.text, "payload": b.payload} for b in row] for row in card.buttons],
    }


def _review_body(item: ReviewItem) -> dict[str, JsonValue]:
    return {
        "id": item.id,
        "kind": item.kind,
        "page_id": item.page_id,
        "project_id": item.project_id,
        "detail": dict(item.detail),
        "created_at": item.created_at,
    }


def _refusal(outcome: NotFound | RevisionConflict | CodeHeld | PageAlreadyBound | KeyReused) -> Response:
    if isinstance(outcome, NotFound):
        return Response(404, {"error": "no such project"})
    if isinstance(outcome, RevisionConflict):
        return Response(409, {"error": "revision_conflict", "revision": outcome.revision})
    if isinstance(outcome, CodeHeld):
        return Response(
            409,
            {"error": "code_held", "code": outcome.code, "held_by": list(outcome.held_by), "reason": outcome.reason},
        )
    if isinstance(outcome, PageAlreadyBound):
        return Response(409, {"error": "page_already_bound", "project_id": outcome.project_id})
    return Response(409, {"error": "idempotency_key_reused"})


def _audit_body(entry: AuditEntry) -> dict[str, JsonValue]:
    return {
        "project_id": entry.project_id,
        "action": entry.action,
        "actor": entry.actor,
        **({} if entry.agent is None else {"agent": entry.agent}),
        "at": entry.at,
        "before": None if entry.before is None else dict(entry.before),
        "after": dict(entry.after),
    }


def _project_body(project: RegisteredProject) -> dict[str, JsonValue]:
    return {
        "id": project.id,
        "revision": project.revision,
        "code": project.code,
        "rotation": project.rotation.value,
        "bindings": [
            {
                "system": binding.system,
                "page_id": binding.page_id,
                "bound_at": binding.bound_at,
                "status": "active" if binding.active else "legacy",
                "available": binding.available,
            }
            for binding in project.bindings
        ],
        "sync": project.sync.value,
        "sync_error": project.sync_error,
        "created_at": project.created_at,
    }


def _json_object(body: bytes) -> dict[str, Any] | None:
    try:
        parsed = json.loads(body)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _get(body: Mapping[str, Any], *path: str, default: Any = "") -> Any:
    current: Any = body
    for step in path:
        if not isinstance(current, dict) or step not in current:
            return default
        current = current[step]
    return current


def _number(value: object, default: float | None) -> float | None:
    if isinstance(value, bool):
        return default
    return float(value) if isinstance(value, (int, float)) else default
