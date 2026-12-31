"""`python -m t6.apps.worker`: poll one named queue from environment variables."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from http.server import ThreadingHTTPServer
import html
import os
from pathlib import Path
import signal
import sys
import threading
import time
from typing import TYPE_CHECKING, Any
from urllib.error import URLError

if TYPE_CHECKING:
    from t6.apps.cli import DataSourceConfig
    from t6.integrations.notion.mirror import MirrorSyncer, MirrorWriter
    from t6.apps.worker.list_index import ListIndexSettings

from t6.drives.sheets import SheetSource
from t6.domain.events import JobKind, JsonValue
from t6.integrations.frameio.readapi import ReadApi
from t6.integrations.frameio.project_folders import FrameioProjectWriter, QueueFrameioWriter
from t6.integrations.frameio.requests import FrameioRequest, ShareLinks, ask
from t6.deliverables.media_links import MediaLinks
from t6.integrations.frameio.worker import ArmReviewTimer, FrameioWorker, Run, Tokens
from t6.apps.server.http import make_server
from t6.apps.server.queue import DIAGNOSTIC_QUEUE, FRAMEIO_QUEUE
from t6.apps.worker.client import HttpTransport, QueueClient, Transport, WorkerJob
from t6.apps.worker.gateway import GatewayClient
from t6.apps.worker.operator import CardDelivery, OperatorClient
from t6.apps.worker.review import ReviewMessage
from t6.apps.worker.review_timer import ReviewTimerClient
from t6.apps.worker.runner import Handler, Worker, WorkerQueue

def diagnostic_echo(job: WorkerJob) -> dict[str, JsonValue]:
    return dict(job.payload)


HANDLERS: dict[str, dict[str, Handler]] = {DIAGNOSTIC_QUEUE: {"diagnostic.echo": diagnostic_echo}}
"""Handlers by queue name, then by job kind, that need no configuration.

A worker refuses to start for a queue with no handler: it would claim jobs and
fail them all. Handlers that need settings are built by `configured_handlers`.
"""

DEFAULT_POLL_SECONDS = 5.0


class ConfigError(Exception):
    """The environment or the handler table cannot start a worker."""


@dataclass(frozen=True, slots=True)
class WorkerSettings:
    server_url: str
    secret: str
    queue: str
    poll_seconds: float = DEFAULT_POLL_SECONDS

    @classmethod
    def from_env(cls, environ: Mapping[str, str]) -> WorkerSettings:
        names = ("T6_SERVER_URL", "T6_WORKER_SECRET", "T6_WORKER_QUEUE")
        missing = [name for name in names if not environ.get(name)]
        if missing:
            raise ConfigError(f"missing environment variable: {', '.join(missing)}")
        raw_poll = environ.get("T6_WORKER_POLL_SECONDS", "")
        try:
            poll = float(raw_poll) if raw_poll else DEFAULT_POLL_SECONDS
        except ValueError:
            poll = -1.0
        if not poll > 0:
            raise ConfigError(f"T6_WORKER_POLL_SECONDS must be a positive number, got {raw_poll!r}")
        return cls(environ["T6_SERVER_URL"], environ["T6_WORKER_SECRET"], environ["T6_WORKER_QUEUE"], poll)


REVIEW_ASK_SECONDS = 15.0
"""How long the review message waits for the Frame.io answer to the file and comments reads."""
SHARE_ASK_SECONDS = 60.0
"""How long it waits for the share links: a cold lookup reads a project's share list and up to 30 asset lists (#301)."""
MAIN_LEASE_SECONDS = 150.0
"""The main queue's lease: the review message's two short asks and the share ask (15 + 15 + 60) fit inside it."""
FRAMEIO_LEASE_SECONDS = 120.0
"""The Frame.io queue's lease: a cold share lookup, with a rate-limit wait or two, fits inside it."""


def review_ask_seconds(request: FrameioRequest) -> float:
    """How long the review message waits for the answer to `request`."""
    return SHARE_ASK_SECONDS if isinstance(request, ShareLinks) else REVIEW_ASK_SECONDS


def _whole_number(environ: Mapping[str, str], name: str, *, required: bool) -> int | None:
    raw = (environ.get(name) or "").strip()
    if not raw:
        if required:
            raise ConfigError(f"missing environment variable: {name}")
        return None
    try:
        return int(raw)
    except ValueError:
        raise ConfigError(f"{name} must be a Telegram ID (a whole number)") from None


def list_limit(environ: Mapping[str, str]) -> int:
    """`T6_LIST_LIMIT`: visible characters a list copy shows before it folds (default 1,000, spec #739)."""
    from t6.domain.list_rules import DEFAULT_LIMIT

    raw = (environ.get("T6_LIST_LIMIT") or "").strip()
    if not raw:
        return DEFAULT_LIMIT
    if not raw.isdecimal() or int(raw) < 1:
        raise ConfigError(f"T6_LIST_LIMIT must be a positive whole number, got {raw!r}")
    return int(raw)


def list_index_settings(environ: Mapping[str, str]) -> ListIndexSettings:
    """`T6_LISTS_SIZE` (15 lists), `T6_LISTS_IDLE_DAYS` (7 days before ⏸) and `T6_LISTS_DELETE_MINUTES` (10) for `/lists` (spec #739)."""
    from t6.apps.worker.list_index import ListIndexSettings

    def number(name: str, default: int) -> int:
        raw = (environ.get(name) or "").strip()
        if not raw:
            return default
        if not raw.isdecimal() or int(raw) < 1:
            raise ConfigError(f"{name} must be a positive whole number, got {raw!r}")
        return int(raw)

    defaults = ListIndexSettings()
    return ListIndexSettings(number("T6_LISTS_SIZE", defaults.size), number("T6_LISTS_IDLE_DAYS", defaults.idle_days),
                             number("T6_LISTS_DELETE_MINUTES", defaults.delete_minutes))


def registry_transport(environ: Mapping[str, str], queue_transport: Transport) -> Transport:
    """Where the main worker sends registry and operator calls: the t6 API at `T6_API_URL`.

    The queue server (`T6_SERVER_URL`) is the VPS edge in production and has no registry: it answers 404,
    which `RegistryClient` reads as "no such row". So with `T6_DATABASE` set (the worker sits with the t6
    database, next to the API) a missing `T6_API_URL` is a `ConfigError`, never a fall back to the queue
    server. Without `T6_DATABASE` the worker is in a one-server setup, where the queue server is the API.
    """
    url = (environ.get("T6_API_URL") or "").strip()
    if url:
        return HttpTransport(url)
    if environ.get("T6_DATABASE"):
        raise ConfigError("missing environment variable: T6_API_URL (the t6 API; the queue server has no registry)")
    return queue_transport


