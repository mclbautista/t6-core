"""The `resolve.observe` job (#381, docs/bay-stamp-observation.md): read the timeline stamps of the one project that is open in Resolve.

Read-only by construction. The job makes only these scripting calls: `GetVersionString`, `GetProjectManager`, `GetCurrentProject`,
`GetName`, `GetUniqueId` (when the project has it), `GetTimelineCount`, `GetTimelineByIndex`, `GetMarkers` and `GetMarkerCustomData`. It
never loads, switches, opens, saves, imports, exports, archives or renders, never changes the current timeline or database, and never
writes a marker. Another project on the Mac is never touched, so the editor at work is not disturbed.

The report is always one of three results, each with a reason where it is not `observed`:

- `observed`: the open project was read; every timeline has a `stamp` or the explicit result `no_stamp`.
- `not_inspected`: nothing was read. `resolve_not_running`, `no_project_open` or `scripting_unavailable`.
- `failed`: a read went wrong. A `None` from a call that must return a value is `scripting_not_ready` (a Resolve just woken from
  sleep answers `None`), never an empty result or `no_stamp`.
"""
from __future__ import annotations

import re
import subprocess
from collections.abc import Callable
from typing import Any

from .jobs import Job
from .operations import first_frame_stamp
from .session import ResolveBlocked

SERIAL_CALL = ("/usr/sbin/ioreg", "-c", "IOPlatformExpertDevice", "-d", "2")
SCRIPTING_NOT_READY = "scripting_not_ready"


class NotReady(Exception):
    """A scripting call that must return a value answered `None`."""


def machine_serial() -> str:
    """The Mac's `IOPlatformSerialNumber`: the one fact the API ties to a Bay (ADR 0008 decision 4)."""
    out = subprocess.run(SERIAL_CALL, capture_output=True, text=True, timeout=10, check=True).stdout
    found = re.search(r'"IOPlatformSerialNumber"\s*=\s*"([^"]+)"', out)
    if found is None:
        raise RuntimeError("ioreg did not give a serial number")
    return found.group(1)


def _need(value: Any) -> Any:
    if value is None:
        raise NotReady()
    return value


def _timeline(project: Any, index: int) -> dict[str, Any]:
    timeline = _need(project.GetTimelineByIndex(index))
    name, unique_id = _need(timeline.GetName()), _need(timeline.GetUniqueId())
    _need(timeline.GetMarkers())
    stamp = first_frame_stamp(timeline)[1]
    stamp = stamp if stamp is not None and stamp.startswith("t6t_") else None
    return {"name": str(name), "unique_id": str(unique_id), "stamp": stamp, "result": "no_stamp" if stamp is None else "stamped"}


def _read(resolve: Any) -> dict[str, Any]:
    version = _need(resolve.GetVersionString())
    project = _need(resolve.GetProjectManager()).GetCurrentProject()
    if project is None:
        return {"result": "not_inspected", "reason": "no_project_open", "resolve_version": str(version)}
    name = _need(project.GetName())
    getter = getattr(project, "GetUniqueId", None)  # not in every Resolve version: then the copy is matched by name
    answered = getter() if getter is not None else None
    unique_id = str(answered) if answered else None
    count = _need(project.GetTimelineCount())
    timelines = [_timeline(project, index) for index in range(1, int(count) + 1)]
    return {"result": "observed", "reason": None, "resolve_version": str(version), "timelines": timelines,
            "project": {"name": str(name), "unique_id": unique_id, "matched_by": "unique_id" if unique_id else "name"}}


def observe(connect: Callable[[], Any]) -> dict[str, Any]:
    """The observation of the open project as the report's body; never raises."""
    base: dict[str, Any] = {"resolve_version": None, "project": None, "timelines": []}
    try:
        try:
            resolve = connect()
        except ResolveBlocked:
            raise
        except Exception:  # the scripting module cannot be imported or loaded: free edition, scripting off, wrong Python
            return {**base, "result": "not_inspected", "reason": "scripting_unavailable"}
        if resolve is None:
            return {**base, "result": "not_inspected", "reason": "resolve_not_running"}
        return {**base, **_read(resolve)}
    except NotReady:
        return {**base, "result": "failed", "reason": SCRIPTING_NOT_READY}
    except ResolveBlocked as error:
        return {**base, "result": "failed", "reason": str(error)[:300]}
    except Exception as error:
        return {**base, "result": "failed", "reason": f"{type(error).__name__}: {error}"[:300]}


def handle_observe(job: Job, connect: Callable[[], Any], serial: Callable[[], str]) -> str:
    """Read the open project and report it; the report says what was read, what was not and why."""
    try:
        machine = serial()
    except Exception as error:
        job.fail(f"The Mac's serial number cannot be read: {error}")
        return "failed"
    observed_at = job.now().isoformat(timespec="seconds")
    job.report({"serial": machine, "observed_at": observed_at, **observe(connect)})
    return "done"

