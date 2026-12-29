"""JSON command-line interface for the shared library.

Every command prints one JSON document on stdout. Exit status: 0 for success,
1 when `schema-check` finds a problem or a registry command reports one (a page
that could not be registered, a classification that was refused), or when
`check-consumer` finds a violation; 2 when the command cannot run.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import date
import getpass
import hashlib
from collections.abc import Callable, Sequence
import json
import os
import sqlite3
from importlib import resources
from importlib.metadata import version
import math
from pathlib import Path
import sys
from typing import TYPE_CHECKING, Any
from pydantic import BaseModel

if TYPE_CHECKING:
    from t6.integrations.notion.source import NotionSource
    from t6.integrations.notion.sync import NotionClient

TOKEN_VARIABLE = "T6_NOTION_TOKEN"
REGISTRY_DB_VARIABLE = "T6_REGISTRY_DB"
DEFAULT_REGISTRY_DB = "t6-registry.sqlite"


def _open_notion(token: str) -> NotionClient:
    from t6.integrations.notion import NotionClient, RetryPolicy

    return NotionClient(token, retry=RetryPolicy())


def _notion_source(open_notion: Callable[[str], NotionClient], token: str) -> NotionSource:
    from t6.integrations.notion.source import NotionSource

    return NotionSource(lambda: open_notion(token))


def _fail(message: str, status: int = 2) -> int:
    print(json.dumps({"error": message}), file=sys.stderr)
    return status


DEFAULT_MIRROR_MAX_AGE_SECONDS = 300.0


@dataclass(frozen=True, slots=True)
class DataSourceConfig:
    """Configured Notion data source ID and optional mirror max-age override."""

    id: str
    max_age_seconds: float = DEFAULT_MIRROR_MAX_AGE_SECONDS


def read_data_source_configs(path: Path) -> dict[str, DataSourceConfig]:
    """Read `--data-sources` JSON mapping database key to string ID or `{id, max_age_seconds}`."""
    raw: Any = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("--data-sources must be a JSON object of database key to data source ID")
    configs: dict[str, DataSourceConfig] = {}
    for key, value in raw.items():
        if not isinstance(key, str) or not key.strip():
            raise ValueError("--data-sources keys must be non-empty strings")
        if isinstance(value, str):
            if not value.strip():
                raise ValueError(f"--data-sources entry {key!r} must be a non-empty string")
            configs[key] = DataSourceConfig(id=value)
        elif isinstance(value, dict):
            extra = set(value) - {"id", "max_age_seconds"}
            if extra:
                raise ValueError(f"--data-sources entry {key!r} has unexpected keys: {sorted(extra)}")
            ds_id = value.get("id")
            if not isinstance(ds_id, str) or not ds_id.strip():
                raise ValueError(f"--data-sources entry {key!r} must have a string 'id'")
            if "max_age_seconds" in value:
                max_age_raw = value["max_age_seconds"]
                if (
                    isinstance(max_age_raw, bool)
                    or not isinstance(max_age_raw, (int, float))
                    or not math.isfinite(float(max_age_raw))
                    or float(max_age_raw) <= 0
                ):
                    raise ValueError(f"--data-sources entry {key!r} max_age_seconds must be a positive number")
                configs[key] = DataSourceConfig(id=ds_id, max_age_seconds=float(max_age_raw))
            else:
                configs[key] = DataSourceConfig(id=ds_id)
        else:
            raise ValueError("--data-sources must be a JSON object of database key to data source ID")
    return configs


def _read_data_sources(path: Path) -> dict[str, str]:
    return {key: cfg.id for key, cfg in read_data_source_configs(path).items()}


def _cameras(
    args: argparse.Namespace, open_notion: Callable[[str], NotionClient]
) -> int:
    try:
        from t6.integrations.notion import NotionError
        from t6.integrations.notion.cameras import CameraInputError, get_cameras, update_camera
    except ImportError:
        return _fail("cameras needs the notion extra: pip install 't6[notion]'")
    token = os.environ.get(TOKEN_VARIABLE)
    if not token:
        return _fail(f"set {TOKEN_VARIABLE} to a Notion integration token")
    try:
        data_source_id = _read_data_sources(args.data_sources).get("cameras")
        if not data_source_id:
            return _fail("--data-sources has no 'cameras' entry")
        payload: Any = None
        if args.cameras_command == "update":
            text = args.json.read_text(encoding="utf-8") if args.json else sys.stdin.read()
            try:
                payload = json.loads(text)
            except json.JSONDecodeError as error:
                return _fail(f"update input is not valid JSON: {error}")
        notion = _notion_source(open_notion, token)
        if args.cameras_command == "get":
            result: Any = get_cameras(notion, data_source_id, page_id=args.page_id)
        else:
            result = update_camera(notion, data_source_id, args.page_id, payload)
    except (OSError, ValueError, NotionError) as error:  # CameraInputError is a ValueError
        return _fail(str(error))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def _open_registry(path: Path) -> Any:
    """The registry at `path`, or `None` when there is no file or it cannot be opened.

    A missing file is not created: an empty registry would make every page look
    unbound. The check reports `None` as an incomplete audit.
    """
    from t6.projects.registry import RegistryUnavailable, SqliteProjectRegistry

    if not path.is_file():
        return None
    try:
        return SqliteProjectRegistry(path)
    except RegistryUnavailable:
        return None


def _schema_check(
    args: argparse.Namespace, open_notion: Callable[[str], NotionClient]
) -> int:
    try:
        from t6.integrations.notion.schema import check_schema, fix_snapshot, load_snapshot
    except ImportError:
        return _fail("schema-check needs the notion extra: pip install 't6[notion]'")
    token = os.environ.get(TOKEN_VARIABLE)
    if not token:
        return _fail(f"set {TOKEN_VARIABLE} to a Notion integration token")
    try:
        snapshot = load_snapshot(args.snapshot)
        data_sources = _read_data_sources(args.data_sources)
        registry = _open_registry(args.registry_db)
        notion = _notion_source(open_notion, token)
        report = check_schema(notion, snapshot, data_sources, registry)
        if args.fix_snapshot:
            target = args.snapshot or Path(str(resources.files("t6.integrations.notion").joinpath("schema_snapshot.json")))
            try:
                fixed = fix_snapshot(snapshot, report)
            except ValueError as error:
                print(json.dumps(report, ensure_ascii=False, indent=2))
                return _fail(f"snapshot not changed: {error}", 1)
            target.write_text(json.dumps(fixed, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            report["snapshot_fixed"] = str(target)
            print(json.dumps(report, ensure_ascii=False, indent=2))
            return 0
    except (OSError, ValueError) as error:
        return _fail(str(error))
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


def _schema_snapshot(
    args: argparse.Namespace, open_notion: Callable[[str], NotionClient]
) -> int:
    try:
        from t6.integrations.notion import NotionError
        from t6.integrations.notion.schema import load_snapshot, refresh_snapshot
    except ImportError:
        return _fail("schema-snapshot needs the notion extra: pip install 't6[notion]'")
    token = os.environ.get(TOKEN_VARIABLE)
    if not token:
        return _fail(f"set {TOKEN_VARIABLE} to a Notion integration token")
    try:
        snapshot = load_snapshot(args.snapshot)
        data_sources = _read_data_sources(args.data_sources)
        notion = _notion_source(open_notion, token)
        refreshed = refresh_snapshot(notion, snapshot, data_sources)
        refreshed["captured"] = date.today().isoformat()
        args.out.write_text(json.dumps(refreshed, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except (OSError, ValueError, NotionError) as error:
        return _fail(str(error))
    return 0


def _migrate_people(args: argparse.Namespace, open_notion: Callable[..., Any]) -> int:
    import pwd
    from t6.integrations.notion.contacts import Contacts
    from t6.integrations.notion import NotionError
    from t6.persons.person import People
    from t6.preview import PreviewTokens
    from t6.projects.registry import SqliteProjectRegistry
    token = os.environ.get(TOKEN_VARIABLE)
    if not token:
        return _fail(f"set {TOKEN_VARIABLE} to a Notion integration token")
    if args.apply and not args.preview:
        return _fail("--apply needs --preview FILE")
    try:
        notion = _notion_source(open_notion, token)
        contacts = Contacts(notion, _read_data_sources(args.data_sources)["contacts"]).list(freshness="live")
        people = People(SqliteProjectRegistry(args.registry_db), PreviewTokens("migration"))
        digest = json.loads(args.preview.read_text(encoding="utf-8"))["digest"] if args.apply else None
        report = people.migrate(contacts, actor=pwd.getpwuid(os.getuid()).pw_name, apply=args.apply, digest=digest)
        if args.apply:
            from t6.domain.studio_people import operator_ids
            report['operator_seed'] = people.seed_operators(operator_ids())
    except (OSError, ValueError, KeyError, NotionError) as error:
        return _fail(str(error))
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0



def _migrate_job_orders(args: argparse.Namespace, open_notion: Callable[..., Any]) -> int:
    import pwd
    from t6.job_orders.job_order import JobOrderStore
    from t6.integrations.notion import NotionError
    from t6.integrations.notion.job_orders import JobOrders
    from t6.preview import PreviewTokens
    from t6.projects.registry import SqliteProjectRegistry
    token = os.environ.get(TOKEN_VARIABLE)
    if not token:
        return _fail(f"set {TOKEN_VARIABLE} to a Notion integration token")
    if args.apply and not args.preview:
        return _fail("--apply needs --preview FILE")
    try:
        notion = _notion_source(open_notion, token)
        orders = JobOrders(notion, _read_data_sources(args.data_sources)["job_orders"]).list(freshness="live")
        store = JobOrderStore(SqliteProjectRegistry(args.registry_db), PreviewTokens("migration"))
        digest = json.loads(args.preview.read_text(encoding="utf-8"))["digest"] if args.apply else None
        report = store.migrate(orders, actor=pwd.getpwuid(os.getuid()).pw_name, apply=args.apply, digest=digest)
    except (OSError, ValueError, KeyError, NotionError) as error:
        return _fail(str(error))
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0

def _migrate_media(args: argparse.Namespace) -> int:
    from t6.client import APIError, Client, Unavailable
    from t6.verbs import MediaMigrateInput, Refused, outcome_json
    try:
        result = Client().admin_media_migrate(MediaMigrateInput(idempotency_key=args.idempotency_key, confirm=args.confirm))
    except APIError as error:
        result = Refused(rule='api', reason=str(error))
    if isinstance(result, Unavailable):
        print(json.dumps({'outcome': 'unavailable', 'reason': result.reason, 'idempotency_key': result.idempotency_key}))
        return 1
    code, payload = outcome_json(result)
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return code


def _migrate_bays(args: argparse.Namespace, open_notion: Callable[..., Any]) -> int:
    import pwd
    from t6.bays.bay import BayStore
    from t6.integrations.notion import NotionError
    from t6.integrations.notion.generated import BaysRow
    from t6.integrations.notion.reads import is_live
    from t6.projects.registry import SqliteProjectRegistry
    token = os.environ.get(TOKEN_VARIABLE)
    if not token:
        return _fail(f"set {TOKEN_VARIABLE} to a Notion integration token")
    if args.apply and not args.preview:
        return _fail("--apply needs --preview FILE")
    try:
        notion = _notion_source(open_notion, token)
        rows = [BaysRow.from_page(page) for page in notion.query_data_source(_read_data_sources(args.data_sources)['bays'], freshness="live") if is_live(page)]
        if args.type:  # the Notion database also holds machines that are not Bays
            rows = [row for row in rows if args.type in row.type]
        digest = json.loads(args.preview.read_text(encoding='utf-8'))['digest'] if args.apply else None
        report = BayStore(SqliteProjectRegistry(args.registry_db)).migrate(rows, actor=pwd.getpwuid(os.getuid()).pw_name, apply=args.apply, digest=digest)
    except (OSError, ValueError, KeyError, NotionError) as error:
        return _fail(str(error))
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


def _privacy_denylist(path: Path) -> int:
    from t6.apps.ops.privacy_build import denylist
    from t6.apps.server.verbs import parse_privacy_registry
    try:
        registry = parse_privacy_registry(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError) as error:  # none of these messages quotes the file's content
        return _fail(str(error))
    names, left_out = denylist(registry)
    print(f"{len(names)} names kept; left out: {', '.join(f'{count} {reason}' for reason, count in left_out.items())}", file=sys.stderr)
    if not names:
        return _fail("the denylist is empty")
    print("\n".join(names))
    return 0


def _privacy_registry(args: argparse.Namespace, open_notion: Callable[..., Any]) -> int:
    import re
    if args.denylist_from:
        return _privacy_denylist(args.denylist_from)
    if args.data_sources is None:
        args.usage_error("the following arguments are required: --data-sources")
    from t6.integrations.notion import NotionError
    from t6.apps.ops.privacy_build import build, write
    token = os.environ.get(TOKEN_VARIABLE)
    if not token:
        return _fail(f"set {TOKEN_VARIABLE} to a Notion integration token")
    try:
        sources = _read_data_sources(args.data_sources)
        if not sources.get("studios") or not sources.get("projects"):
            return _fail("--data-sources needs 'studios' and 'projects' entries")
        notion = _notion_source(open_notion, token)
        payload = build(notion, sources)
        names = [*(person["name"] for person in payload["people"]), *(project["name"] for project in payload["projects"])]
        if args.output:
            write(args.output, payload)
        else:
            print(json.dumps(payload, ensure_ascii=False))
    except (OSError, ValueError, NotionError) as error:
        return _fail(str(error))
    print(f"{len(names)} names; {sum(len(name) < 4 for name in names)} shorter than 4 characters; "
          f"{sum(bool(re.fullmatch(r'[A-Za-z]{4,6}', name)) for name in names)} plain words of 4 to 6 letters", file=sys.stderr)
    return 0


def _calendar_resync(args: argparse.Namespace) -> int:
    from t6.bays.bay import BookingStore
    from t6.preview import PreviewTokens
    from t6.projects.registry import SqliteProjectRegistry
    try:
        queued = BookingStore(SqliteProjectRegistry(args.registry_db), PreviewTokens("calendar-resync")).resync_calendar()
    except (OSError, ValueError) as error:
        return _fail(str(error))
    print(json.dumps({"queued": queued}, indent=2))
    return 0


def _edge_queue(args: argparse.Namespace) -> int:
    """`admin queue failed` and `admin queue dismiss`: the VPS edge's queue file (the webhook jobs), run on the edge host."""
    from t6.apps.server import JobQueue
    try:
        queue = JobQueue(args.queue_db)
        if args.queue_admin_command == "failed":
            print(json.dumps({"jobs": [{"job": job.job_id, "queue": job.queue, "kind": job.kind, "dedupe_key": job.dedupe_key, "failure": job.reason}
                                       for job in queue.failed()]}, indent=2))
            return 0
        args.by = args.by or getpass.getuser()
        if not queue.dismiss(args.job, actor=args.by, reason=args.reason):
            return _fail("job not found, or it has not failed", 1)
    except (OSError, ValueError, sqlite3.Error) as error:
        return _fail(str(error), 1)
    print(json.dumps({"job": args.job, "state": "dismissed", "by": args.by, "reason": args.reason.strip()}, indent=2))
    return 0


