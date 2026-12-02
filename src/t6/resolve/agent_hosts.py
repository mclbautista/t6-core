"""Pick the agent host for a Project's Resolve job from the agents' heartbeats (#862, spec #856 D7).

Each observed Mac reports its open Resolve projects as `<database>/<folder>/<project>` refs. A ref maps to a Project through the active
Media location of kind `resolve-project` with that ref, else through `project resolve` (`HostNames.project_of`). The one Mac with the
Project open is the host. With none or more than one, the choices are the Macs with the Project open, or else every observed Mac whose
agent runs Resolve jobs, each labelled with its Machine name (`HostNames.machine_name`), else its host name. An unobserved Mac is never
picked or offered.
"""
from __future__ import annotations

from typing import Any, Protocol

from t6.registry.sqlite import SqliteProjectRegistry
from t6.resolve.agent_heartbeats import AgentHeartbeats
from t6.resolve.agent_jobs import APPLY


class HostNames(Protocol):
    """The Notion side of the pick. The server reads both with `project resolve` and `machine list`."""

    def project_of(self, resolve_project: str) -> str | None:
        """The T6 Project ID a Resolve project ref names, or None when it names none for sure."""

    def machine_name(self, host: str) -> str | None:
        """The name staff know the Mac by, or None."""


def pick_host(registry: SqliteProjectRegistry, project: str, names: HostNames | None) -> str | list[dict[str, str]]:
    """The host with `project` open in Resolve, or the labelled choices `[{host, label}]` for a person when there is not exactly one."""
    observed = [row for row in AgentHeartbeats(registry).latest() if row['observed']]
    with registry._transaction() as db:
        located = dict(db.execute("SELECT ref, project_id FROM media_locations WHERE kind = 'resolve-project' AND active = 1").fetchall())

    def project_of(ref: str) -> str | None:
        return located.get(ref) or (names.project_of(ref) if names is not None else None)

    open_here: list[str] = [row['host'] for row in observed if any(project_of(ref) == project for ref in row['projects']['resolve'])]
    if len(open_here) == 1:
        return open_here[0]
    hosts: list[str] = open_here or [row['host'] for row in observed if _runs_resolve(row)]
    return [{'host': host, 'label': (names.machine_name(host) if names is not None else None) or host} for host in hosts]


def _runs_resolve(row: dict[str, Any]) -> bool:
    return any(APPLY in adapter['kinds'] for adapter in row['adapters'])