def configured_handlers(
    environ: Mapping[str, str],
    settings: WorkerSettings,
    transport: Transport,
    *,
    mirror_writer: MirrorWriter | None = None,
) -> dict[str, dict[str, Handler]]:
    """Handlers that need settings from the environment.

    With `T6_NOTION_TOKEN` and `T6_NOTION_PROJECTS_DATA_SOURCE` set, the main
    queue gets the Project registry's Notion handlers: `registry.sync` and
    `notion.page_changed` (needs the `notion` extra). With `T6_GATEWAY_URL` and
    `T6_GATEWAY_SECRET` set, it also gets `operator.deliver` (operator cards in
    Sixto), `chat.reply` (the reason a refused chat command gets), and a Projects page no Project owns is offered to the operator.
    The gateway settings also give it `frameio.review_done` (a message to the
    review chat when a person goes quiet on a Frame.io file), which needs
    `T6_REVIEW_CHAT` (and may have `T6_REVIEW_TOPIC`).

    `transport` (`T6_SERVER_URL`) is for queue calls only. Every registry and operator call goes to
    the API (`registry_transport`).
    """
    if settings.queue != "main":
        return {}
    api = registry_transport(environ, transport)
    handlers: dict[str, Handler] = {}
    gateway_url, gateway_secret = environ.get("T6_GATEWAY_URL"), environ.get("T6_GATEWAY_SECRET")
    operator = OperatorClient(api, settings.secret)
    if gateway_url and gateway_secret:
        gateway = GatewayClient(HttpTransport(gateway_url), gateway_secret)
        handlers.update(CardDelivery(operator, gateway).handlers())
        from t6.apps.worker.operator import ChatReply, drain_state_flagged
        handlers[JobKind.CHAT_REPLY.value] = ChatReply(gateway).deliver
        handlers['notion.state_flagged'] = drain_state_flagged  # no operator ping for a Notion edit (#548); old jobs still end cleanly
    token, projects = environ.get("T6_NOTION_TOKEN"), environ.get("T6_NOTION_PROJECTS_DATA_SOURCE")
    job_orders = environ.get("T6_NOTION_JOB_ORDERS_DATA_SOURCE")
    deliverables = environ.get('T6_NOTION_DELIVERABLES_DATA_SOURCE')
    active_mirror_writer: MirrorWriter | None = None
    active_mirror_ds_ids: tuple[str, ...] = ()
    on_page_written: Callable[[dict[str, Any]], None] | None = None
    if token:
        from t6.integrations.notion import MirrorWriter, mirror_db_path

        mirror_path = mirror_db_path(environ)
        if mirror_path is not None:
            configs = mirror_data_sources_from_env(environ)
            if configs:
                active_mirror_writer = mirror_writer if mirror_writer is not None else MirrorWriter(mirror_path)
                active_mirror_ds_ids = tuple(cfg.id for cfg in configs.values())
                writer_ref = active_mirror_writer
                ds_ids_ref = active_mirror_ds_ids

                def write_through(page: dict[str, Any]) -> None:
                    writer_ref.upsert_page(page, active_data_source_ids=ds_ids_ref)

                on_page_written = write_through
    notion = None
    if token and (projects or job_orders or deliverables):
        from t6.integrations.notion import NotionClient, NotionSource

        notion = NotionSource.from_client(NotionClient(token), on_page_written=on_page_written)
    if notion and projects:
        from t6.integrations.notion.projection import ProjectProjection
        from t6.apps.worker.registry import RegistryClient

        # An unbound Notion page is recorded for review but not offered to the operator chat (#548).
        projection = ProjectProjection(notion, RegistryClient(api, settings.secret), projects)
        handlers.update(projection.handlers())
    if notion and job_orders:
        from t6.integrations.notion.jo_projection import JobOrderProjection
        from t6.apps.worker.registry import RegistryClient
        jo_projection = JobOrderProjection(notion, RegistryClient(api, settings.secret), job_orders)
        project_reconcile = handlers.get("notion.page_changed")
        handlers.update(jo_projection.handlers())
        if project_reconcile is not None:
            def reconcile(job: WorkerJob) -> JsonValue:
                result = project_reconcile(job)
                if isinstance(result, dict) and result.get("outcome") == "not_a_project_page":
                    return jo_projection.reconcile(job)
                return result
            handlers["notion.page_changed"] = reconcile
    if notion and deliverables:
        from t6.integrations.notion.deliverable_projection import DeliverableProjection
        from t6.apps.worker.registry import RegistryClient
        deliverable_projection = DeliverableProjection(notion, RegistryClient(api, settings.secret), deliverables)
        handlers['deliverable.sync'] = deliverable_projection.sync
        prior_reconcile = handlers.get('notion.page_changed')
        if prior_reconcile is None:
            handlers['notion.page_changed'] = deliverable_projection.reconcile
        else:
            def reconcile_deliverable(job: WorkerJob) -> JsonValue:
                assert prior_reconcile is not None
                result = prior_reconcile(job)
                if isinstance(result, dict) and result.get('outcome') in ('not_a_project_page', 'not_a_job_order_page'):
                    return deliverable_projection.reconcile(job)
                return result
            handlers['notion.page_changed'] = reconcile_deliverable
    if token and active_mirror_writer is not None:
        from t6.integrations.notion import NotionClient, NotionSource

        notion_token = token
        mirror_notion = (
            notion
            if notion is not None
            else NotionSource(lambda: NotionClient(notion_token), on_page_written=on_page_written)
        )
        existing_reconcile = handlers.get(JobKind.NOTION_PAGE_CHANGED.value)
        active_writer = active_mirror_writer
        active_ds_ids = active_mirror_ds_ids

        def mirror_page_changed(job: WorkerJob) -> JsonValue:
            try:
                mirror_outcome = active_writer.handle_page_changed(
                    mirror_notion,
                    job.payload,
                    active_data_source_ids=active_ds_ids,
                )
            except Exception as error:
                event_type = job.payload.get("event_type") or job.payload.get("type")
                print(
                    f"t6.worker: mirror page_changed failed ({type(error).__name__}) event_type={event_type}",
                    file=sys.stderr,
                    flush=True,
                )
                mirror_outcome = "error"
            if existing_reconcile is not None:
                return existing_reconcile(job)
            return {"outcome": mirror_outcome}

        def mirror_refresh(job: WorkerJob) -> JsonValue:
            mirror_outcome = active_writer.refresh_page(
                mirror_notion,
                job.payload,
                active_data_source_ids=active_ds_ids,
            )
            return {"outcome": mirror_outcome}

        handlers[JobKind.NOTION_PAGE_CHANGED.value] = mirror_page_changed
        handlers[JobKind.NOTION_MIRROR_REFRESH.value] = mirror_refresh
    privacy_file, data_sources_file = environ.get("T6_READ_PRIVACY_REGISTRY"), environ.get("T6_READ_DATA_SOURCES")
    missing_privacy = [
        name
        for name, value in (
            ("T6_NOTION_TOKEN", token),
            ("T6_READ_PRIVACY_REGISTRY", privacy_file),
            ("T6_READ_DATA_SOURCES", data_sources_file),
        )
        if not value
    ]
    if missing_privacy:
        if settings.queue == "main":
            print(
                f"t6.worker: privacy_registry.rebuild is off: missing {', '.join(missing_privacy)}",
                file=sys.stderr,
                flush=True,
            )
    else:
        assert token and privacy_file and data_sources_file
        from t6.apps.cli import read_data_source_configs
        from t6.integrations.notion import NotionClient
        from t6.integrations.notion.source import NotionSource
        from t6.apps.ops.privacy_build import Rebuild

        try:
            privacy_sources = {key: cfg.id for key, cfg in read_data_source_configs(Path(data_sources_file)).items()}
        except (OSError, ValueError) as error:
            if settings.queue == "main":
                print(
                    f"t6.worker: privacy_registry.rebuild is off: could not read T6_READ_DATA_SOURCES ({error})",
                    file=sys.stderr,
                    flush=True,
                )
        else:
            missing_sources = [key for key in ("studios", "projects") if not privacy_sources.get(key)]
            if missing_sources:
                if settings.queue == "main":
                    print(
                        f"t6.worker: privacy_registry.rebuild is off: T6_READ_DATA_SOURCES is missing {', '.join(missing_sources)}",
                        file=sys.stderr,
                        flush=True,
                    )
            else:
                from t6.projects.registry.sqlite import SqliteProjectRegistry
                from t6.apps.worker.internal_queue import InternalJobQueue

                rebuild_queue = (
                    InternalJobQueue(SqliteProjectRegistry(environ["T6_DATABASE"]))
                    if environ.get("T6_DATABASE")
                    else None
                )
                rebuild = Rebuild(
                    NotionSource(lambda: NotionClient(token)),
                    privacy_sources,
                    Path(privacy_file),
                    queue=rebuild_queue,
                )
                handlers[JobKind.PRIVACY_REGISTRY_REBUILD.value] = lambda job: rebuild(job)
    if gateway_url and gateway_secret:
        chat = _whole_number(environ, "T6_REVIEW_CHAT", required=True)
        topic = _whole_number(environ, "T6_REVIEW_TOPIC", required=False)
        assert chat is not None
        queue = QueueClient(transport, settings.secret)
        from t6.apps.worker.registry import RegistryClient

        review_registry = RegistryClient(api, settings.secret)
        from t6.apps.worker.review_target import ReviewTarget

        target = ReviewTarget(review_media_links(environ, review_registry), review_registry)

        track_send = None
        if environ.get("T6_DATABASE"):
            from t6.projects.registry.sqlite import SqliteProjectRegistry
            from t6.apps.worker.linked_chats import LinkedChats
            track_send = LinkedChats(SqliteProjectRegistry(environ["T6_DATABASE"]), gateway).track_send
        is_linked, hold, is_held = None, None, None
        if environ.get("T6_DATABASE"):
            # Review activity on a Frame.io project no show holds waits in the t6 database (this worker opens it)
            # and one operator card per project asks for the show (#272).
            from t6.integrations.frameio.hold import HeldActivity
            from t6.projects.registry.sqlite import SqliteProjectRegistry
            from t6.apps.worker.review_hold import HoldUnlinked

            held = HeldActivity(SqliteProjectRegistry(environ["T6_DATABASE"]))
            is_linked, is_held = target.linked, held.has
            hold = HoldUnlinked(held, operator.offer_frameio_link)
        coordinators = review_coordinators(environ, review_media_links(environ, review_registry))
        review = ReviewMessage(
            GatewayClient(HttpTransport(gateway_url), gateway_secret),
            chat,
            topic,
            lambda request: ask(queue, request, timeout=review_ask_seconds(request)),
            target=target,
            version=review_registry.review_version,
            track_send=track_send,
            is_linked=is_linked,
            hold=hold,
            is_held=is_held,
            coordinators=coordinators,
        )
        handlers.update(review.handlers())
    if environ.get("T6_DATABASE"):
        handlers["booking.calendar_sync"] = booking_calendar_handler(environ)
        handlers.update(inbound_calendar_handlers(environ))
        handlers.update(sharing_calendar_handlers(environ))
        if environ.get("T6_PREVIEW_SIGNING_KEY"):
            handlers["project_start.preview"] = project_start_handler(environ)
            handlers["project_start.apply"] = project_start_apply_handler(environ, QueueFrameioWriter(QueueClient(transport, settings.secret)))
        else:
            print(
                "t6.worker: `project start` plans are off: set T6_PREVIEW_SIGNING_KEY (the API's preview signing key) to turn them on",
                file=sys.stderr,
                flush=True,
            )
        if environ.get("T6_PREVIEW_SIGNING_KEY"):
            handlers.update(concerns_sheet_handlers(environ))
        else:
            print(
                "t6.worker: the Concerns sheet's Submit is off: set T6_PREVIEW_SIGNING_KEY (the API's preview signing key) to turn it on",
                file=sys.stderr,
                flush=True,
            )
        if environ.get("T6_CRM_SHEET_ID"):
            try:
                handlers.update(crm_sheet_log_handlers(environ))
            except (OSError, ValueError) as error:
                raise ConfigError(str(error)) from error
        read_url, read_secret = (environ.get("T6_FRAMEIO_READ_URL") or "").strip(), environ.get("T6_FRAMEIO_READ_SECRET") or ""
        if read_url and read_secret:
            handlers[JobKind.FRAMEIO_FILE_VERSIONED.value] = file_versions_handler(environ)
        else:
            print(
                "t6.worker: Versions from Frame.io events are off: set T6_FRAMEIO_READ_URL and T6_FRAMEIO_READ_SECRET "
                "(the Frame.io worker's read API) to turn them on",
                file=sys.stderr,
                flush=True,
            )
    if environ.get('T6_DATABASE') and token:
        handlers.update(list_ledger_handlers(environ, token))
    elif settings.queue == 'main':
        print('t6.worker: the Notion ledger of a closed list (list.ledger) is off: set T6_DATABASE and T6_NOTION_TOKEN to turn it on', file=sys.stderr, flush=True)
    if environ.get('T6_DATABASE') and (environ.get('T6_LLM_CONFIG') or environ.get('T6_DRIVE_RECORDING_CHAT_ID')):
        import json
        from t6.drives.capture import CaptureResolver
        from t6.integrations.llm.config import ConfigError, LLMConfig, decisions_from
        from t6.integrations.llm.drive_photo_match import PHOTO_MATCH
        from t6.projects.registry.sqlite import SqliteProjectRegistry

        capture_config: dict[str, Any] = {}
        photo_provider = None
        if environ.get('T6_LLM_CONFIG'):
            with open(environ['T6_LLM_CONFIG'], encoding='utf-8') as file:
                capture_config = json.load(file)
            photo_config = LLMConfig.from_mapping(capture_config['llm'])
            try:
                photo_provider = photo_config.provider_for(PHOTO_MATCH.prompt_tag, env=environ)
            except ConfigError:
                pass  # Captures still reach the Inbox when vision is not configured.
        capture_registry = SqliteProjectRegistry(environ['T6_DATABASE'])
        resolver = CaptureResolver(capture_registry,
                                   photo_provider,
                                   decisions=decisions_from(capture_config['decisions'], environ) if 'decisions' in capture_config else None,
                                   environ=environ, debug=debug_notifier(environ, capture_registry))
        handlers['drive.capture.resolve'] = resolver.handle
        handlers['drive.capture.debug'] = resolver.refresh_debug
        if gateway_url and gateway_secret:
            from t6.drives.notifications import ItemNotifier, KIND
            notifications = ItemNotifier(capture_registry, GatewayClient(HttpTransport(gateway_url), gateway_secret), environ)
            handlers[KIND] = notifications.handle
    return {"main": handlers} if handlers else {}