def _migrate_deliverables(args: argparse.Namespace, open_notion: Callable[..., Any]) -> int:
    import pwd
    from t6.deliverables.deliverable import DeliverableStore
    from t6.integrations.notion import NotionError, codec
    from t6.integrations.notion.generated import DeliverablesRow
    from t6.integrations.notion.deliverable_projection import projection_id
    from t6.apps.worker.runner import Refused as ProjectionRefused
    from urllib.parse import unquote
    from t6.integrations.notion.reads import is_live
    from t6.preview import PreviewTokens
    from t6.projects.registry import SqliteProjectRegistry
    token = os.environ.get(TOKEN_VARIABLE)
    if not token:
        return _fail(f"set {TOKEN_VARIABLE} to a Notion integration token")
    if args.apply and not args.preview:
        return _fail("--apply needs --preview FILE")
    try:
        property_id = projection_id()
        notion = _notion_source(open_notion, token)
        pages = notion.query_data_source(_read_data_sources(args.data_sources)['deliverables'], freshness="live")
        rows = []
        for page in pages:
            if not is_live(page):
                continue
            row = DeliverablesRow.from_page(page)
            props = page.get('properties') or {}
            rows.append({'page_id': row.page_id, 'project_page': row.projects[0] if len(row.projects) == 1 else None,
                         'code': row.name, 'due': row.deadline.isoformat() if row.deadline else None,
                         'air': row.playdate.isoformat() if row.playdate else None,
                         't6_id': codec.rich_text(next((prop for prop in props.values() if unquote(str(prop.get('id', ''))) == unquote(property_id)), None))})
        store = DeliverableStore(SqliteProjectRegistry(args.registry_db), PreviewTokens('migration'))
        digest = json.loads(args.preview.read_text(encoding='utf-8'))['digest'] if args.apply else None
        report = store.migrate(rows, actor=pwd.getpwuid(os.getuid()).pw_name, apply=args.apply, digest=digest)
    except (OSError, ValueError, KeyError, NotionError, ProjectionRefused) as error:
        return _fail(str(error))
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


