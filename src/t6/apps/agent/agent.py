"""The agent loop (spec #856): ready kinds, claim, one job at a time in a child process, heartbeat.

Each round asks every adapter `ready()`, then claims only the ready kinds (#858), so a closed app or a busy scripting connection
leaves its jobs queued, not failed. A paused agent asks no adapter and claims nothing; a job already running finishes. The heartbeat
goes out every `HEARTBEAT_SECONDS`, also while a job runs, and `status.json` is rewritten with it each time.
"""
from __future__ import annotations

import datetime as dt
import time
from collections.abc import Callable, Sequence
from importlib.metadata import version as installed_version
from typing import Any, Protocol

from t6.client import APIError

from .adapter import Adapter, Readiness
from .child import run_in_child
from .home import AgentHome
from .jobs import Job, JobClient, run_job, utc_now

HEARTBEAT_SECONDS = 30.0
POLL_SECONDS = 10.0
_APPS = ("resolve", "premiere")


class AgentClient(JobClient, Protocol):
    def agent_claim(self, kinds: Sequence[str] | None = None) -> dict[str, Any] | None: ...
    def agent_heartbeat(self, report: dict[str, Any]) -> None: ...


class Runner(Protocol):
    def __call__(self, adapter: Adapter, data: dict[str, Any], client: JobClient, *, limit: float, tick: Callable[[], None]) -> str: ...


def run_inline(adapter: Adapter, data: dict[str, Any], client: JobClient, *, limit: float, tick: Callable[[], None]) -> str:
    """The job in this process, with no time limit: for tests against the fake Resolve and for debugging."""
    return run_job(adapter.run, Job(data, client))


class Agent:
    def __init__(self, client: AgentClient, adapters: Sequence[Adapter], home: AgentHome, *, runner: Runner = run_in_child,
                 clock: Callable[[], float] = time.monotonic, now: Callable[[], dt.datetime] = utc_now, version: str | None = None,
                 serial: Callable[[], str] | None = None) -> None:
        """`serial` reads the Mac's serial number for the heartbeat, which ties the Mac to its Bay (#381); without it none is sent."""
        self.client, self.adapters, self.home, self.runner, self.clock, self.now = client, list(adapters), home, runner, clock, now
        self.serial_source = serial
        self.serial: str | None = None
        self.config = home.config()
        self.version = version or installed_version("t6")
        self.current_job: int | None = None
        self.readiness: dict[str, Readiness] = {a.name: Readiness(False, "Not checked yet") for a in self.adapters}
        self.mcp: dict[str, bool] = {a.name: False for a in self.adapters}
        self.last_heartbeat: float | None = None

    def check_ready(self) -> list[str]:
        """Ask each adapter (unless paused); the ready kinds."""
        pause = self.home.pause()
        for adapter in self.adapters:
            self.readiness[adapter.name] = (Readiness(False, f"Paused by {pause['by']} at {pause['at']}") if pause else adapter.ready())
            self.mcp[adapter.name] = adapter.mcp_up()
        return [kind for adapter in self.adapters if self.readiness[adapter.name].ready for kind in adapter.kinds]

    def report(self) -> dict[str, Any]:
        """The heartbeat (#858): versions, each adapter ready or not and why (with a reason code where the adapter has one), MCP status, open
        projects, pause, current job, and the Mac's serial when the agent has one (#381)."""
        pause = self.home.pause()
        projects: dict[str, list[str]] = {app: [] for app in _APPS}
        adapters = []
        for adapter in self.adapters:
            ready = self.readiness[adapter.name]
            adapters.append({"name": adapter.name, "kinds": list(adapter.kinds), "ready": ready.ready, "reason": ready.reason,
                             "reason_code": ready.code, "app_version": ready.app_version, "mcp_up": self.mcp[adapter.name]})
            if adapter.name in projects:
                projects[adapter.name] = list(ready.projects)
        report = {"agent_version": self.version, "adapters": adapters, "projects": projects,
                  "pause": {"who": pause["by"], "when": pause["at"]} if pause else None, "current_job": self.current_job}
        serial = self._serial()
        return report if serial is None else {**report, "serial": serial}

    def _serial(self) -> str | None:
        """The Mac's serial, read once; None without a source or while it cannot be read (the next heartbeat tries again)."""
        if self.serial is None and self.serial_source is not None:
            try:
                self.serial = self.serial_source()
            except Exception:
                return None
        return self.serial

    def heartbeat(self) -> dict[str, Any]:
        """Send the heartbeat and rewrite `status.json` with it, sent or not."""
        report = self.report()
        try:
            self.client.agent_heartbeat(report)
            delivered, error = True, None
        except APIError as failure:
            delivered, error = False, str(failure)
        self.home.write_status({"at": self.now().isoformat(timespec="seconds"), "delivered": delivered, "error": error, "heartbeat": report})
        self.last_heartbeat = self.clock()
        return report

    def tick(self) -> None:
        if self.last_heartbeat is None or self.clock() - self.last_heartbeat >= HEARTBEAT_SECONDS:
            self.heartbeat()

    def run_once(self) -> str | None:
        """One round: the job's outcome, or None when nothing was claimed."""
        kinds = self.check_ready()
        self.tick()
        if not kinds:
            return None
        data = self.client.agent_claim(kinds)
        if data is None:
            return None
        adapter = next((a for a in self.adapters if data["kind"] in a.kinds), None)
        if adapter is None:
            Job(data, self.client).fail(f"This agent does not run jobs of kind {data['kind']!r}")
            return "failed"
        self.current_job = int(data["job_id"])
        self.heartbeat()
        try:
            return self.runner(adapter, data, self.client, limit=self.config.limits[str(data["kind"])], tick=self.tick)
        finally:
            self.current_job = None
            self.heartbeat()

    def run_forever(self, sleep: Callable[[float], None] = time.sleep, poll: float = POLL_SECONDS) -> None:
        while True:
            try:
                outcome = self.run_once()
            except APIError:
                outcome = None
            if outcome is None:
                sleep(poll)