def list_ledger_handlers(environ: Mapping[str, str], token: str) -> dict[str, Handler]:
    """`list.ledger` (an internal job queued when a list closes, #745): writes the list to Notion. It opens the t6 database, so it is the main worker's."""
    from t6.integrations.notion import NotionClient, NotionSource
    from t6.projects.registry.sqlite import SqliteProjectRegistry
    from t6.apps.worker.list_ledger import KIND, list_ledger_handler

    return {KIND: list_ledger_handler(SqliteProjectRegistry(environ['T6_DATABASE']), NotionSource(lambda: NotionClient(token)))}


def debug_notifier(environ: Mapping[str, str], registry: Any) -> Any:
    """The Drive debug topic (`T6_DRIVE_DEBUG_CHAT_ID`, `T6_DRIVE_DEBUG_TOPIC_ID`, `T6_DRIVE_DEBUG` on|off), or None.

    It needs the gateway settings too. Without `T6_DRIVE_DEBUG` it is on exactly while practice mode is on.
    """
    from t6.drives.debug import DebugNotifier
    from t6.drives.practice import practice_mode

    chat, topic = _whole_number(environ, 'T6_DRIVE_DEBUG_CHAT_ID', required=False), _whole_number(environ, 'T6_DRIVE_DEBUG_TOPIC_ID', required=False)
    switch = (environ.get('T6_DRIVE_DEBUG') or '').strip().lower()
    if switch not in ('', 'on', 'off'):
        raise ConfigError(f"T6_DRIVE_DEBUG must be on or off, got {switch!r}")
    url, secret = environ.get('T6_GATEWAY_URL'), environ.get('T6_GATEWAY_SECRET')
    if chat is None or not (url and secret) or switch == 'off':
        return None
    enabled = (lambda: True) if switch == 'on' else (lambda: practice_mode(registry))
    return DebugNotifier(registry, GatewayClient(HttpTransport(url), secret), chat, topic, enabled)


