"""Adapters for the agent's child-process tests. They run in a spawned child, so they live in an importable module and pickle."""
from __future__ import annotations

import os
import time

from t6.apps.agent.adapter import Readiness
from t6.apps.agent.jobs import Job

KIND = "test.job"
RESTORE = {"drp": "/Turnover/backups/x/WED.drp", "drt": "/Turnover/backups/x/MAIN.drt", "otio": "/Turnover/backups/x/MAIN.otio"}


class ScriptedAdapter:
    """Runs the job's payload `step`: `report` (done), `sleep` (hangs), `restore_then_sleep` (records a restore point, then hangs),
    `exit` (the process dies without an outcome), `extend` (extends, then reports)."""

    name = "test"
    kinds: tuple[str, ...] = (KIND,)

    def ready(self) -> Readiness:
        return Readiness(True, None, "1.0", [])

    def mcp_up(self) -> bool:
        return False

    def run(self, job: Job) -> str:
        step = job.payload["step"]
        if step == "restore_then_sleep":
            job.note({"resolve_version": "19.1", "restore_point": RESTORE})
        if step in ("sleep", "restore_then_sleep"):
            time.sleep(120)
        if step == "exit":
            os._exit(3)
        if step == "extend":
            job.extend()
        job.report({"pid": os.getpid()})
        return "done"


class SlowToStartAdapter(ScriptedAdapter):
    """A `ScriptedAdapter` whose child takes `delay` seconds to start: unpickling it in the spawned child sleeps, as a slow import
    or a busy machine would, before the job's own code runs."""

    def __init__(self, delay: float) -> None:
        self.delay = delay

    def __setstate__(self, state: dict[str, float]) -> None:
        time.sleep(state["delay"])
        self.__dict__.update(state)


def answer(value: int) -> int:
    return value * 2


def hang(value: int) -> int:
    time.sleep(120)
    return value


def broken(value: int) -> int:
    raise ValueError(f"bad value {value}")