def _import_bills(args: argparse.Namespace) -> int:
    import csv
    import pwd

    from t6.projects.registry import RegistryUnavailable, SqliteProjectRegistry
    from t6.studios.bill_import import load
    from t6.studios.bills import Bills

    if not args.registry_db.is_file():
        return _fail(f"there is no t6 database at {args.registry_db}")
    try:
        report = load(args.path, Bills(SqliteProjectRegistry(args.registry_db)),
                      actor=pwd.getpwuid(os.getuid()).pw_name, apply=args.apply)
    except (OSError, ValueError, csv.Error, RegistryUnavailable, sqlite3.Error) as error:
        return _fail(str(error))
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 1 if args.apply and report["refused"] else 0


def _registry_schema(path: Path) -> int:
    """Open the registry at `path`, which creates or upgrades its schema."""
    from t6.projects.registry import RegistryUnavailable, SqliteProjectRegistry

    try:
        SqliteProjectRegistry(path)
    except (RegistryUnavailable, sqlite3.Error) as error:
        return _fail(f"cannot open the registry at {path}: {error}")
    print(json.dumps({"registry": str(path), "migrated": True}))
    return 0


def _migrate_projects(
    args: argparse.Namespace, open_notion: Callable[[str], NotionClient]
) -> int:
    if args.path is not None:
        return _registry_schema(args.path)
    try:
        from t6.integrations.notion.migration import read_legacy_projects
        from t6.projects.registry import SqliteProjectRegistry
        from t6.projects.registry.migration import PreviewMismatch, apply, preview
    except ImportError:
        return _fail("migrate-projects needs the notion extra: pip install 't6[notion]'")
    if args.data_sources is None:
        return _fail("give --data-sources FILE, or a registry PATH to apply its schema only")
    token = os.environ.get(TOKEN_VARIABLE)
    if not token:
        return _fail(f"set {TOKEN_VARIABLE} to a Notion integration token")
    if args.apply and not (args.preview and args.actor):
        return _fail("--apply needs --preview FILE (the exported preview) and --actor NAME")
    try:
        registry = SqliteProjectRegistry(args.registry_db)
        notion = _notion_source(open_notion, token)
        projects, not_counted = read_legacy_projects(notion, _read_data_sources(args.data_sources))
        if not args.apply:
            print(json.dumps(preview(registry, projects, not_counted=not_counted).to_json(), ensure_ascii=False, indent=2))
            return 0
        exported: Any = json.loads(args.preview.read_text(encoding="utf-8"))
        report = apply(registry, projects, actor=args.actor, expected_digest=str(exported["digest"]))
    except PreviewMismatch as error:
        return _fail(str(error))
    except (OSError, ValueError, KeyError, TypeError) as error:
        return _fail(str(error))
    print(json.dumps(report.to_json(), ensure_ascii=False, indent=2))
    return 0 if report.ok else 1