def file_versions_handler(environ: Mapping[str, str]) -> Handler:
    """`frameio.file_versioned`: records a Version for a file landing in a Deliverable's T6 Frame.io folder (#265).

    It opens the t6 database, so it is the main worker's. The folder of the file comes from the Frame.io worker's
    read API (`T6_FRAMEIO_READ_URL`, `T6_FRAMEIO_READ_SECRET`); the caller registers it only when both are set.
    """
    from t6.integrations.frameio.client import FrameioReader
    from t6.integrations.frameio.file_versions import FrameioFileVersions
    from t6.projects.registry.sqlite import SqliteProjectRegistry

    reader = FrameioReader(HttpTransport(environ["T6_FRAMEIO_READ_URL"].strip(), timeout=60), environ["T6_FRAMEIO_READ_SECRET"])

    def handle(job: WorkerJob) -> JsonValue:
        return FrameioFileVersions(SqliteProjectRegistry(environ["T6_DATABASE"]), reader).handle(job)

    return handle


def project_start_handler(environ: Mapping[str, str]) -> Handler:
    """`project_start.preview` (an internal job): builds the plan of a `project start` and answers with its Preview.

    It opens the t6 database, so it is the main worker's. The Project Type comes from Notion (`T6_NOTION_TOKEN`);
    the Preview token is signed with `T6_PREVIEW_SIGNING_KEY`, the API's key.
    """
    from t6.preview import PreviewTokens
    from t6.projects.start import ProjectStartStore
    from t6.projects.registry.sqlite import SqliteProjectRegistry

    def project_type(page: str) -> str | None:
        token = environ.get("T6_NOTION_TOKEN")
        if not token:
            raise ValueError("missing environment variable: T6_NOTION_TOKEN (the plan reads the Project Type)")
        from t6.integrations.notion import NotionClient, NotionError, NotionSource
        from t6.integrations.notion.generated import ProjectsRow

        notion = NotionSource(lambda: NotionClient(token))
        try:
            return ProjectsRow.from_page(notion.retrieve_page(page)).project_type
        except NotionError as error:
            raise ValueError(f"could not read the Project Type from Notion: {error}") from error

    def project_name(page: str) -> str | None:
        token = environ.get("T6_NOTION_TOKEN")
        if not token:
            raise ValueError("missing environment variable: T6_NOTION_TOKEN (the plan reads the Project name for Frame.io)")
        from t6.integrations.notion import NotionClient, NotionError, NotionSource
        from t6.integrations.notion.generated import ProjectsRow

        notion = NotionSource(lambda: NotionClient(token))
        try:
            return ProjectsRow.from_page(notion.retrieve_page(page)).name
        except NotionError as error:
            raise ValueError(f"could not read the Project name from Notion: {error}") from error

    store = ProjectStartStore(SqliteProjectRegistry(environ["T6_DATABASE"]), PreviewTokens(environ["T6_PREVIEW_SIGNING_KEY"]), project_type, project_name)
    return lambda job: store.run_preview(job.payload)


def project_start_apply_handler(environ: Mapping[str, str], frameio: FrameioProjectWriter) -> Handler:
    """`project_start.apply` (an internal job, queued when the Approval of a waiting Start is granted): applies the Start.

    It opens the t6 database, so it is the main worker's, and it asks the Frame.io worker through the `frameio` queue
    (the main worker's own grant, as for review asks). The plan is not read again from Notion: the confirmed plan
    carries the Project Type's template and the Project's name.
    """
    from t6.preview import PreviewTokens
    from t6.projects.start import ProjectStartStore
    from t6.projects.registry.sqlite import SqliteProjectRegistry

    store = ProjectStartStore(SqliteProjectRegistry(environ["T6_DATABASE"]), PreviewTokens(environ["T6_PREVIEW_SIGNING_KEY"]))
    return lambda job: store.run_apply(job.payload, frameio)


def concerns_sheet_handlers(environ: Mapping[str, str]) -> dict[str, Handler]:
    """`sheets.concerns_submit` (the edge's signed Submit from the Concerns sheet, #735).

    After the rows it pushes a fresh export when `T6_CONCERNS_EXPORT_URL` and `T6_CONCERNS_EXPORT_PUSH_SECRET` are set. Project and Person names
    in the export come from Notion with `T6_NOTION_TOKEN`; without it they are blank.
    """
    from t6.concerns.export import concerns_export_from_env
    from t6.concerns.sheet import ConcernsSheetSubmit
    from t6.integrations.google.names import notion_names
    from t6.preview import PreviewTokens
    from t6.projects.registry.sqlite import SqliteProjectRegistry

    registry = SqliteProjectRegistry(environ["T6_DATABASE"])
    names = notion_names(environ, registry, "the export carries Project and Person names") if environ.get("T6_NOTION_TOKEN") else None
    return ConcernsSheetSubmit(registry, PreviewTokens(environ["T6_PREVIEW_SIGNING_KEY"]), concerns_export_from_env(environ), names).handlers()


def crm_sheet_log_handlers(environ: Mapping[str, str]) -> dict[str, Handler]:
    """`sheets.crm_log` (Import and Refresh of the CRM Sheet's Log tab, #925); none without the service account key."""
    from t6.projects.registry.sqlite import SqliteProjectRegistry
    from t6.studios.config import card_settings, crm_source
    from t6.studios.sheet_log import CrmSheetLog
    from t6.studios.sheet_writer import configured_writer

    writer = configured_writer(environ)
    if writer is None:
        return {}

    def source() -> SheetSource:
        found = crm_source(environ)  # a new one per read: a source keeps the rows it first read
        assert found is not None
        return found

    return CrmSheetLog(SqliteProjectRegistry(environ["T6_DATABASE"]), source, writer, bills_on=card_settings(environ).bills_on).handlers()


def booking_calendar_handler(environ: Mapping[str, str]) -> Handler:
    """`booking.calendar_sync` (an internal job): writes Booking events to the Bay calendars when they are set up.

    With no calendar configured the job finishes with a result that says so. The event content needs
    the Project's and the Person's names, so calendars without `T6_NOTION_TOKEN` are a `ConfigError`.
    """
    from t6.integrations.google.sync import Names, calendar_handler
    from t6.projects.registry.sqlite import SqliteProjectRegistry

    def names(registry: SqliteProjectRegistry) -> Names:
        from t6.integrations.google.names import notion_names

        return notion_names(environ, registry, "the calendar events carry Project and Person names")

    try:
        return calendar_handler(environ, lambda: SqliteProjectRegistry(environ["T6_DATABASE"]), names)
    except ValueError as error:
        raise ConfigError(str(error)) from error


def inbound_calendar_handlers(environ: Mapping[str, str]) -> dict[str, Handler]:
    """`google.calendar_changed` (the edge's notification job) and `google.renew_channels` (an internal daily job).

    Both finish with a result that says so when the Bay calendars, the credential, `T6_GOOGLE_NOTIFY_URL` or
    `T6_GOOGLE_CHANNEL_TOKEN` is missing. The names and emails come from Notion, so `T6_NOTION_TOKEN` is required with them.
    """
    from t6.integrations.google.inbound import inbound_handlers
    from t6.projects.registry.sqlite import SqliteProjectRegistry

    def names(registry: SqliteProjectRegistry) -> object:
        from t6.integrations.google.names import notion_names

        return notion_names(environ, registry, "inbound calendar edits map the editor's email to a Person")

    try:
        return inbound_handlers(environ, lambda: SqliteProjectRegistry(environ["T6_DATABASE"]), names)
    except ValueError as error:
        raise ConfigError(str(error)) from error


def sharing_calendar_handlers(environ: Mapping[str, str]) -> dict[str, Handler]:
    """`booking.calendar_sharing` (queued by `person grant` and `person revoke` for `bookings`) and `google.reconcile_sharing` (daily, internal).

    Both finish with a result that says so when the Bay calendars or the credential is missing. The emails come from
    Notion, so `T6_NOTION_TOKEN` is required with them.
    """
    from t6.integrations.google.sharing import sharing_handlers
    from t6.projects.registry.sqlite import SqliteProjectRegistry

    def identities(registry: SqliteProjectRegistry) -> object:
        from t6.integrations.google.names import notion_names

        return notion_names(environ, registry, "calendar sharing maps a Person to a Google email")

    try:
        return sharing_handlers(environ, lambda: SqliteProjectRegistry(environ["T6_DATABASE"]), identities)
    except ValueError as error:
        raise ConfigError(str(error)) from error


