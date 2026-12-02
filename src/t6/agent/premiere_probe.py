"""The `premiere.probe` job (resolve-automation#3, spec #771, API #786), moved from resolve-automation (#860). The Premiere adapter is #866.

Read-only on an assistant editor's Premiere Mac: read the live structure of the active sequence through the Premiere MCP and export
its XML into the package's turnover folder. Nothing in the Premiere project changes.

    report = probe(payload, premiere)     # payload: the claimed job's payload {"host", "turnover"}
    client.agent_report(job_id, token, report)

`report` is exactly what the API accepts for this kind: `{premiere_version, structure, xml}`, `xml` being the export's path.
A `ProbeFailed` is for `agent_fail(job_id, token, str(error))`. The Premiere adapter (#866) registers `probe` for kind
`premiere.probe` and supplies `premiere`, an object with two methods:

- `call(tool, arguments) -> dict`: one Premiere MCP tool call. The probe only names tools in `READ_ONLY_TOOLS`.
- `export_xml(sequence_id, path)`: write the sequence's XML to `path`. The adapter owns the MCP tool behind it.
"""
from __future__ import annotations

import datetime as dt
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol

KIND = "premiere.probe"
READ_ONLY_TOOLS = frozenset({"verify_premiere_connection", "inspect_project_uxp", "inspect_sequence_structure_uxp"})
MAX_ITEMS = 512  # inspect_sequence_structure_uxp fails (does not truncate) above this many clips: ask for one track at a time


class ProbeFailed(RuntimeError):
    """The probe cannot finish; the message is the reason for `agent_fail`."""


class Premiere(Protocol):
    def call(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any]: ...
    def export_xml(self, sequence_id: str, path: str) -> None: ...


def probe(payload: dict[str, Any], premiere: Premiere, *, now: Callable[[], dt.datetime] = lambda: dt.datetime.now(dt.timezone.utc)) -> dict[str, Any]:
    """Run one probe job: the report `{premiere_version, structure, xml}`. Raises `ProbeFailed` with the reason."""
    turnover = _turnover(payload.get("turnover"))
    if not _call(premiere, "verify_premiere_connection", {}).get("connected"):
        raise ProbeFailed("Premiere is not connected (is the UXP panel open?)")
    info = _call(premiere, "inspect_project_uxp", {})
    sequence = info.get("active_sequence")
    version = info.get("premiere_version")
    if not isinstance(sequence, dict) or not sequence.get("id"):
        raise ProbeFailed("Premiere has no active sequence to probe")
    if not isinstance(version, str) or not version.strip():
        raise ProbeFailed("Premiere did not report its version")
    tracks = [_track(premiere, t) for t in sequence.get("tracks") or ()]
    structure = {"project": info.get("name"), "sequence": {"id": sequence["id"], "name": sequence.get("name")}, "tracks": tracks}
    xml = turnover / f"premiere-probe-{now().astimezone(dt.timezone.utc):%Y%m%dT%H%M%SZ}.xml"
    try:
        premiere.export_xml(str(sequence["id"]), str(xml))
    except Exception as error:
        xml.unlink(missing_ok=True)
        raise ProbeFailed(f"XML export failed: {error}") from error
    if not xml.is_file() or xml.stat().st_size == 0:
        xml.unlink(missing_ok=True)
        raise ProbeFailed("XML export is empty or missing")
    return {"premiere_version": version.strip(), "structure": structure, "xml": str(xml)}


def _turnover(value: object) -> Path:
    if not isinstance(value, str) or not os.path.isabs(value) or not Path(value).is_dir():
        raise ProbeFailed("turnover is not an existing absolute folder")
    return Path(value)


def _call(premiere: Premiere, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    assert tool in READ_ONLY_TOOLS, tool  # a probe never writes Premiere
    try:
        result = premiere.call(tool, arguments)
    except Exception as error:
        raise ProbeFailed(f"Premiere call {tool} failed: {error}") from error
    if not isinstance(result, dict):
        raise ProbeFailed(f"Premiere call {tool} returned no data")
    return result


def _track(premiere: Premiere, track: dict[str, Any]) -> dict[str, Any]:
    kind, index = track["kind"], track["index"]
    data = _call(premiere, "inspect_sequence_structure_uxp", {"track_kind": kind, "track_index": index, "max_items": MAX_ITEMS})
    return {"kind": kind, "index": index, "clips": list(data.get("clips") or ())}
