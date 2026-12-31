"""`python -m t6.apps.server`: run the webhook server from environment variables."""

from __future__ import annotations

import os
import secrets
import sys
import time
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

from t6.apps.crm_web.app import CrmWeb, CrmWebConfig
from t6.apps.ops.operator import ActionStore, OperatorService
from t6.persons.crm_sessions import CrmSessions
from t6.persons.person import People, signin_client
from t6.preview import PreviewTokens
from t6.projects.registry import SqliteProjectRegistry
from t6.apps.server.ai_agents import ai_agents_from_env
from t6.apps.server.autoscan import autoscan_at, run_forever
from t6.apps.server.observe_schedule import observe_every, run_forever as observe_forever
from t6.apps.server.app import Request, Response, ServerConfig, WebhookApp
from t6.apps.server.http import serve
from t6.apps.server.queue import JobQueue
from t6.apps.server.routes import load_routes
from t6.apps.server.llm import service_from_env
from t6.apps.server.verbs import (
    PrivacyList,
    VerbAPI,
    read_config_from_env,
    read_data_source_configs_from_env,
    secrets_from_env,
    service_permissions_from_env,
)
from t6.apps.cli import DataSourceConfig, _open_notion
from t6.concerns.export import concerns_export_from_env
from t6.studios.config import card_settings
from t6.apps.server.http import PUBLIC_BODY_LIMITS, TAILNET_BODY_LIMITS, make_server
import threading


def _address(value: str) -> tuple[str, int]:
    host, _, port = value.rpartition(":")
    return host, int(port)


if TYPE_CHECKING:
    from t6.integrations.notion.mirror import MirrorReader


def mirror_reader_from_env(
    environ: Mapping[str, str], source_configs: Mapping[str, DataSourceConfig] | None = None
) -> MirrorReader | None:
    """Build a read-only `MirrorReader` for all configured sources when the mirror is active."""
    from t6.integrations.notion import MirrorReader, mirror_db_path

    path = mirror_db_path(environ)
    if path is None:
        return None
    if source_configs is None:
        source_configs = read_data_source_configs_from_env(environ)
    max_ages = {cfg.id: cfg.max_age_seconds for cfg in source_configs.values()}
    enabled = [cfg.id for cfg in source_configs.values()]
    return MirrorReader(path, max_age_seconds=max_ages, enabled_data_sources=enabled)