def mirror_data_sources_from_env(environ: Mapping[str, str]) -> dict[str, DataSourceConfig]:
    """Load configured data source IDs and max-age settings for the main worker's Notion mirror."""
    from t6.apps.cli import DataSourceConfig
    from t6.apps.server.verbs import read_data_source_configs_from_env

    configs: dict[str, DataSourceConfig] = read_data_source_configs_from_env(environ)
    for key, env_name in (
        ("projects", "T6_NOTION_PROJECTS_DATA_SOURCE"),
        ("contacts", "T6_NOTION_CONTACTS_DATA_SOURCE"),
        ("job_orders", "T6_NOTION_JOB_ORDERS_DATA_SOURCE"),
        ("deliverables", "T6_NOTION_DELIVERABLES_DATA_SOURCE"),
    ):
        if key not in configs:
            value = (environ.get(env_name) or "").strip()
            if value:
                configs[key] = DataSourceConfig(id=value)
    return configs


def mirror_writer_from_env(environ: Mapping[str, str]) -> MirrorWriter | None:
    """Create the main worker's shared `MirrorWriter`, or None if mirror is disabled/unconfigured."""
    from t6.integrations.notion import MirrorWriter, mirror_db_path

    path = mirror_db_path(environ)
    if path is None:
        return None
    if not environ.get("T6_NOTION_TOKEN"):
        return None
    if not mirror_data_sources_from_env(environ):
        return None
    return MirrorWriter(path)


def mirror_syncer_from_env(
    environ: Mapping[str, str], *, writer: MirrorWriter | None = None
) -> MirrorSyncer | None:
    """Create the main worker's `MirrorSyncer`, or None if mirror is disabled/unconfigured."""
    from t6.integrations.notion import (
        MIN_REQUEST_INTERVAL_SECONDS,
        MirrorSyncer,
        MirrorWriter,
        NotionClient,
        NotionSource,
        RequestPacer,
        mirror_db_path,
    )

    path = mirror_db_path(environ)
    if path is None:
        return None
    token = environ.get("T6_NOTION_TOKEN")
    if not token:
        return None
    configs = mirror_data_sources_from_env(environ)
    if not configs:
        return None
    pacer = RequestPacer(MIN_REQUEST_INTERVAL_SECONDS)
    active_writer = writer if writer is not None else MirrorWriter(path)
    notion = NotionSource(lambda: NotionClient(token), pacer=pacer)
    return MirrorSyncer(active_writer, notion, configs, enabled_sources=None, pacer=pacer)


def review_coordinators(environ: Mapping[str, str], links: MediaLinks) -> Callable[[str], tuple[str, ...]] | None:
    """The `@handle` lookup of the review message (#547): needs the Notion token and the Projects and Contacts data
    sources. It reads the local Notion mirror when there is one (and live Notion for a page the mirror lacks)."""
    token = environ.get("T6_NOTION_TOKEN")
    projects, contacts = environ.get("T6_NOTION_PROJECTS_DATA_SOURCE"), environ.get("T6_NOTION_CONTACTS_DATA_SOURCE")
    if not (token and projects and contacts):
        return None
    from t6.integrations.notion import MirrorReader, NotionClient, NotionSource, mirror_db_path
    from t6.integrations.notion.reads import ContactReader, ProjectReader
    from t6.apps.worker.review_coordinators import ReviewCoordinators

    path, mirror = mirror_db_path(environ), None
    if path is not None:
        configs = mirror_data_sources_from_env(environ)
        mirror = MirrorReader(
            path, max_age_seconds={cfg.id: cfg.max_age_seconds for cfg in configs.values()},
            enabled_data_sources=[cfg.id for cfg in configs.values()],
        )
    source = NotionSource(lambda: NotionClient(token), mirror=mirror)
    return ReviewCoordinators(links, ProjectReader(source, projects), ContactReader(source, contacts))


def linked_chat_person_name(environ: Mapping[str, str]) -> Callable[[str], str | None] | None:
    """Resolve a Person's Notion page ID to their Contact name when `T6_NOTION_TOKEN` is set."""
    token = environ.get("T6_NOTION_TOKEN")
    if not token:
        return None
    from t6.integrations.notion import MirrorReader, NotionClient, NotionSource, mirror_db_path
    from t6.integrations.notion.reads import ContactReader

    path, mirror = mirror_db_path(environ), None
    if path is not None:
        configs = mirror_data_sources_from_env(environ)
        mirror = MirrorReader(
            path,
            max_age_seconds={cfg.id: cfg.max_age_seconds for cfg in configs.values()},
            enabled_data_sources=[cfg.id for cfg in configs.values()],
        )
    reader = ContactReader(
        NotionSource(lambda: NotionClient(token), mirror=mirror),
        environ.get("T6_NOTION_CONTACTS_DATA_SOURCE") or "",
    )
    return lambda page_id: reader.get(page_id).name


def review_media_links(environ: Mapping[str, str], registry: MediaLinks) -> MediaLinks:
    """Where the review message reads Media locations: the t6 database when `T6_DATABASE` is set.

    The queue server this worker polls is the VPS edge in production and has no
    registry, so only a worker without `T6_DATABASE` falls back to the HTTP route.
    """
    if not environ.get("T6_DATABASE"):
        return registry
    from t6.deliverables.media import DatabaseMediaLinks
    from t6.projects.registry.sqlite import SqliteProjectRegistry

    return DatabaseMediaLinks(SqliteProjectRegistry(environ["T6_DATABASE"]))


def frameio_backend(environ: Mapping[str, str]) -> tuple[Tokens, Run]:
    """The Frame.io worker's token store and API.

    The token store signs in to Adobe with the OAuth Web App credential in the
    environment and keeps the token in `T6_FRAMEIO_TOKEN_FILE`. With
    `T6_API_URL` (the t6 API on Sixto, not the queue server) and
    `T6_REGISTRY_READ_SECRET` (its read-only registry grant), used for this client
    only, the briefing feed finds each Frame.io project's Project in the API's
    Media locations; one without the other is a `ConfigError`. `T6_WORKER_SECRET`
    is not used for it. It writes nothing to Notion; without them the other reads
    still work.
    """
    names = ("T6_FRAMEIO_CLIENT_ID", "T6_FRAMEIO_CLIENT_SECRET", "T6_FRAMEIO_REDIRECT_URI", "T6_FRAMEIO_TOKEN_FILE")
    missing = [name for name in names if not environ.get(name)]
    if missing:
        raise ConfigError(f"missing environment variable: {', '.join(missing)}")
    if not environ["T6_FRAMEIO_REDIRECT_URI"].startswith("https://"):
        raise ConfigError("T6_FRAMEIO_REDIRECT_URI must be an https:// address (Adobe accepts no other)")
    from t6.integrations.frameio.tokens import AdobeTokens

    tokens = AdobeTokens(
        environ["T6_FRAMEIO_CLIENT_ID"],
        environ["T6_FRAMEIO_CLIENT_SECRET"],
        environ["T6_FRAMEIO_REDIRECT_URI"],
        Path(environ["T6_FRAMEIO_TOKEN_FILE"]),
    )

    from t6.apps.worker.registry import RegistryClient

    links = None
    feed = [name for name in ("T6_API_URL", "T6_REGISTRY_READ_SECRET") if environ.get(name)]
    if feed and len(feed) < 2:
        raise ConfigError("the briefing feed needs both T6_API_URL and T6_REGISTRY_READ_SECRET")
    if feed:
        links = RegistryClient(HttpTransport(environ["T6_API_URL"]), environ["T6_REGISTRY_READ_SECRET"])
    from t6.integrations.frameio.api import FrameioApi
    from t6.integrations.frameio.reads import FrameioReads

    from t6.integrations.frameio.reads import SHARE_CACHE_SECONDS, SHARE_SCAN_BUDGET_SECONDS, SHARE_SCAN_LIMIT
    from t6.integrations.frameio.share_comments import share_guest_names
    from t6.integrations.frameio.share_page import fetch_share_page

    reads = FrameioReads(
        FrameioApi(tokens),
        links,
        environ.get("T6_FRAMEIO_ACCOUNT_ID") or None,
        workspace_id=environ.get("T6_FRAMEIO_WORKSPACE_ID") or None,
        share_cache_seconds=_number_setting(environ, "T6_FRAMEIO_SHARE_CACHE_SECONDS", SHARE_CACHE_SECONDS, minimum=0),
        share_scan_limit=int(_number_setting(environ, "T6_FRAMEIO_SHARE_SCAN_LIMIT", SHARE_SCAN_LIMIT, minimum=1)),
        share_scan_budget_seconds=_number_setting(environ, "T6_FRAMEIO_SHARE_SCAN_BUDGET_SECONDS", SHARE_SCAN_BUDGET_SECONDS, minimum=1),
        page_fetch=fetch_share_page,
        share_names=share_guest_names,
    )
    return tokens, reads


