"""The timeline conflict report: duplicate and missing stamps over what Resolve running on the bays was read to hold (#274, ADR 0008 decision 7).

It only reads. It takes the observations `bay stamps` keeps (`t6.bays.stamps`, the T6 agent's read-only `resolve.observe` job) and the bay scan
reports, and writes nothing: no stamp, no fix, no Resolve call. Stamping and re-stamping stay with `timeline link` and `timeline restamp`.

What counts as a finding:

- `duplicates`: one stamp on more than one timeline inside one project copy that was read, and is not stale.
- `unstamped`: a timeline read in such a copy with the explicit result `no_stamp`.

What is never a finding: a Bay that read nothing, a failed or skipped read, a copy read more than 3 days ago (`not_current`) and a copy the scanner
knows but nobody read. These are `coverage`. The report never calls them unstamped, never calls the result clean and never claims every copy was
examined; `coverage.complete` is true only when every Bay has a current read and the scanner knows no copy that was not read.

The project-server copy is `identified` only on evidence: a copy read now whose project unique ID is the project server's ID for the Project and
that the Bay's fresh scan does not list as one of its local copies (a local copy that copied the ID cannot be told from the server copy). Anything
else is `not_identifiable` with the reason.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Any

from t6.bays.scan import BayScans
from t6.bays.stamps import BayStamps
from t6.projects.registry.sqlite import SqliteProjectRegistry

if TYPE_CHECKING:
    from t6.verbs import Outcome

COVERAGE_NOTE = ("Only the Bays and project copies listed under coverage were read. A Bay that read nothing, a failed or skipped read and a stale read "
                 "say nothing about its timelines: they are not unstamped timelines and not a clean scan.")


def _copy(bay_id: str, copy: Mapping[str, Any], server_copy: bool) -> dict[str, Any]:
    return {"bay_id": bay_id, "project_name": copy["project_name"], "project_unique_id": copy["project_unique_id"], "matched_by": copy["matched_by"],
            "observed_at": copy["observed_at"], "status": copy["status"], "project_server_copy": server_copy}


def canonical(bays: Sequence[Mapping[str, Any]], scans: Mapping[str, Mapping[str, Any]], server_uuid: str | None) -> dict[str, Any]:
    """Which read copy is the project server's, when that is actually shown."""
    if server_uuid is None:
        return {"status": "not_identifiable", "reason": "server_project_id_unknown", "bay_id": None}
    matches = [(bay["bay_id"], copy) for bay in bays for copy in bay["copies"] if copy["project_unique_id"] == server_uuid]
    if not matches:
        return {"status": "not_identifiable", "reason": "not_observed", "bay_id": None}
    current = [(bay_id, copy) for bay_id, copy in matches if copy["status"] == "observed"]
    if not current:
        return {"status": "not_identifiable", "reason": "only_stale_observations", "bay_id": None}
    proven = []
    for bay_id, copy in current:
        scan = scans.get(bay_id)
        if scan is None or scan["state"] != "fresh" or scan["status"] != "ok":
            continue  # without a fresh scan nothing shows the copy is not a local one
        if any(local["project_uuid"] == server_uuid for local in scan["local_copies"]):
            continue  # a local copy has the same ID: the two cannot be told apart
        proven.append(bay_id)
    if not proven:
        return {"status": "not_identifiable", "reason": "cannot_tell_from_bay_local_copy", "bay_id": None}
    if len(proven) > 1:
        return {"status": "not_identifiable", "reason": "more_than_one_candidate", "bay_id": None}
    return {"status": "identified", "reason": None, "bay_id": proven[0]}


def conflicts(project: str, stamps: Mapping[str, Any], scans: Sequence[Mapping[str, Any]], registered: Mapping[str, Mapping[str, Any]],
             server_uuid: str | None) -> dict[str, Any]:
    bays = stamps["bays"]
    identity = canonical(bays, {scan["bay_id"]: scan for scan in scans if scan["state"] != "no_report"}, server_uuid)
    duplicates: dict[str, dict[str, Any]] = {}
    unstamped: list[dict[str, Any]] = []
    not_current: list[dict[str, Any]] = []
    gaps: list[dict[str, Any]] = []
    coverage = []
    for bay in bays:
        bay_id = bay["bay_id"]
        read_now = [copy for copy in bay["copies"] if copy["status"] == "observed"]
        coverage.append({"bay_id": bay_id, "page_id": bay["page_id"], "status": bay["status"], "last_attempt": bay["coverage"],
                         "copies_read": len(read_now), "other_copies": bay["other_copies"]})
        if bay["status"] != "observed":
            gaps.append({"bay_id": bay_id, "status": bay["status"]})
        for other in bay["other_copies"]:
            gaps.append({"bay_id": bay_id, "status": other["status"], "project_name": other["project_name"], "project_uuid": other["project_uuid"]})
        for copy in bay["copies"]:
            server_copy = identity["bay_id"] == bay_id and copy["project_unique_id"] == server_uuid and copy["status"] == "observed"
            if copy["status"] != "observed":
                not_current.append(_copy(bay_id, copy, False))
                gaps.append({"bay_id": bay_id, "status": copy["status"], "project_name": copy["project_name"]})
                continue
            by_stamp: dict[str, list[dict[str, Any]]] = {}
            missing = []
            for timeline in copy["timelines"]:
                entry = {"name": timeline["name"], "unique_id": timeline["unique_id"]}
                if timeline["result"] == "no_stamp":
                    missing.append(entry)
                else:
                    by_stamp.setdefault(timeline["stamp"], []).append(entry)
            for stamp, held in by_stamp.items():
                if len(held) > 1:
                    row = duplicates.setdefault(stamp, {"stamp": stamp, "registered": registered.get(stamp), "copies": []})
                    row["copies"].append({**_copy(bay_id, copy, server_copy), "timelines": held})
            if missing:
                unstamped.append({**_copy(bay_id, copy, server_copy), "timelines": missing})
    return {"project": project, "resolve_projects": stamps["resolve_projects"], "canonical": identity, "duplicates": sorted(duplicates.values(), key=lambda row: row["stamp"]),
            "unstamped": unstamped, "not_current": not_current,
            "coverage": {"complete": bool(bays) and not gaps, "note": COVERAGE_NOTE, "bays": coverage, "gaps": gaps}}


class TimelineConflicts:
    def __init__(self, registry: SqliteProjectRegistry) -> None:
        self.registry = registry

    def read(self, project: str, server_uuid: Callable[[str], str | None] | None = None) -> Outcome:
        """The report for a Project; `server_uuid` maps its Resolve-project Media location ref to the project server's project ID, when known."""
        from t6.verbs import Done, Refused
        stamps = BayStamps(self.registry)
        read = stamps.read(project)
        if not isinstance(read, Done):
            return read
        listed = BayScans(self.registry).list()
        if not isinstance(listed, Done):
            return Refused(rule="bay", reason="Bay scan reports cannot be read")
        link = stamps._links(project)[0]
        with self.registry._transaction() as db:
            rows = db.execute("SELECT t.id, t.label, t.stamp_state, m.ref FROM timelines t JOIN media_locations m ON m.id = t.resolve_media_id "
                              "WHERE t.project_id = ?", (link.project_id,)).fetchall()
        registered = {row[0]: {"label": row[1], "stamp_state": row[2], "canonical_resolve_project": row[3]} for row in rows}
        return Done(result=conflicts(project, read.result, listed.result["bays"], registered, None if server_uuid is None else server_uuid(link.ref)))
