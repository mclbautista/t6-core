"""Pick the agent host for a Project's Resolve job from the agents' heartbeats (#862, spec #856 D7).

Each observed Mac reports its open Resolve projects as `<database>/<folder>/<project>` refs. A ref maps to a Project through the active
Media location of kind `resolve-project` with that ref, else through `project resolve` (`HostNames.project_of`). The one Mac with the
Project open is the host. With none or more than one, the choices are the Macs with the Project open, or else every observed Mac whose
agent runs Resolve jobs, each labelled with its Machine name (`HostNames.machine_name`), else its host name. An unobserved Mac is never
picked or offered.
"""
from __future__ import annotations

import sqlite3
from typing import Any, Protocol

from t6.projects.registry.sqlite import SqliteProjectRegistry
from t6.integrations.resolve.agent_heartbeats import AgentHeartbeats
from t6.integrations.resolve.agent_jobs import APPLY


class HostNames(Protocol):
    """The Notion side of the pick. The server reads both with `project resolve` and `machine list`."""

    def project_of(self, resolve_project: str) -> str | None:
        """The T6 Project ID a Resolve project ref names, or None when it names none for sure."""

    def machine_name(self, host: str) -> str | None:
        """The name staff know the Mac by, or None."""


def _open_here(registry: SqliteProjectRegistry, project: str, names: HostNames | None,
               db: sqlite3.Connection | None = None) -> tuple[list[dict[str, Any]], list[str]]:
    """The observed Macs, and those of them with `project` open in Resolve. `db` reads inside the caller's transaction."""
    observed = [row for row in AgentHeartbeats(registry).latest(db) if row['observed']]
    query = "SELECT ref, project_id FROM media_locations WHERE kind = 'resolve-project' AND active = 1"
    if db is not None:
        located = dict(db.execute(query).fetchall())
    else:
        with registry._transaction() as own:
            located = dict(own.execute(query).fetchall())

    def project_of(ref: str) -> str | None:
        return located.get(ref) or (names.project_of(ref) if names is not None else None)

    return observed, [row['host'] for row in observed if any(project_of(ref) == project for ref in row['projects']['resolve'])]


def open_hosts(registry: SqliteProjectRegistry, project: str, names: HostNames | None) -> list[str]:
    """Every observed Mac with `project` open in Resolve, by host name (an on-demand `bay stamps refresh` asks each of them)."""
    return _open_here(registry, project, names)[1]


def pick_host(registry: SqliteProjectRegistry, project: str, names: HostNames | None, *, open_only: bool = False,
              db: sqlite3.Connection | None = None) -> str | list[dict[str, str]]:
    """The host with `project` open in Resolve, or the labelled choices `[{host, label}]` for a person when there is not exactly one.
    `open_only` offers only Macs with the Project open, so no Mac with it open is `[]` (a read refuses then, #870). `db` reads inside the
    caller's transaction."""
    observed, open_here = _open_here(registry, project, names, db)
    if len(open_here) == 1:
        return open_here[0]
    hosts: list[str] = open_here or ([] if open_only else [row['host'] for row in observed if _runs_resolve(row)])
    return [{'host': host, 'label': (names.machine_name(host) if names is not None else None) or host} for host in hosts]


def _runs_resolve(row: dict[str, Any]) -> bool:
    return any(APPLY in adapter['kinds'] for adapter in row['adapters'])