def _number_setting(environ: Mapping[str, str], name: str, default: float, *, minimum: float) -> float:
    """A number from the environment, `default` when it is unset or empty, an error when it is below `minimum`."""
    raw = (environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        raise ConfigError(f"{name} must be a number, got {raw!r}") from None
    if not value >= minimum or value == float("inf"):
        raise ConfigError(f"{name} must be a number of at least {minimum:g}, got {raw!r}")
    return value


def frameio_worker(
    environ: Mapping[str, str], tokens: Tokens, run: Run, timers: ArmReviewTimer | None = None
) -> FrameioWorker:
    """The Frame.io worker, with its sign-in alert going to one Telegram chat through the gateway.

    `T6_FRAMEIO_ALERT_TOPIC` (optional) is the forum topic in that chat; unset means General.

    `timers` starts the review timers for the comments it reads (`main` builds it from the server settings).
    """
    names = ("T6_GATEWAY_URL", "T6_GATEWAY_SECRET", "T6_FRAMEIO_ALERT_CHAT")
    missing = [name for name in names if not environ.get(name)]
    if missing:
        raise ConfigError(f"missing environment variable: {', '.join(missing)}")
    try:
        chat = int(environ["T6_FRAMEIO_ALERT_CHAT"])
    except ValueError:
        raise ConfigError("T6_FRAMEIO_ALERT_CHAT must be a Telegram chat ID (a whole number)") from None
    topic = _whole_number(environ, "T6_FRAMEIO_ALERT_TOPIC", required=False)
    gateway = GatewayClient(HttpTransport(environ["T6_GATEWAY_URL"]), environ["T6_GATEWAY_SECRET"])

    def notify(text: str, key: str) -> None:
        gateway.notify(chat, html.escape(text, quote=False), [], key, topic)

    return FrameioWorker(tokens, run, notify, arm_review_timer=timers)


def read_api_server(environ: Mapping[str, str], frameio: FrameioWorker) -> ThreadingHTTPServer | None:
    """The Frame.io read API's server, or None when `T6_FRAMEIO_READ_BIND` is unset.

    It needs `T6_FRAMEIO_READ_SECRET` too. Bind it to the LAN or tailnet address, never a public one.
    """
    bind, secret = (environ.get("T6_FRAMEIO_READ_BIND") or "").strip(), environ.get("T6_FRAMEIO_READ_SECRET") or ""
    if not bind:
        return None
    host, _, port = bind.rpartition(":")
    if not host or not port.isdigit():
        raise ConfigError("T6_FRAMEIO_READ_BIND must look like host:port, for example 100.64.0.2:8082")
    if not secret:
        raise ConfigError("missing environment variable: T6_FRAMEIO_READ_SECRET")
    return make_server((host, int(port)), ReadApi(frameio, secret).handle)


MAX_RETRY_SECONDS = 60.0
INTERNAL_POLL_SECONDS = 0.25
"""How often a worker with an internal client looks at the internal job table while it waits (#402)."""


def _wait_with_internal_checks(
    worker: Worker, stop: threading.Event, poll_seconds: float, clock: Callable[[], float]
) -> None:
    """Wait `poll_seconds`, running the internal jobs that fall due meanwhile; `stop` ends the wait at once."""
    from t6.projects.registry.core import RegistryUnavailable  # what the job table raises when the database is locked or gone

    deadline = clock() + poll_seconds
    while not stop.is_set():
        remaining = deadline - clock()
        if remaining <= 0:
            return
        if stop.wait(min(INTERNAL_POLL_SECONDS, remaining)):
            return
        try:
            while not stop.is_set() and worker.run_internal_once():
                pass
        except (OSError, URLError, RegistryUnavailable) as error:
            print(f"t6.worker: internal job table unreachable ({error}); waiting without checking it", file=sys.stderr, flush=True)
            stop.wait(max(0.0, deadline - clock()))
            return


def serve(
    worker: Worker,
    stop: threading.Event,
    poll_seconds: float,
    tick: Callable[[], None] | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    """Run jobs until `stop` is set; wait `poll_seconds` after an empty poll.

    A worker with an internal client looks at its job table every `INTERNAL_POLL_SECONDS`
    during that wait and runs what is due; the remote queue is still asked once per
    `poll_seconds` (#402).

    `tick` runs before every poll, so it runs at least once every `poll_seconds`
    plus the length of one job.

    When the queue server cannot be reached (it restarts during a deploy, or the
    network drops), the worker waits and tries again, doubling the wait from
    `poll_seconds` up to `MAX_RETRY_SECONDS`, instead of exiting. A refused
    secret (`QueueRejected`) still stops it: that needs an operator.
    """
    retry = 0.0
    while not stop.is_set():
        if tick is not None:
            tick()
        try:
            busy = worker.run_once()
        except (OSError, URLError) as error:
            retry = min(MAX_RETRY_SECONDS, retry * 2 if retry else max(poll_seconds, 1.0))
            print(f"t6.worker: queue unreachable ({error}); retrying in {retry:g}s", file=sys.stderr, flush=True)
            stop.wait(retry)
            continue
        retry = 0.0
        if not busy:
            if getattr(worker, "has_internal_client", False):
                _wait_with_internal_checks(worker, stop, poll_seconds, clock)
            else:
                stop.wait(poll_seconds)


def main(
    environ: Mapping[str, str] | None = None,
    handlers: Mapping[str, Mapping[str, Handler]] | None = None,
    transport: Transport | None = None,
    stop: threading.Event | None = None,
    frameio: FrameioWorker | None = None,
) -> int:
    """`frameio` replaces the Frame.io worker the environment would build (tests pass one on fakes)."""
    environ = os.environ if environ is None else environ
    tick: Callable[[], None] | None = None
    crm_cards_on = False
    read_api: ThreadingHTTPServer | None = None
    shared_mirror_writer: MirrorWriter | None = None
    try:
        try:
            settings = WorkerSettings.from_env(environ)
            transport = transport or HttpTransport(settings.server_url)
            if settings.queue == "main":
                from t6.studios.config import BILL_DAYS_VARIABLE, card_settings

                try:
                    crm = card_settings(environ)  # an unknown name in T6_CRM_LIVE_ROLES stops the start
                except ValueError as error:
                    raise ConfigError(str(error)) from error
                crm_cards_on = crm.on
                if crm.on and not crm.bills_on:
                    print(f't6.worker: bills are off: {BILL_DAYS_VARIABLE} is not set', file=sys.stderr, flush=True)
                shared_mirror_writer = mirror_writer_from_env(environ)
            table = (
                handlers
                if handlers is not None
                else {
                    **HANDLERS,
                    **configured_handlers(environ, settings, transport, mirror_writer=shared_mirror_writer),
                }
            )
            queue_handlers = table.get(settings.queue)
            api_client: WorkerQueue | None = None
            if settings.queue == 'transcribe':
                from t6.integrations.transcribe.worker import TranscribeQueue, configured
                transcribe_client = TranscribeQueue(transport, settings.secret)
                api_client = transcribe_client
                if handlers is None:
                    try:
                        queue_handlers = configured(environ, transcribe_client)
                    except (ValueError, ImportError) as error:
                        raise ConfigError(str(error)) from error
            if settings.queue == FRAMEIO_QUEUE and handlers is None:
                frameio = frameio or frameio_worker(
                    environ, *frameio_backend(environ), timers=ReviewTimerClient(transport, settings.secret).arm
                )
                queue_handlers, tick = frameio.handlers(), frameio.tick
                read_api = read_api_server(environ, frameio)
            if not queue_handlers and settings.queue == "main" and environ.get("T6_DATABASE"):
                queue_handlers = {}
            if queue_handlers is None or (not queue_handlers and not (settings.queue == "main" and environ.get("T6_DATABASE"))):
                raise ConfigError(f"no handler is registered for queue {settings.queue!r}")
        except ConfigError as error:
            print(f"t6.worker: {error}", file=sys.stderr)
            return 2
        if stop is None:
            stop = threading.Event()
            for signum in (signal.SIGTERM, signal.SIGINT):
                signal.signal(signum, lambda _signum, _frame: stop.set())
        client = api_client if api_client is not None else QueueClient(transport, settings.secret)
        internal_client = None
        if settings.queue == 'main' and environ.get("T6_DATABASE"):
            from t6.apps.worker.internal_queue import InternalJobQueue, InternalQueueClient

            internal_client = InternalQueueClient(InternalJobQueue(environ["T6_DATABASE"]))
        if internal_client is not None and settings.queue == "main":
            from t6.projects.registry.sqlite import SqliteProjectRegistry

            def concern_silence(job: WorkerJob) -> bool:
                return True  # A Concern never goes quiet or expires: acknowledge a legacy job and change nothing.
            def concern_pm_close(job: WorkerJob) -> bool:
                return True  # Pending closes wait for the Monday autoscan (#639): acknowledge a legacy timer job and change nothing.
            from t6.integrations.frameio.share_views import DeliveryShareViews, share_viewed_handler

            share_viewed = share_viewed_handler(DeliveryShareViews(SqliteProjectRegistry(environ["T6_DATABASE"])))
            queue_handlers = {**queue_handlers, "concern_silence": concern_silence, "concern_pm_close": concern_pm_close,
                              JobKind.FRAMEIO_SHARE_VIEWED.value: share_viewed}
            def unavailable_abang_nudge(job: WorkerJob) -> bool:
                raise RuntimeError('Abang nudge needs a configured gateway')
            def unavailable_subscriptions(job: WorkerJob) -> bool:
                raise RuntimeError('Chat subscriptions need a configured gateway')
            def unavailable_chat_link_notice(job: WorkerJob) -> bool:
                raise RuntimeError('Chat link notice needs a configured gateway')
            def unavailable_chat_link_reminder(job: WorkerJob) -> bool:
                raise RuntimeError('Chat link reminder needs a configured gateway')
            queue_handlers = {
                **queue_handlers,
                "abang_nudge": unavailable_abang_nudge,
                "chat_subscriptions": unavailable_subscriptions,
                "chat_link_notice": unavailable_chat_link_notice,
                "chat_link_reminder": unavailable_chat_link_reminder,
            }
        if settings.queue == 'main' and environ.get('T6_DATABASE'):
            from t6.drives.practice import apply_live_setting
            from t6.projects.registry.sqlite import SqliteProjectRegistry

            apply_live_setting(SqliteProjectRegistry(environ['T6_DATABASE']), environ)  # ADR 0010: before the nightly reload is scheduled
        if settings.queue == "main" and environ.get("T6_DATABASE") and JobKind.PRIVACY_REGISTRY_REBUILD.value in queue_handlers:
            from t6.apps.ops.privacy_build import schedule_daily_rebuild
            from t6.projects.registry.sqlite import SqliteProjectRegistry
            from t6.apps.worker.internal_queue import InternalJobQueue

            schedule_daily_rebuild(InternalJobQueue(SqliteProjectRegistry(environ["T6_DATABASE"])))
        if settings.queue == 'main' and environ.get('T6_DATABASE') and environ.get('T6_DRIVE_PROJECT_SPREADSHEET_ID'):
            from t6.drives.nightly import NightlyReload
            from t6.preview import PreviewTokens
            from t6.projects.registry.sqlite import SqliteProjectRegistry
            from t6.apps.worker.internal_queue import InternalJobQueue

            if not environ.get('T6_PREVIEW_SIGNING_KEY'):
                raise ConfigError('missing environment variable: T6_PREVIEW_SIGNING_KEY')
            drive_registry = SqliteProjectRegistry(environ['T6_DATABASE'])
            nightly = NightlyReload(drive_registry, PreviewTokens(environ['T6_PREVIEW_SIGNING_KEY']),
                                    InternalJobQueue(drive_registry), environ=environ)
            nightly.schedule()
            queue_handlers = {**queue_handlers, 'drive.reload': nightly.handle}
        if settings.queue == "main" and environ.get("T6_DATABASE") and environ.get("T6_GATEWAY_URL") and environ.get("T6_GATEWAY_SECRET"):
            from t6.projects.registry.sqlite import SqliteProjectRegistry
            from t6.apps.worker.linked_chats import LinkedChats
            from t6.domain.studio_people import operator_ids
            from t6.apps.worker.gateway import GatewayRejected
            from urllib.error import URLError

            linked = LinkedChats(
                SqliteProjectRegistry(environ["T6_DATABASE"]),
                GatewayClient(HttpTransport(environ["T6_GATEWAY_URL"]), environ["T6_GATEWAY_SECRET"]),
                operator_ids(environ),
                person_name=linked_chat_person_name(environ),
            )
            queue_handlers = {
                **queue_handlers,
                "abang_nudge": linked.nudge,
                "chat_subscriptions": linked.replace_subscriptions,
                "chat_link_notice": linked.chat_link_notice,
                "chat_link_reminder": linked.remind_chat_link,
            }
            from t6.apps.worker.crm_asks import CrmAsks
            from t6.apps.worker.crm_cards import CrmCardDelivery

            card_gateway = GatewayClient(HttpTransport(environ["T6_GATEWAY_URL"]), environ["T6_GATEWAY_SECRET"])
            card_registry = SqliteProjectRegistry(environ["T6_DATABASE"])
            card_delivery = CrmCardDelivery(card_registry, card_gateway, on=crm_cards_on)
            queue_handlers = {**queue_handlers, **card_delivery.handlers(), **CrmAsks(card_registry, card_delivery, environ).handlers()}
            if environ.get('T6_DRIVE_CUSTODIAN_PERSON_ID') or environ.get('T6_DRIVE_DM_CHAT_ID'):
                from t6.drives.reminder import MorningReminder
                from t6.persons.person import People
                from t6.preview import PreviewTokens
                from t6.apps.worker.internal_queue import InternalJobQueue

                reminder_registry = SqliteProjectRegistry(environ['T6_DATABASE'])
                reminder = MorningReminder(People(reminder_registry, PreviewTokens('drive-reminder')),
                                           InternalJobQueue(reminder_registry),
                                           GatewayClient(HttpTransport(environ['T6_GATEWAY_URL']), environ['T6_GATEWAY_SECRET']),
                                           environ.get('T6_DRIVE_CUSTODIAN_PERSON_ID', ''), environ=environ)
                reminder.schedule()
                queue_handlers = {**queue_handlers, 'drive.reminder': reminder.handle}
            if environ.get('T6_CRM_SHEET_ID') and environ.get('T6_CRM_DEFAULT_OWNER_PERSON_ID') and environ.get('T6_NOTION_TOKEN') \
                    and environ.get('T6_NOTION_PROJECTS_DATA_SOURCE'):
                from t6.studios.config import card_settings, crm_roles, crm_source
                from t6.studios.reminder import KIND as CRM_REMINDER, CrmReminder, read_leads
                from t6.integrations.notion import NotionClient, NotionError, NotionSource
                from t6.integrations.notion.generated import ProjectsRow
                from t6.integrations.notion.reads import ProjectReader
                from t6.persons.person import People
                from t6.preview import PreviewTokens
                from t6.apps.worker.internal_queue import InternalJobQueue

                try:
                    crm_sheet = crm_source(environ)
                    crm_role_holders = crm_roles(environ)
                except (OSError, ValueError) as error:
                    print(f"t6.worker: {error}", file=sys.stderr)
                    return 2
                crm_registry = SqliteProjectRegistry(environ['T6_DATABASE'])
                crm_people = People(crm_registry, PreviewTokens('crm-reminder'))
                owner = crm_people.get(environ['T6_CRM_DEFAULT_OWNER_PERSON_ID']) if crm_sheet is not None else None
                if crm_sheet is not None and (owner is None or not owner['active'] or not owner['telegram_id'] or int(owner['telegram_id']) <= 0):
                    print('t6.worker: T6_CRM_DEFAULT_OWNER_PERSON_ID must name an active Person with a Telegram ID', file=sys.stderr)
                    return 2
                crm_trial = (environ.get('T6_CRM_DM_TRIAL_PERSON_ID') or '').strip() or None
                tester = crm_people.get(crm_trial) if crm_sheet is not None and crm_trial is not None else None
                if crm_sheet is not None and crm_trial is not None and (tester is None or not tester['active'] or not tester['telegram_id'] or int(tester['telegram_id']) <= 0):
                    print('t6.worker: T6_CRM_DM_TRIAL_PERSON_ID must name an active Person with a Telegram ID', file=sys.stderr)
                    return 2
                crm_notion = NotionSource(lambda: NotionClient(environ['T6_NOTION_TOKEN']))
                crm_projects = ProjectReader(crm_notion, environ['T6_NOTION_PROJECTS_DATA_SOURCE'])
                crm_contact_name = linked_chat_person_name(environ)

                def crm_name(person_id: str) -> str | None:
                    person = crm_people.get(person_id)
                    page = next((b['page_id'] for b in person['bindings'] if b['active']), None) if person else None
                    if page is None or crm_contact_name is None:
                        return None
                    try:
                        return crm_contact_name(page)
                    except NotionError:
                        return None

                def crm_project_name(project_id: str) -> str | None:
                    project = crm_registry.get(project_id)
                    try:
                        return ProjectsRow.from_page(crm_notion.retrieve_page(project.notion_page)).name or None if project and project.notion_page else None
                    except NotionError:
                        return None

                if crm_sheet is not None:
                    crm_reminder = CrmReminder(crm_people, InternalJobQueue(crm_registry),
                                               GatewayClient(HttpTransport(environ['T6_GATEWAY_URL']), environ['T6_GATEWAY_SECRET']),
                                               environ['T6_CRM_DEFAULT_OWNER_PERSON_ID'],
                                               lambda: read_leads(crm_registry, crm_projects.list()), crm_name,
                                               roles=crm_role_holders, project_name=crm_project_name, trial_person=crm_trial,
                                               cards=card_settings(environ))
                    crm_reminder.schedule()
                    queue_handlers = {**queue_handlers, CRM_REMINDER: crm_reminder.handle}
            from t6.apps.worker.list_history import ListHistoryDMs
            from t6.apps.server.app import _positive_seconds
            from t6.apps.worker.lists import ListCopies

            list_copies = ListCopies(
                SqliteProjectRegistry(environ["T6_DATABASE"]),
                GatewayClient(HttpTransport(environ["T6_GATEWAY_URL"]), environ["T6_GATEWAY_SECRET"]),
                list_limit(environ),
                (environ.get("T6_TELEGRAM_BOT_USERNAME") or "").strip(),
                _positive_seconds(environ, "T6_LIST_LINK_TTL_SECONDS", 7 * 24 * 3600.0),
            )

            history_notion = None
            if environ.get("T6_NOTION_TOKEN"):
                from t6.integrations.notion import NotionClient, NotionSource

                history_token = environ["T6_NOTION_TOKEN"]
                history_notion = NotionSource(lambda: NotionClient(history_token))
            list_history = ListHistoryDMs(list_copies.registry, list_copies.gateway, history_notion)

            from t6.apps.worker.list_index import ListMenus

            list_menus = ListMenus(
                SqliteProjectRegistry(environ["T6_DATABASE"]),
                GatewayClient(HttpTransport(environ["T6_GATEWAY_URL"]), environ["T6_GATEWAY_SECRET"]),
                list_index_settings(environ),
                (environ.get("T6_TELEGRAM_BOT_USERNAME") or "").strip(),
            )

            def linked_tick() -> None:
                try:
                    linked.tick()
                    list_copies.tick()
                    list_history.tick()
                    list_menus.tick()
                except (OSError, URLError, GatewayRejected):
                    pass  # Retry on the next worker poll.
            tick = linked_tick
        if settings.queue == "main":
            from t6.studios.config import missing_key_warning

            if (warning := missing_key_warning(environ)) is not None:
                print(f"t6.worker: {warning}", file=sys.stderr)
        if settings.queue == "main" and environ.get("T6_CRM_SHEET_ID") and environ.get("T6_NOTION_TOKEN"):
            from t6.studios.sheet_sync import install as install_crm_sheet
            from t6.integrations.notion import NotionClient, NotionError, NotionSource
            from t6.integrations.notion.generated import ProjectsRow

            crm_notion = NotionSource(lambda: NotionClient(environ["T6_NOTION_TOKEN"]))

            def crm_page(page: str) -> tuple[str, str] | None:
                try:
                    row = ProjectsRow.from_page(crm_notion.retrieve_page(page))
                except NotionError as error:
                    if error.status == 404:
                        return None
                    raise
                return row.name or "", row.status or ""

            try:
                queue_handlers = install_crm_sheet(queue_handlers, environ, crm_page,
                                                   status_property=ProjectsRow.notion_id("status") or "")
            except (OSError, ValueError) as error:
                print(f"t6.worker: {error}", file=sys.stderr)
                return 2
        if settings.queue == "main":
            mirror_syncer = mirror_syncer_from_env(environ, writer=shared_mirror_writer)
            if mirror_syncer is not None:
                def run_mirror_tick() -> None:
                    try:
                        mirror_syncer.tick()
                    except Exception as error:
                        print(
                            f"t6.worker: mirror tick failed ({type(error).__name__})",
                            file=sys.stderr,
                            flush=True,
                        )

                if tick is not None:
                    prev_tick = tick

                    def combined_tick() -> None:
                        prev_tick()
                        run_mirror_tick()

                    tick = combined_tick
                else:
                    tick = run_mirror_tick
        if read_api is not None:
            threading.Thread(target=read_api.serve_forever, daemon=True).start()
        try:
            lease = {"main": MAIN_LEASE_SECONDS, "frameio": FRAMEIO_LEASE_SECONDS}.get(settings.queue, 60.0)
            serve(
                Worker(client, settings.queue, queue_handlers, lease_seconds=lease, internal_client=internal_client),
                stop,
                settings.poll_seconds,
                tick,
            )
        finally:
            if read_api is not None:
                read_api.shutdown()
                read_api.server_close()
        return 0
    finally:
        if shared_mirror_writer is not None:
            shared_mirror_writer.close()


if __name__ == "__main__":
    sys.exit(main())