def main() -> int:
    environ = os.environ
    config = ServerConfig.from_env(environ)
    mode = environ.get("T6_SERVER_MODE", "full")
    if mode not in {"full", "edge"}:
        raise ValueError("T6_SERVER_MODE must be full or edge")
    crm_cards = card_settings(environ)  # an unknown name in T6_CRM_LIVE_ROLES stops the start
    if mode == "edge":
        filename = environ.get("T6_ROUTES_FILE", "")
        if not filename:
            raise ValueError("T6_ROUTES_FILE is required in edge mode")
        routes = load_routes(filename, environ)
        for route in routes:
            if not route.secret:
                print(f"Notion bootstrap: {route.path} serves verification handshakes only until its secret is configured", file=sys.stderr, flush=True)
        config = replace(config, edge_routes=routes)
    queue = JobQueue(environ.get("T6_QUEUE_DB", "t6-queue.sqlite"))
    registry = None if mode == "edge" else SqliteProjectRegistry(environ.get("T6_REGISTRY_DB", "t6-registry.sqlite"))
    inside = None
    if registry is not None:
        from t6.drives.practice import apply_live_setting

        apply_live_setting(registry, environ)  # ADR 0010: T6_DRIVE_LIVE, read once on start; reloads nothing
        # ADR 0006: work that starts inside T6 uses the job table in the t6 database, which the main worker polls.
        from t6.apps.server.handover import hand_over_inside_jobs
        from t6.apps.worker.internal_queue import InternalJobQueue

        inside = InternalJobQueue(registry)
        hand_over_inside_jobs(queue, inside, lambda line: print(line, file=sys.stderr, flush=True))
    ai_agents = ai_agents_from_env(environ)  # a bad entry stops the start
    crm_web = None if mode == "edge" else CrmWebConfig.from_env(environ, signin_client(environ))  # part of the settings stops the start
    signing_key = environ.get("T6_PREVIEW_SIGNING_KEY") or secrets.token_urlsafe(32)
    operator = None
    if registry is not None and config.operator_ids:
        store = ActionStore(environ.get("T6_OPERATOR_DB", "t6-operator.sqlite"))
        frameio = None
        read_url, read_secret = (environ.get("T6_FRAMEIO_READ_URL") or "").strip(), environ.get("T6_FRAMEIO_READ_SECRET") or ""
        if read_url and read_secret:  # the Link Frame.io project button reads the T6 account's projects through the Frame.io worker
            from t6.integrations.frameio.client import FrameioReader
            from t6.apps.worker.client import HttpTransport

            frameio = FrameioReader(HttpTransport(read_url, timeout=30), read_secret)
        operator = OperatorService(registry, store, config.operator_ids, people=People(registry, PreviewTokens(signing_key)), frameio=frameio, ttl=config.operator_ttl_seconds)
    app = WebhookApp(queue, config, on_notion_verification=lambda token: print(
        f"Notion verification token: {token}", file=sys.stderr, flush=True
    ), registry=registry, operator=operator, inside=inside, bills_on=crm_cards.bills_on)
    if registry is not None:
        sources, privacy_registry = read_config_from_env(environ)
        source_configs = read_data_source_configs_from_env(environ)
        mirror = mirror_reader_from_env(environ, source_configs)
        privacy_list = PrivacyList(environ['T6_READ_PRIVACY_REGISTRY'], privacy_registry, lambda line: print(line, file=sys.stderr, flush=True)) if privacy_registry is not None else None
        frameio_queue = None
        queue_url, queue_secret = (environ.get('T6_FRAMEIO_QUEUE_URL') or '').strip(), environ.get('T6_FRAMEIO_QUEUE_SECRET') or ''
        if queue_url and queue_secret:  # Project Start asks the Frame.io worker through the queue server the worker polls
            from t6.apps.worker.client import HttpTransport, QueueClient

            frameio_queue = QueueClient(HttpTransport(queue_url, timeout=30), queue_secret)
        api = VerbAPI(People(registry, PreviewTokens(signing_key),
                             service_permissions_from_env(environ)),
                      queue, secrets_from_env(environ), _open_notion, app,
                      llm_service=service_from_env(environ, privacy_list.current if privacy_list else None), data_sources=sources, privacy_registry=privacy_registry, privacy_list=privacy_list,
                      transcribe_rate=float(environ.get('T6_TRANSCRIBE_RATE', '0.4')),
                      frameio_timeout=float(environ.get('T6_FRAMEIO_WRITE_TIMEOUT_SECONDS', '60')), frameio_queue=frameio_queue,
                      translate_enabled=environ.get('T6_TRANSCRIPT_TRANSLATE', '').lower() == 'true',
                      concern_observe_closes=environ.get('T6_CONCERN_OBSERVE_CLOSES', '').strip().lower() in {'1', 'true', 'on', 'yes'},
                      request_log=lambda line: print(line, file=sys.stderr, flush=True),
                      mirror=mirror, concerns_export=concerns_export_from_env(environ), ai_agents=ai_agents, crm_cards=crm_cards)
        autoscan = autoscan_at(environ)
        if autoscan is not None and api.llm_service is not None:
            threading.Thread(target=run_forever, args=(api.autoscan, registry, autoscan), daemon=True).start()
        every = observe_every(environ)
        if every is not None:
            threading.Thread(target=observe_forever, args=(registry, every), daemon=True).start()
        def tailnet(request: Request) -> Response:
            if request.path.split("?", 1)[0].startswith("/v1/") or request.path.split("?", 1)[0] in {"/health", "/tap"}:
                return api(request)
            return app.tailnet(request)
        server = make_server(_address(environ.get("T6_TAILNET_BIND", "127.0.0.1:8081")), tailnet, body_limits=TAILNET_BODY_LIMITS)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        from t6.apps.server.panel import Panel, PanelConfig

        app.mount_panel(Panel(api, PanelConfig.from_env(environ), time.time))  # the lists panel (#749); a public path, so only here
        app.mount_crm_web(CrmWeb(crm_web, CrmSessions(api.people), api.person_name, time.time))  # spec #978
        make_server(_address(environ.get("T6_PUBLIC_BIND", "127.0.0.1:8080")), app.public, body_limits=PUBLIC_BODY_LIMITS).serve_forever()
        return 0
    serve(
        app,
        _address(environ.get("T6_PUBLIC_BIND", "127.0.0.1:8080")),
        _address(environ.get("T6_TAILNET_BIND", "127.0.0.1:8081")),
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
