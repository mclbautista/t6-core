"""Bay stamp observations: the Timeline stamps a Resolve running on a bay held when its agent last read them (#381, ADR 0008 decision 7).

The agent's read-only `resolve.observe` job reads the one project open in Resolve (`t6.apps.agent.observe`); its report is tied to a Bay (`t6b_`)
through the machine serial, as a bay scan report is (`t6.bays.scan`), and kept here: the latest result per Bay (its coverage) and the latest
read of each project copy. `bay stamps <project>` reads them back. Nothing here writes Resolve, stamps a timeline or fixes anything.

Results are never merged into one clean answer. A project copy is `observed` or `stale` (read more than 3 days ago), and each of its timelines
has a stamp or the explicit result `no_stamp`. A Bay's last attempt may instead be `not_inspected: <reason>` or `failed: <reason>`. A Bay with
no observation of the project reads `no_observation`, never "no stamps". A copy the scanner knows on the Bay that was not read is
`not_inspected: other_copies`. A copy read without a project unique ID is matched to the scanner's copy by name only when one scanned copy has
that name; when several do, which one was read is unknown, so all of them stay `not_inspected: other_copies`.

A Mac whose Resolve adapter is not ready never runs the job, so its heartbeat says why instead: a Bay whose Mac sent an observed heartbeat
(`t6.integrations.resolve.agent_heartbeats`, within 90 s) with the Resolve adapter not ready and a reason code reads `not_inspected: <code>`. The heartbeat
is tied to the Bay by the serial it carries, through the same mapping as an observation (`bay_for_serial`, ADR 0008 decision 4), never by
name. A fresh read copy of the Project still wins (its stamps hold for 3 days); the heartbeat replaces `no_observation`, `stale` and an older
try's result, since it says what the Mac is doing now.
"""
from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from t6.bays.scan import STALE_AFTER_SECONDS
from t6.deliverables.media import active_links
from t6.deliverables.media_links import MediaLink
from t6.projects.registry.core import normalize_page_id
from t6.projects.registry.sqlite import SqliteProjectRegistry
from t6.integrations.resolve.agent_heartbeats import AgentHeartbeats
from t6.integrations.resolve.agent_hosts import HostNames, open_hosts
from t6.integrations.resolve.agent_jobs import NOT_INSPECTED_REASONS

if TYPE_CHECKING:
    from t6.verbs import Outcome

BayOf = Callable[[str], tuple[str | None, str]]
"""The Bay a machine serial belongs to, or why none does (`t6.bays.scan.bay_for_serial` over the Bays rows)."""