def _classify_projects(args: argparse.Namespace) -> int:
    from t6.projects.registry import RegistryError, Rotation, SqliteProjectRegistry
    from t6.projects.registry.migration import classify

    try:
        decisions: Any = json.loads(args.decisions.read_text(encoding="utf-8"))
        if not isinstance(decisions, dict):
            raise ValueError("--decisions must be a JSON object of T6 ID or page ID to 'in' or 'out'")
        report = classify(
            SqliteProjectRegistry(args.registry_db),
            {str(ref): Rotation(str(value)) for ref, value in decisions.items()},
            actor=args.actor,
        )
    except (OSError, ValueError, RegistryError) as error:  # a bad rotation is a ValueError
        return _fail(str(error))
    print(json.dumps(report.to_json(), ensure_ascii=False, indent=2))
    return 0 if report.ok else 1


def _import_digest(args: argparse.Namespace) -> str:
    """SHA-256 over the bytes of each file given, each under its role, so adding or dropping a file changes it."""
    digest = hashlib.sha256()
    for role, path in (("workbook", args.workbook), ("log-sheet", args.log_sheet), ("projects", args.projects)):
        if path is not None:
            digest.update(f"{role}:{hashlib.sha256(path.read_bytes()).hexdigest()}\n".encode())
    return digest.hexdigest()


def _drives_import_dry_run(args: argparse.Namespace) -> int:
    try:
        from t6.drives.importer import import_log_sheet_workbook, import_per_project_workbook
    except ImportError:
        return _fail("drives-import-dry-run needs the drives extra: pip install 't6[drives]'")
    from dataclasses import asdict

    from t6.domain import Project
    from t6.drives import Ref
    from t6.drives.sqlite import SqliteDriveStore
    from t6.drives.testing import InMemoryDriveStore
    from t6.ids import EntityKind, T6Id
    from t6.lookup import Index, Lookup
    from t6.projects.registry import SqliteProjectRegistry

    if args.apply and not args.preview:
        return _fail("--apply needs --preview FILE")
    if args.apply and not args.actor:
        return _fail("--apply needs --actor NAME")
    try:
        digest = _import_digest(args)
        if args.apply and json.loads(args.preview.read_text(encoding="utf-8"))["digest"] != digest:
            return _fail("the files changed since the preview, or the preview covers other files; preview again")
        listed: Any = json.loads(args.projects.read_text(encoding="utf-8")) if args.projects else []
        projects = tuple(Project(page_id=p["page_id"], name=p["name"]) for p in listed)
        if args.apply:
            # An apply resolves a Project only through the registry: a page it does not know stays an unresolved name.
            store: Any = SqliteDriveStore(SqliteProjectRegistry(args.registry_db))
            before = _drive_counts(store)
        else:
            # A dry run has no registry: a Project the list names counts as resolved, with a throwaway T6 ID.
            store = InMemoryDriveStore(project_bindings={p.page_id: str(T6Id.mint(EntityKind.PROJECT)) for p in projects})
        lookup, logged_by = Lookup(Index(projects=projects)), Ref(text=args.actor if args.apply else "dry run")
        results = [import_per_project_workbook(args.workbook, store, lookup=lookup, logged_by=logged_by)]
        if args.log_sheet:
            results.append(import_log_sheet_workbook(args.log_sheet, store, lookup=lookup, logged_by=logged_by))
    except (OSError, ValueError, KeyError, TypeError) as error:
        return _fail(str(error))
    report: dict[str, Any] = {
        "digest": digest,
        "imported": sum(result.imported for result in results),
        "review": [asdict(item) for result in results for item in result.review],
    }
    if args.apply:
        report["written"] = {name: count - before[name] for name, count in _drive_counts(store).items()}
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


def _drive_counts(store: Any) -> dict[str, int]:
    drives = store.list_drives()
    return {
        "drives": len(drives),
        "assignments": sum(len(store.list_assignments(drive.id)) for drive in drives),
        "events": sum(len(store.list_events(drive.id)) for drive in drives),
        "exceptions": len(store.exceptions()),
    }


def _import_swing(args: argparse.Namespace, open_notion: Callable[..., Any]) -> int:
    from t6.drives.sqlite import SqliteDriveStore
    from t6.integrations.notion import NotionError
    from t6.integrations.notion.swing_drives import read_swing_drives
    from t6.projects.registry import SqliteProjectRegistry
    from t6.drives.swing_import import import_swing_drives
    token = os.environ.get(TOKEN_VARIABLE)
    if not token:
        return _fail(f"set {TOKEN_VARIABLE} to a Notion integration token")
    if args.apply and not args.preview:
        return _fail("--apply needs --preview FILE")
    if not args.data_sources:
        return _fail("--swing needs --data-sources FILE")
    try:
        data_source = _read_data_sources(args.data_sources).get("swing_drives")
        if not data_source:
            return _fail("--data-sources has no 'swing_drives' entry")
        notion = _notion_source(open_notion, token)
        rows = read_swing_drives(notion, data_source, freshness="live")
        digest = json.loads(args.preview.read_text(encoding="utf-8"))["digest"] if args.apply else None
        report = import_swing_drives(rows, SqliteDriveStore(SqliteProjectRegistry(args.registry_db)), apply=args.apply, digest=digest)
    except (OSError, ValueError, KeyError, NotionError) as error:
        return _fail(str(error))
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


def _database_paths() -> dict[str, Path]:
    """The server's three database files, from the same variables and defaults it uses."""
    return {
        "registry": Path(os.environ.get(REGISTRY_DB_VARIABLE, "t6-registry.sqlite")),
        "queue": Path(os.environ.get("T6_QUEUE_DB", "t6-queue.sqlite")),
        "operator": Path(os.environ.get("T6_OPERATOR_DB", "t6-operator.sqlite")),
    }


def _check_consumer(args: argparse.Namespace) -> int:
    from t6.apps.ops.consumer import apply_allowlist, check

    if not args.path.exists():
        return _fail(f"{args.path} does not exist")
    findings, exceptions = apply_allowlist(args.path, check(args.path))
    report: dict[str, object] = {"findings": [finding.as_json() for finding in findings]}
    if exceptions:
        report["exceptions"] = exceptions
    print(json.dumps(report, indent=2))
    return 1 if findings else 0


def _ops(args: argparse.Namespace) -> int:
    from t6.apps.ops import backups as ops

    try:
        if args.command == "backup":
            result: Any = ops.backup(_database_paths(), args.into)
        elif args.command == "restore":
            result = ops.restore(args.source, _database_paths())
        else:
            edge = os.environ.get("T6_SERVER_MODE") == "edge"
            required = ("queue",) if edge else ("registry", "queue")
            result = ops.health(_database_paths(), required=required,
                                count_history=not getattr(args, "ignore_history", False))
            if edge and not getattr(args, "local", False):
                # An edge server (the VPS) is kept away from the API by design, so the API check cannot apply.
                result["api"] = {"reachable": None, "applicable": False,
                                 "reason": "T6_SERVER_MODE=edge: this host does not reach the t6 API"}
            elif not getattr(args, "local", False):
                from t6.client import APIError, Client, Unavailable
                try:
                    api = Client().health()
                    result["api"] = ({"reachable": False, "reason": api.reason} if isinstance(api, Unavailable)
                                     else {"reachable": True, **api})
                except APIError as error:
                    result["api"] = {"reachable": False, "reason": str(error)}
                result["ok"] = bool(result["ok"] and result["api"]["reachable"])
    except (OSError, ops.OpsError) as error:
        return _fail(str(error))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if args.command != "health" or result["ok"] else 1


