"""The adapter contract (spec #856 D3): the part of the agent for one app.

An adapter declares its job `kinds` and answers `ready()` and `run(job)`. `ready()` runs before every claim, so a closed app leaves
its jobs queued instead of failed. Its app's MCP status is `mcp_up()`, reported apart: it never blocks a job.

`run(job)` runs in the job's child process (`t6.apps.agent.child`), so an adapter must pickle: hold module-level functions, not lambdas.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol

from .jobs import Job


@dataclass(frozen=True)
class Readiness:
    """`ready()`'s answer: whether the adapter's kinds may be claimed now, and if not, why. `app_version` and `projects` (the open
    projects) go into the heartbeat. `code` is the reason as a code where the adapter has one (the Resolve adapter's are
    `t6.apps.agent.observe.NOT_INSPECTED`); a pause or a readiness not checked yet has none."""
    ready: bool
    reason: str | None = None
    app_version: str | None = None
    projects: list[str] = field(default_factory=list)
    code: str | None = None


class Adapter(Protocol):
    name: str
    kinds: tuple[str, ...]

    def ready(self) -> Readiness: ...
    def mcp_up(self) -> bool: ...
    def run(self, job: Job) -> str: ...
