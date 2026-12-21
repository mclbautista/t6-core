"""The Resolve adapter (spec #856 D3, D13): kinds `resolve.plan`, `resolve.apply` and the read-only `resolve.markers` (#870) and `resolve.observe` (#381).

Ready when Resolve is running, a scripting test call succeeds and a project is open; the agent adds "not paused". When it is not
ready the heartbeat carries the reason as a code too (#381): `resolve_not_running` (the Resolve process is not running),
`scripting_unavailable` (the process runs but scripting does not answer, is not set to Local or the test call fails) or
`no_project_open`. If another
scripting client (Resolve's built-in MCP during hand work) holds the connection, the test call fails and nothing is claimed. Whether
Resolve's MCP is on is reported apart (`mcp_up`) and never blocks a Resolve job; Resolve jobs never use an MCP (D8).

On a Mac, `ResolveAdapter.installed()` connects through `DaVinciResolveScript`, imported inside each child process, and runs the
readiness test in a child too, so a hung scripting call never hangs the agent.
Each scripting call in a job runs under `call_limit` (`t6.apps.agent.timed`): past it the job fails with `resolve_blocked`.
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import functools
import importlib
import os
import socket
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .adapter import Readiness
from .child import call_in_child
from .home import default_home
from .observe import NO_PROJECT_OPEN, RESOLVE_NOT_RUNNING, SCRIPTING_UNAVAILABLE, handle_observe, machine_serial, resolve_running
from .jobs import APPLY, MARKERS, OBSERVE, PLAN, Job, handle_apply, handle_markers, handle_plan, utc_now
from .timed import timed_connect

SCRIPT_API = "/Library/Application Support/Blackmagic Design/DaVinci Resolve/Developer/Scripting"
SCRIPT_LIB = "/Applications/DaVinci Resolve/DaVinci Resolve.app/Contents/Libraries/Fusion/fusionscript.so"
READY_TIMEOUT = 30.0
CALL_LIMIT = 120.0  # seconds for one scripting call in a job (#579 rule 2); a longer wait is a blocked Resolve
CLOSED = "Resolve is not running, or its external scripting is not set to Local"
NOT_RUNNING = "Resolve is not running"
NO_SCRIPTING = "Resolve is running, but its external scripting does not answer (is it set to Local?)"


def scriptapp() -> Any:
    """One `scriptapp("Resolve")` connection, or None when Resolve is not running. Paths as t6-netops infra/resolve-worker/install.sh,
    unless `RESOLVE_SCRIPT_API` and `RESOLVE_SCRIPT_LIB` are set."""
    api = os.environ.setdefault("RESOLVE_SCRIPT_API", SCRIPT_API)
    os.environ.setdefault("RESOLVE_SCRIPT_LIB", SCRIPT_LIB)
    modules = os.path.join(api, "Modules")
    if modules not in sys.path:
        sys.path.append(modules)
    try:
        script = importlib.import_module("DaVinciResolveScript")
    except ImportError as error:
        raise RuntimeError(f"DaVinciResolveScript cannot be imported from {modules}: {error}") from error
    return script.scriptapp("Resolve")


def inspect_resolve(connect: Callable[[], Any]) -> Readiness:
    """The scripting test call: connect, read the version and the open project."""
    resolve = connect()
    if resolve is None:
        return Readiness(False, CLOSED, code=RESOLVE_NOT_RUNNING)
    try:
        version = resolve.GetVersionString()
        manager = resolve.GetProjectManager()
        project = manager.GetCurrentProject() if manager is not None else None
        name = project.GetName() if project is not None else None
    except Exception as error:
        return Readiness(False, f"The Resolve scripting test call failed: {error}", code=SCRIPTING_UNAVAILABLE)
    if manager is None or not version:
        return Readiness(False, "The Resolve scripting test call failed (is another scripting client, such as Resolve's MCP, connected?)",
                         code=SCRIPTING_UNAVAILABLE)
    if not name:
        return Readiness(False, "Resolve has no open project", str(version), code=NO_PROJECT_OPEN)
    return Readiness(True, None, str(version), [str(name)])


def port_open(port: int, host: str = "127.0.0.1", timeout: float = 0.5) -> bool:
    try:
        with socket.create_connection((host, port), timeout):
            return True
    except OSError:
        return False


class ResolveAdapter:
    name = "resolve"
    kinds: tuple[str, ...] = (PLAN, APPLY, MARKERS, OBSERVE)

    def __init__(self, connect: Callable[[], Any], *, inspect: Callable[[], Readiness] | None = None, mcp_port: int | None = None,
                 now: Callable[[], dt.datetime] = utc_now, restore_root: Path | None = None, call_limit: float = CALL_LIMIT,
                 serial: Callable[[], str] = machine_serial, running: Callable[[], bool] | None = None) -> None:
        """`connect` makes one `scriptapp` connection (None: Resolve not running). `inspect` runs the test call (default: in this process,
        through `connect`). `mcp_port` is the 127.0.0.1 port of Resolve's built-in MCP, from the agent config; without it `mcp_up` is False.
        `now` names the restore point folder. `restore_root` takes the restore point of an apply that names no `turnover` (default
        `restore` in the agent's folder). `call_limit` is the time limit of each scripting call in a job: past it the job fails with
        `resolve_blocked` (#579 rule 2). `serial` gives the Mac's serial number, which a `resolve.observe` report carries (#381). `running` checks whether the Resolve
        process runs (`installed()` uses `pgrep`); without it a connection that answers nothing is read as Resolve not running."""
        self.serial, self.running = serial, running
        self.connect, self.inspect, self.mcp_port, self.now = connect, inspect, mcp_port, now
        self.restore_root, self.call_limit = restore_root, call_limit

    @classmethod
    def installed(cls, mcp_port: int | None = None) -> "ResolveAdapter":
        return cls(scriptapp, inspect=functools.partial(call_in_child, inspect_resolve, scriptapp, timeout=READY_TIMEOUT), mcp_port=mcp_port,
                   running=resolve_running)

    def _process(self) -> bool | None:
        """Whether the Resolve process runs, or None when there is no check or it failed."""
        try:
            return None if self.running is None else self.running()
        except Exception:
            return None

    def ready(self) -> Readiness:
        process = self._process()
        if process is False:
            return Readiness(False, NOT_RUNNING, code=RESOLVE_NOT_RUNNING)
        try:
            readiness = self.inspect() if self.inspect is not None else inspect_resolve(self.connect)
        except Exception as error:
            return Readiness(False, f"The Resolve scripting test call failed: {error}", code=SCRIPTING_UNAVAILABLE)
        if process and readiness.code == RESOLVE_NOT_RUNNING:  # the process runs, but scriptapp answered nothing
            return Readiness(False, NO_SCRIPTING, code=SCRIPTING_UNAVAILABLE)
        return readiness

    def mcp_up(self) -> bool:
        return self.mcp_port is not None and port_open(self.mcp_port)

    def run(self, job: Job) -> str:
        if job.kind == OBSERVE:  # read-only: it reads the open project and nothing else (`t6.apps.agent.observe`)
            connect = functools.partial(timed_connect, self.connect, self.call_limit)
            return handle_observe(dataclasses.replace(job, now=self.now), connect, self.serial, self.running)
        handler = {PLAN: handle_plan, APPLY: handle_apply, MARKERS: handle_markers}.get(job.kind)
        if handler is None:
            job.fail(f"The Resolve adapter does not run jobs of kind {job.kind!r}")
            return "failed"
        restore_root = None
        if job.kind == APPLY and not job.payload.get("turnover"):
            root = self.restore_root or default_home() / "restore"
            root.mkdir(parents=True, exist_ok=True)
            restore_root = str(root)
        connect = functools.partial(timed_connect, self.connect, self.call_limit)
        return handler(dataclasses.replace(job, now=self.now, restore_root=restore_root), connect)