def _run_server(_: argparse.Namespace) -> int:
    from t6.apps.server.__main__ import main as server_main

    return server_main()


def _run_worker(_: argparse.Namespace) -> int:
    from t6.apps.worker.__main__ import main as worker_main

    return worker_main()


def _print_scanner_path(_: argparse.Namespace) -> int:
    from t6.bays import scanner as bay_scanner

    print(Path(bay_scanner.__file__).resolve())
    return 0


def _add_run_commands(commands: Any) -> None:
    """`server run`, `worker run` and `bay scan script`: the named forms of what outside repos start by module path."""
    for noun, run, text in (("server", _run_server, "Run the API server (same as python -m t6.apps.server)"),
                            ("worker", _run_worker, "Run a queue worker (same as python -m t6.apps.worker)")):
        group = commands.add_parser(noun, help=text).add_subparsers(dest=f"{noun}_command", required=True)
        group.add_parser("run", help=text).set_defaults(local_command=run)
    bay = commands.choices.get("bay") or commands.add_parser("bay", help="Bay commands")
    bay_verbs = next(a for a in bay._actions if isinstance(a, argparse._SubParsersAction))
    scan = bay_verbs.choices.get("scan") or bay_verbs.add_parser("scan", help="Bay scan reports")
    scan_verbs = next(a for a in scan._actions if isinstance(a, argparse._SubParsersAction))
    scan_verbs.add_parser(
        "script", help="Print the absolute path of the standalone bay scanner file in this release"
    ).set_defaults(local_command=_print_scanner_path)