def _iso(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _status(result: str, reason: str | None, observed_at: float, now: float) -> str:
    if now - observed_at > STALE_AFTER_SECONDS:
        return "stale"
    return result if reason is None else f"{result}: {reason}"


def _other_copies(local_copies: list[dict[str, Any]], names: set[str], seen: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The scanner's copies of the Project on a Bay that no observation read."""
    mine = [local for local in local_copies if local["project_name"] in names]
    read_ids = {copy["project_unique_id"] for copy in seen if copy["project_unique_id"]}
    for copy in seen:
        same_name = [local for local in mine if local["project_name"] == copy["project_name"]]
        if copy["project_unique_id"] is None and len(same_name) == 1:
            read_ids.add(same_name[0]["project_uuid"])
    return [{"status": "not_inspected: other_copies", "project_name": local["project_name"], "project_uuid": local["project_uuid"],
             "folder_path": local["folder_path"]} for local in mine if local["project_uuid"] not in read_ids]


def _bay_status(last: tuple[Any, ...] | None, seen: list[dict[str, Any]], newest: float | None, now: float) -> str:
    """What a Bay says now. `last` is its coverage row (host, observed_at, result, reason, ...) and `newest` the time of its newest read copy.
    A last try that read nothing wins over an older read, else the newest read copy, else `no_observation`."""
    if last is not None and last[2] != "observed" and (newest is None or last[1] > newest):
        return _status(last[2], last[3], last[1], now)
    if seen:
        return str(seen[0]["status"])
    return "no_observation"


def _not_ready(heartbeats: list[dict[str, Any]], bay_of: BayOf | None) -> dict[str, dict[str, Any]]:
    """Each Bay whose Mac's observed heartbeat has the Resolve adapter not ready with a reason code: `{host, last_seen, reason_code, reason}`.
    A heartbeat without a serial, or whose serial maps to no Bay, ties to none."""
    found: dict[str, dict[str, Any]] = {}
    for row in heartbeats:
        serial = row.get("serial")
        resolve = next((adapter for adapter in row["adapters"] if adapter["name"] == "resolve"), None)
        if bay_of is None or not row["observed"] or not serial or resolve is None or resolve["ready"]:
            continue
        if resolve.get("reason_code") not in NOT_INSPECTED_REASONS:
            continue
        bay = bay_of(serial)[0]
        if bay is not None and (bay not in found or row["last_seen"] > found[bay]["last_seen"]):
            found[bay] = {"host": row["host"], "last_seen": row["last_seen"], "reason_code": resolve["reason_code"], "reason": resolve["reason"]}
    return found


class BayStamps:
    def __init__(self, registry: SqliteProjectRegistry) -> None:
        self.registry = registry

    def record(self, db: sqlite3.Connection, bay_id: str, host: str, report: dict[str, Any], received_at: float) -> None:
        """Keep a validated `resolve.observe` report (`t6.integrations.resolve.agent_jobs`) as the Bay's latest. An older report changes nothing."""
        observed_at = datetime.fromisoformat(report["observed_at"]).timestamp()
        db.execute("INSERT INTO bay_stamp_coverage (bay_id, host, serial, observed_at, received_at, result, reason, resolve_version) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                   "ON CONFLICT(bay_id) DO UPDATE SET host = excluded.host, serial = excluded.serial, observed_at = excluded.observed_at, "
                   "received_at = excluded.received_at, result = excluded.result, reason = excluded.reason, resolve_version = excluded.resolve_version "
                   "WHERE excluded.observed_at >= bay_stamp_coverage.observed_at",
                   (bay_id, host, report["serial"], observed_at, received_at, report["result"], report["reason"], report["resolve_version"]))
        project = report["project"]
        if report["result"] != "observed" or project is None:
            return
        key = project["unique_id"] or "name:" + project["name"]
        db.execute("INSERT INTO bay_stamp_observations (bay_id, copy_key, project_name, project_unique_id, matched_by, host, resolve_version, observed_at, "
                   "received_at, timelines) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(bay_id, copy_key) DO UPDATE SET "
                   "project_name = excluded.project_name, project_unique_id = excluded.project_unique_id, matched_by = excluded.matched_by, "
                   "host = excluded.host, resolve_version = excluded.resolve_version, observed_at = excluded.observed_at, "
                   "received_at = excluded.received_at, timelines = excluded.timelines WHERE excluded.observed_at >= bay_stamp_observations.observed_at",
                   (bay_id, key, project["name"], project["unique_id"], project["matched_by"], host, report["resolve_version"], observed_at, received_at,
                    json.dumps(report["timelines"], sort_keys=True)))

    def _links(self, project: str) -> list[MediaLink]:
        """The Project's active Resolve-project Media locations; `project` is its T6 ID or a Notion page ID."""
        wanted = normalize_page_id(project)
        return [link for link in active_links(self.registry, "resolve-project")
                if project == link.project_id or wanted in {normalize_page_id(page) for page in link.pages}]

    def refresh(self, project: str, names: HostNames | None, key: str | None) -> Outcome:
        """Queue a read-only `resolve.observe` on each observed Mac with the Project open in Resolve, and return the jobs. A job already queued or
        running on a Mac is reused, and the same `key` gives the same jobs."""
        from t6.integrations.resolve.agent_jobs import ResolveAgentJobs
        from t6.verbs import Done, Refused
        links = self._links(project)
        if not links:
            return Refused(rule="project", reason="Project has no Resolve-project Media location")
        hosts = open_hosts(self.registry, links[0].project_id, names)
        if not hosts:
            return Refused(rule="not_open", reason="No observed Mac has this Project open in Resolve")
        key = key or f"refresh:{int(self.registry._clock() * 1000)}"
        jobs = ResolveAgentJobs(self.registry)
        with self.registry._transaction() as db:
            queued = [{"host": host, "job_id": jobs.enqueue_observe(db, host=host, key=f"observe:{host}:{key}")} for host in hosts]
        return Done(result={"project": project, "queued": queued})

    def read(self, project: str, bay_of: BayOf | None = None) -> Outcome:
        """The observations of a Project's Resolve project copies, per Bay, with coverage. A Bay with none is `no_observation`. `bay_of` ties a
        not-ready heartbeat to its Bay by serial; without it heartbeats are not read."""
        from t6.verbs import Done, Refused
        links = self._links(project)
        if not links:
            return Refused(rule="project", reason="Project has no Resolve-project Media location")
        names = {link.ref.rsplit("/", 1)[-1] for link in links}
        now = self.registry._clock()
        with self.registry._transaction() as db:
            bays = db.execute("SELECT bays.id, bindings.page_id FROM bays LEFT JOIN bindings ON bindings.project_id = bays.id "
                              "AND bindings.system = 'notion' AND bindings.active = 1 ORDER BY bays.id").fetchall()
            coverage = {row[0]: row[1:] for row in db.execute("SELECT bay_id, host, observed_at, result, reason, resolve_version FROM bay_stamp_coverage").fetchall()}
            copies = db.execute("SELECT bay_id, project_name, project_unique_id, matched_by, host, resolve_version, observed_at, timelines "
                                "FROM bay_stamp_observations ORDER BY bay_id, observed_at DESC, copy_key").fetchall()
            scans = dict(db.execute("SELECT bay_id, report FROM bay_scan_reports").fetchall())
            heartbeats = AgentHeartbeats(self.registry).latest(db)
        not_ready = _not_ready(heartbeats, bay_of)
        listed = []
        for bay_id, page_id in bays:
            seen = [{"project_name": row[1], "project_unique_id": row[2], "matched_by": row[3], "host": row[4], "resolve_version": row[5],
                     "observed_at": _iso(row[6]), "status": _status("observed", None, row[6], now), "timelines": json.loads(row[7])}
                    for row in copies if row[0] == bay_id and row[1] in names]
            others = _other_copies(json.loads(scans[bay_id])["local_copies"], names, seen) if bay_id in scans else []
            last = coverage.get(bay_id)
            attempt = None if last is None else {"status": _status(last[2], last[3], last[1], now), "result": last[2], "reason": last[3],
                                                 "observed_at": _iso(last[1]), "host": last[0], "resolve_version": last[4]}
            newest = max((row[6] for row in copies if row[0] == bay_id and row[1] in names), default=None)
            status = _bay_status(last, seen, newest, now)
            beat = not_ready.get(bay_id) if not any(copy["status"] == "observed" for copy in seen) else None
            if beat is not None:
                status = f"not_inspected: {beat['reason_code']}"
                beat = {**beat, "last_seen": _iso(beat["last_seen"])}
            listed.append({"bay_id": bay_id, "page_id": page_id, "status": status, "coverage": attempt, "heartbeat": beat, "copies": seen,
                           "other_copies": others})
        return Done(result={"project": project, "resolve_projects": sorted(names), "bays": listed})
