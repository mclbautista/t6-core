"""Resolve timelines as a reader shows them: name, Resolve unique id and the first-frame marker stamp.

The stamp is the `t6t_` ID in the custom data of a marker at the timeline's first frame. Reading it needs
Resolve running or the bay scanner, so the reader is a seam (`TimelineReader`). The stamp is written by the
T6 agent's `timeline.stamp` (#863); the legacy worker's scripting reader is gone (#861).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True, slots=True, kw_only=True)
class ResolveTimeline:
    """One timeline in one Resolve project. `uuid` changes on duplicate and import; `stamp` is None when unstamped."""

    uuid: str
    name: str
    stamp: str | None


class TimelineReader(Protocol):
    def timelines(self, resolve_project: str) -> tuple[ResolveTimeline, ...] | None:
        """The timelines of the Resolve project `<database>/<folder>/<project>`, or None when it cannot be read."""
        ...


@dataclass(frozen=True, slots=True)
class StampFailure:
    """Why the timelines could not be read."""

    reason: str