def _build_parser() -> argparse.ArgumentParser:
    """Build the top-level T6 CLI argument parser."""
    parser = argparse.ArgumentParser(prog="t6")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("version", help="Print the installed version as JSON")
    commands.add_parser(
        "mcp",
        help="Run the MCP server on stdio: reads, and write tools for an AI agent secret (same as python -m t6.apps.mcp)",
        description="Reads T6_API_URL, T6_API_SECRET and T6_MCP_TIMEOUT_SECONDS (default 60). See docs/deployment.md.",
    )
    check = commands.add_parser(
        "schema-check",
        help="Diff live Notion against the schema snapshot; audit Projects against the registry",
        description=(
            f"Reads the Notion token from ${TOKEN_VARIABLE} and the registry file from "
            f"--registry-db (default ${REGISTRY_DB_VARIABLE}). Prints a JSON report and exits 1 if any "
            "property was added, removed or changed, if the Projects audit has findings, or if the "
            "audit is incomplete because Notion or the registry could not be read. A blank or "
            "reused Project Code is not a problem."
        ),
    )
    check.add_argument(
        "--registry-db",
        type=Path,
        default=Path(os.environ.get(REGISTRY_DB_VARIABLE, DEFAULT_REGISTRY_DB)),
        metavar="FILE",
        help="the Project registry file to audit the Projects against",
    )
    check.add_argument(
        "--data-sources",
        type=Path,
        required=True,
        metavar="FILE",
        help="JSON object of snapshot database key to live data source ID",
    )
    check.add_argument(
        "--snapshot",
        type=Path,
        metavar="FILE",
        help="check against this snapshot instead of the bundled one",
    )
    check.add_argument(
        "--fix-snapshot",
        action="store_true",
        help=(
            "rewrite the snapshot (--snapshot, else the bundled one) with the new names after renames, "
            "then run scripts/generate_models.py; exits 1 and changes nothing when a property was "
            "added, removed or changed"
        ),
    )
    refresh = commands.add_parser(
        "schema-snapshot",
        help="Rewrite the schema snapshot with property and option IDs read from live Notion",
        description=(
            f"Reads the Notion token from ${TOKEN_VARIABLE}. Writes the snapshot to --out; "
            "then run scripts/generate_models.py. Option names are never written."
        ),
    )
    refresh.add_argument("--data-sources", type=Path, required=True, metavar="FILE", help="JSON object of snapshot database key to live data source ID")
    refresh.add_argument("--snapshot", type=Path, metavar="FILE", help="start from this snapshot instead of the bundled one")
    refresh.add_argument("--out", type=Path, required=True, metavar="FILE", help="where to write the new snapshot")
    cameras = commands.add_parser(
        "cameras",
        help="Read and update Cameras as JSON in domain field names",
        description=(
            f"Reads the Notion token from ${TOKEN_VARIABLE}. Prints JSON. Exits 2 with a "
            "JSON error on stderr for unknown fields, invalid values or Notion errors."
        ),
    )
    cameras_commands = cameras.add_subparsers(dest="cameras_command", required=True)
    get = cameras_commands.add_parser("get", help="Print Cameras (or one) as a JSON list")
    get.add_argument("--page-id", help="print only this Camera")
    update = cameras_commands.add_parser(
        "update", help="Apply a JSON object of fields to one Camera; print the updated row"
    )
    update.add_argument("page_id", help="Notion page ID of the Camera")
    update.add_argument(
        "--json", type=Path, metavar="FILE", help="read the update from FILE instead of stdin"
    )
    update.add_argument('--idempotency-key')
    update.add_argument('--confirm')
    for sub in (get, update):
        sub.add_argument(
            "--data-sources",
            type=Path,
            required=False,
            metavar="FILE",
            help="JSON object of snapshot database key to live data source ID",
        )
    registry_db = os.environ.get(REGISTRY_DB_VARIABLE, DEFAULT_REGISTRY_DB)
    migrate = commands.add_parser(
        "migrate-projects",
        help="Preview, or apply, registering the existing Notion Projects in the Project registry",
        description=(
            f"Reads the Notion token from ${TOKEN_VARIABLE} and the registry file from "
            f"--registry-db (default ${REGISTRY_DB_VARIABLE}). Without --apply it prints a preview and "
            "writes nothing. With --apply --preview FILE it registers the pages in that preview, "
            "unclassified, and prints a report; it refuses if the pages changed since the preview."
        ),
    )
    migrate.add_argument("path", type=Path, nargs="?", metavar="PATH", help="create or upgrade the registry database at PATH and stop (safe to run twice)")
    migrate.add_argument("--data-sources", type=Path, metavar="FILE", help="JSON object of 'projects' (and optionally 'job_orders', 'deliverables', 'external_links') to data source ID")
    migrate.add_argument("--registry-db", type=Path, default=Path(registry_db), metavar="FILE")
    migrate.add_argument("--apply", action="store_true", help="register the Projects in --preview")
    migrate.add_argument("--preview", type=Path, metavar="FILE", help="the preview this run applies")
    migrate.add_argument("--actor", help="who is applying, for the audit history")
    classify_projects = commands.add_parser(
        "classify-projects",
        help="Set unclassified Projects in or out of rotation, as an operator decided",
        description=(
            "--decisions is a JSON object of T6 Project ID (or Notion page ID) to 'in' or 'out'. "
            "Only the Projects named change, and only if they are unclassified."
        ),
    )
    classify_projects.add_argument("--decisions", type=Path, required=True, metavar="FILE")
    classify_projects.add_argument("--registry-db", type=Path, default=Path(registry_db), metavar="FILE")
    classify_projects.add_argument("--actor", required=True, help="who decided, for the audit history")
    health = commands.add_parser(
        "health",
        help="Report sync lag, persistent Notion failures and failed jobs; exits 1 on a problem",
        description="Reads the server's databases (T6_REGISTRY_DB, T6_QUEUE_DB, T6_OPERATOR_DB) and changes nothing. "
        "With T6_SERVER_MODE=edge no registry is required.",
    )
    health.add_argument("--local", action="store_true",
                        help="check this host's databases only; do not ask the t6 API")
    health.add_argument("--ignore-history", action="store_true",
                        help="list jobs and syncs that failed after their retries without failing the check")
    backup = commands.add_parser(
        "backup",
        help="Snapshot the registry, queue and operator databases into a new directory",
        description="Safe while the server runs. Writes a manifest with checksums and counts.",
    )
    backup.add_argument("--into", type=Path, required=True, metavar="DIR", help="an empty or new directory")
    restore = commands.add_parser(
        "restore",
        help="Restore a backup onto databases that do not exist yet (stop the server first)",
        description="Verifies checksums and counts first, never overwrites, and marks unconfirmed Notion syncs for dispatch again.",
    )
    restore.add_argument("--from", dest="source", type=Path, required=True, metavar="DIR", help="a directory made by backup")
    dry_run = commands.add_parser(
        "drives-import-dry-run",
        help="Import the legacy drive workbooks into memory and print the review report",
        description="With a workbook, the preview writes nothing anywhere: the import runs into an in-memory store that is thrown away, and the report has a digest of the files. "
        "With a workbook and --apply --preview FILE --actor NAME it runs the same import into the t6 database, only if the files still have the previewed digest. "
        "With --swing it reads the Notion Swing Drives database: it prints a preview and writes nothing; "
        "--swing --apply writes into the t6 database the Drives (one per Notion row), the open swing Assignments of the rows "
        "that name one registered Person as holder, and the exceptions (the rows that need a person's answer), "
        "and only the ones the preview named. Always preview first.",
    )
    dry_run.add_argument("workbook", type=Path, nargs="?", help="the per-project drive workbook (.xlsx); not used with --swing")
    dry_run.add_argument("--log-sheet", type=Path, metavar="FILE", help="also import the drive log sheet workbook (.xlsx) into the same store")
    dry_run.add_argument("--projects", type=Path, metavar="FILE", help="JSON list of {\"page_id\", \"name\"} to resolve Project names against; without it every Project is unresolved")
    dry_run.add_argument("--swing", action="store_true", help="read the Notion Swing Drives database: print a preview, and write nothing unless --apply")
    dry_run.add_argument("--data-sources", type=Path, metavar="FILE", help="with --swing: JSON of database key to data source ID, with a swing_drives entry")
    dry_run.add_argument("--registry-db", type=Path, default=Path(os.environ.get(REGISTRY_DB_VARIABLE, DEFAULT_REGISTRY_DB)), help="with --apply: the t6 database")
    dry_run.add_argument("--apply", action="store_true", help="write the previewed import into the t6 database: with --swing the Drives, swing Assignments and exceptions; with a workbook the Drives, Assignments, custody events and exceptions; needs --preview FILE, and --actor NAME with a workbook")
    dry_run.add_argument("--preview", type=Path, metavar="FILE", help="with --apply: the JSON a preview printed; a workbook apply is refused when its digest is not that of the files now")
    dry_run.add_argument("--actor", metavar="NAME", help="with a workbook --apply: who applies; recorded as the one who logged the custody events")
    consumer = commands.add_parser(
        "check-consumer",
        help="Check app imports, credentials and direct calls against ADR 0002",
        description=(
            "Scans the Python files under PATH. Prints {\"findings\": [{file, line, rule, detail}]} and exits 1 "
            "if there are any. Rule t6-import refuses every import from the t6 package except t6.client and "
            "t6.verbs (finding: \"imports t6.domain\"); it has no allow-list entry. "
            "Run it in an app's CI (see the README)."
        ),
    )
    consumer.add_argument("path", type=Path, help="the app's directory (or one .py file)")
    from t6 import verbs
    from t6.apps import cli_jo, cli_studio
    from t6.apps.agent import cli as agent_cli
    from t6.apps.wheel import cli as wheel_cli

    cli_studio.add_parsers(commands)
    cli_jo.add_parsers(commands)
    verbs.add_parsers(commands)
    agent_cli.add_parsers(commands)
    wheel_cli.add_parsers(commands)
    _add_run_commands(commands)
    # Share parsers so both names accept exactly the same arguments.
    admin = commands.add_parser("admin", help="Administration commands")
    admin_commands = admin.add_subparsers(dest="admin_command", required=True)
    registry = admin_commands.add_parser("registry", help="Project registry administration")
    registry_commands = registry.add_subparsers(dest="registry_command", required=True)
    bills_admin = admin_commands.add_parser("bills", help="Bill administration")
    bills_commands = bills_admin.add_subparsers(dest="bills_admin_command", required=True)
    bills_import = bills_commands.add_parser(
        "import", help="Preview or load the bills of Projects that already started",
        description="Run on the database host. Reads a CSV with the header project,bill,state,due_on,sent_on,paid_on,xero_invoice. "
        "Without --apply it prints a preview and writes nothing. With any refused row, --apply writes nothing.")
    bills_import.add_argument("path", type=Path, help="the CSV file")
    bills_import.add_argument("--registry-db", type=Path, default=Path(os.environ.get(REGISTRY_DB_VARIABLE, DEFAULT_REGISTRY_DB)), metavar="FILE", help="the t6 database")
    bills_import.add_argument("--apply", action="store_true", help="write the bills")
    person_admin = admin_commands.add_parser("person", help="Person administration")
    person_admin_commands = person_admin.add_subparsers(dest="person_admin_command", required=True)
    person_migrate = person_admin_commands.add_parser("migrate", help="Preview or apply Contacts migration")
    person_migrate.add_argument("--data-sources", type=Path, required=True)
    person_migrate.add_argument("--registry-db", type=Path, default=Path(os.environ.get(REGISTRY_DB_VARIABLE, DEFAULT_REGISTRY_DB)))
    person_migrate.add_argument("--apply", action="store_true")
    person_migrate.add_argument("--preview", type=Path)
    jo_admin = admin_commands.add_parser("jo", help="Job Order administration")
    jo_admin_commands = jo_admin.add_subparsers(dest="jo_admin_command", required=True)
    jo_migrate = jo_admin_commands.add_parser("migrate", help="Preview or apply Job Order migration")
    jo_migrate.add_argument("--data-sources", type=Path, required=True)
    jo_migrate.add_argument("--registry-db", type=Path, default=Path(os.environ.get(REGISTRY_DB_VARIABLE, DEFAULT_REGISTRY_DB)))
    jo_migrate.add_argument("--apply", action="store_true")
    jo_migrate.add_argument("--preview", type=Path)
    media_admin = admin_commands.add_parser("media", help="Media administration")
    media_commands = media_admin.add_subparsers(dest="media_admin_command", required=True)
    media_migrate = media_commands.add_parser("migrate", help="Preview or apply External Links migration")
    media_migrate.add_argument("--idempotency-key")
    media_migrate.add_argument("--confirm")
    bay_admin = admin_commands.add_parser("bay", help="Bay administration")
    bay_commands = bay_admin.add_subparsers(dest="bay_admin_command", required=True)
    bay_migrate = bay_commands.add_parser("migrate", help="Preview or apply Bays migration")
    bay_migrate.add_argument("--data-sources", type=Path, required=True)
    bay_migrate.add_argument("--registry-db", type=Path, default=Path(os.environ.get(REGISTRY_DB_VARIABLE, DEFAULT_REGISTRY_DB)))
    bay_migrate.add_argument("--type", metavar="OPTION", help="Only the rows whose Notion Type holds this option; without it every row is a Bay")
    bay_migrate.add_argument("--apply", action="store_true")
    bay_migrate.add_argument("--preview", type=Path)
    deliverable_admin = admin_commands.add_parser("deliverable", help="Deliverable administration")
    deliverable_commands = deliverable_admin.add_subparsers(dest="deliverable_admin_command", required=True)
    deliverable_migrate = deliverable_commands.add_parser("migrate", help="Preview or apply Deliverable migration")
    deliverable_migrate.add_argument("--data-sources", type=Path, required=True)
    deliverable_migrate.add_argument("--registry-db", type=Path, default=Path(os.environ.get(REGISTRY_DB_VARIABLE, DEFAULT_REGISTRY_DB)))
    deliverable_migrate.add_argument("--apply", action="store_true")
    deliverable_migrate.add_argument("--preview", type=Path)
    calendar_admin = admin_commands.add_parser("calendar", help="Calendar administration")
    calendar_commands = calendar_admin.add_subparsers(dest="calendar_admin_command", required=True)
    calendar_resync = calendar_commands.add_parser(
        "resync", help="Queue a calendar sync for every Booking that is not cancelled and has not ended",
        description="Run on the database host. Queues one booking.calendar_sync job per Booking and prints how many. "
        "Safe to run twice: a Booking whose sync is still queued is not queued again.")
    calendar_resync.add_argument("--registry-db", type=Path, default=Path(os.environ.get(REGISTRY_DB_VARIABLE, DEFAULT_REGISTRY_DB)), metavar="FILE", help="the t6 database")
    queue_admin = admin_commands.add_parser("queue", help="Failed webhook jobs on the VPS edge queue")
    queue_commands = queue_admin.add_subparsers(dest="queue_admin_command", required=True)
    queue_db_default = Path(os.environ.get("T6_QUEUE_DB", "t6-queue.sqlite"))
    queue_failed = queue_commands.add_parser(
        "failed", help="List the jobs that failed for good in the edge queue file",
        description="Run on the edge host. Reads T6_QUEUE_DB. The internal jobs in the t6 database are `t6 queue failed`.")
    queue_dismiss = queue_commands.add_parser(
        "dismiss", help="Dismiss one failed job of the edge queue file, with a reason",
        description="Run on the edge host. The job is never run again and no longer counts as failed; it keeps its dedupe key and "
        "stored failure, and the actor and reason are recorded in the queue file. The internal jobs in the t6 database are `t6 queue dismiss`.")
    queue_dismiss.add_argument("job", type=int)
    queue_dismiss.add_argument("--reason", required=True)
    queue_dismiss.add_argument("--by", help="who dismisses it; default the operating-system user")
    for queue_parser in (queue_failed, queue_dismiss):
        queue_parser.add_argument("--queue-db", type=Path, default=queue_db_default, metavar="FILE", help="the edge queue file; default T6_QUEUE_DB")
    privacy_registry = admin_commands.add_parser(
        "privacy-registry", help="Build privacy_registry.json, the names that masked reads and LLM calls hide (T6_READ_PRIVACY_REGISTRY)",
        description="Run in the API container. Reads every Studio name and alias, every Contact (when 'contacts' is a data source) and every Project, and writes "
        "{people, projects, ids} as JSON (to --output, atomically, or to stdout). Prints only counts to stderr. "
        "With --denylist-from it reads such a file instead, with no Notion call.")
    privacy_registry.set_defaults(usage_error=privacy_registry.error)
    privacy_registry.add_argument("--data-sources", type=Path, default=os.environ.get("T6_READ_DATA_SOURCES"),
                                  help="JSON object of database key to data source ID, with 'studios' and 'projects'; default T6_READ_DATA_SOURCES")
    privacy_output = privacy_registry.add_mutually_exclusive_group()
    privacy_output.add_argument("--output", type=Path, help="write the file here (atomically) instead of stdout")
    privacy_output.add_argument("--denylist-from", type=Path, metavar="FILE",
                                help="print the names in this privacy_registry.json, one per line, for scripts/public_repo_safety.py")
    drive = admin_commands.add_parser("drive", help="Drive administration")
    drive_commands = drive.add_subparsers(dest="drive_command", required=True)

    def route(group: Any, name: str, target: Any, help_text: str) -> None:
        group._name_parser_map[name] = target
        group._choices_actions.append(group._ChoicesPseudoAction(name, (), help_text))

    for name, old in (("schema-check", "schema-check"), ("snapshot", "schema-snapshot"),
                      ("backup", "backup"), ("restore", "restore"), ("consumer-check", "check-consumer")):
        route(admin_commands, name, commands.choices[old], commands.choices[old].description or name)
    for name, old in (("migrate", "migrate-projects"), ("classify", "classify-projects")):
        route(registry_commands, name, commands.choices[old], commands.choices[old].description or name)
    route(drive_commands, "import", commands.choices["drives-import-dry-run"], "Import legacy Drive workbooks")
    for new, old in (("person", "contacts"), ("project", "projects"), ("camera", "cameras")):
        route(commands, new, commands.choices[old], new.title() + " commands")
    camera_commands = next(a for a in cameras._actions if isinstance(a, argparse._SubParsersAction))
    route(camera_commands, "enrich", camera_commands.choices["update"], "Enrich a Camera")
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    open_notion: Callable[[str], NotionClient] = _open_notion,
) -> int:
    """Run a T6 command and return its exit status."""
    from t6 import verbs
    from t6.apps import cli_jo, cli_studio

    parser = _build_parser()
    raw = list(sys.argv[1:] if argv is None else argv)
    renames = {
        ("jo", "create"): "jo raise", ("cameras", "update"): "camera enrich", ("camera", "update"): "camera enrich",
        ("contacts",): "person", ("projects",): "project", ("cameras",): "camera",
        ("migrate-projects",): "admin registry migrate", ("classify-projects",): "admin registry classify",
        ("schema-check",): "admin schema-check", ("check",): "admin schema-check", ("schema-snapshot",): "admin snapshot",
        ("backup",): "admin backup", ("restore",): "admin restore",
        ("check-consumer",): "admin consumer-check", ("drives-import-dry-run",): "admin drive import",
    }
    for old_parts, new_name in renames.items():
        if tuple(raw[:len(old_parts)]) == old_parts:
            # A renamed group keeps its subcommand: `contacts find` becomes `person find`.
            rest = raw[len(old_parts):len(old_parts) + 1] if len(old_parts) == 1 and new_name in ("person", "project", "camera") else []
            return _fail(f"t6 {' '.join([*old_parts, *rest])} was renamed to t6 {' '.join([new_name, *rest])}")
    args = parser.parse_args(raw)
    if args.command == "admin":
        args.command = {"registry": {"migrate": "migrate-projects", "classify": "classify-projects"},
                        "drive": {"import": "drives-import-dry-run"}}.get(args.admin_command, {}).get(
                            getattr(args, "registry_command", getattr(args, "drive_command", "")),
                            {"snapshot": "schema-snapshot", "consumer-check": "check-consumer"}.get(args.admin_command, args.admin_command))
    if getattr(args, "admin_command", None) == "bills":
        return _import_bills(args)
    if getattr(args, "admin_command", None) == "person":
        return _migrate_people(args, open_notion)
    if getattr(args, "admin_command", None) == "media":
        return _migrate_media(args)
    if getattr(args, "admin_command", None) == "calendar":
        return _calendar_resync(args)
    if getattr(args, "admin_command", None) == "queue":
        return _edge_queue(args)
    if getattr(args, "admin_command", None) == "privacy-registry":
        return _privacy_registry(args, open_notion)
    if getattr(args, "admin_command", None) == "bay":
        return _migrate_bays(args, open_notion)
    if getattr(args, "admin_command", None) == "deliverable":
        return _migrate_deliverables(args, open_notion)
    if getattr(args, "admin_command", None) == "jo":
        return _migrate_job_orders(args, open_notion)
    args.person_lookup = args.command == "person"
    args.command = {"person": "contacts", "project": "projects", "camera": "cameras"}.get(args.command, args.command)
    if getattr(args, "cameras_command", None) == "enrich":
        args.cameras_command = "update"
    if args.command == "mcp":
        from t6.apps.mcp import main as mcp_main
        mcp_main()
        return 0
    if args.command == "commands":
        print(json.dumps(verbs.catalogue(), ensure_ascii=False, indent=2))
        return 0
    if hasattr(args, "local_command"):
        return int(args.local_command(args))
    if hasattr(args, "registered_verb"):
        return verbs.run(args, open_notion)
    legacy_verbs = {
        ("contacts", "find"): ("person", "find"),
        ("projects", "resolve"): ("project", "resolve"),
        ("jo", "get"): ("jo", "get"),
        ("jo", "create"): ("jo", "raise"),
        ("jo", "format"): ("jo", "format"),
        ("cameras", "get"): ("camera", "get"),
        ("cameras", "update"): ("camera", "enrich"),
    }
    subcommand = getattr(args, f"{args.command}_command", "")
    pair = legacy_verbs.get((args.command, subcommand))
    if pair is not None:
        entry = next(v for v in verbs.VERBS if (v.noun, v.verb) == pair)
        if entry.local_only:
            return cli_jo.run(args, open_notion) if entry.noun == "jo" else _cameras(args, open_notion)
        from t6.client import APIError, Client, Unavailable, cli_timeout
        values = {name: getattr(args, name, None) for name in entry.input_model.model_fields}
        if pair == ('camera', 'enrich'):
            try:
                values['fields'] = json.loads(args.json.read_text(encoding='utf-8') if args.json else sys.stdin.read())
            except (OSError, ValueError) as error:
                return _fail(f'update input is not valid JSON: {error}')
            if not isinstance(values['fields'], dict):
                return _fail('update JSON must be an object')
        if values.get("date") is not None:
            values["date"] = str(values["date"])
        # The actor is established by API authentication.
        values.pop("actor", None)
        legacy_models: dict[tuple[str, str], type[BaseModel]] = {("person", "find"): verbs.LegacyPersonFindInput,
                         ("project", "resolve"): verbs.LegacyProjectResolveInput,
                         ("jo", "get"): verbs.LegacyJoGetInput,
                         ("camera", "get"): verbs.LegacyCameraGetInput}
        model = legacy_models.get(pair, entry.input_model) if getattr(args, "data_sources", None) else entry.input_model
        if pair in legacy_models and getattr(args, "data_sources", None):
            values = {name: getattr(args, name, None) for name in model.model_fields}
        inputs = model.model_validate(values)
        try:
            outcome = Client(timeout=cli_timeout(*pair)).call(entry.noun, entry.verb, inputs)
        except APIError as error:
            outcome = verbs.Refused(rule="api", reason=str(error))
        if isinstance(outcome, Unavailable):
            print(json.dumps({"outcome": "unavailable", "reason": outcome.reason,
                              "idempotency_key": outcome.idempotency_key}, indent=2))
            return 1
        if isinstance(outcome, verbs.Refused):
            return _fail(outcome.reason)
        code, payload = verbs.outcome_json(outcome)
        if isinstance(outcome, verbs.Done):
            payload = outcome.result
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return code
    if args.command in {"contacts", "projects", "standing-cc"}:
        return cli_studio.run(args, open_notion)
    if args.command in {"jo", "deadline"}:
        return cli_jo.run(args, open_notion)
    if args.command == "check-consumer":
        return _check_consumer(args)
    if args.command == "drives-import-dry-run":
        if args.swing:
            return _import_swing(args, open_notion)
        if args.workbook is None:
            return _fail("give the per-project drive workbook, or --swing")
        return _drives_import_dry_run(args)
    if args.command in {"health", "backup", "restore"}:
        return _ops(args)
    if args.command == "migrate-projects":
        return _migrate_projects(args, open_notion)
    if args.command == "classify-projects":
        return _classify_projects(args)
    if args.command == "schema-check":
        return _schema_check(args, open_notion)
    if args.command == "schema-snapshot":
        return _schema_snapshot(args, open_notion)
    if args.command == "cameras":
        return _cameras(args, open_notion)
    print(json.dumps({"version": version("t6")}))
    return 0
