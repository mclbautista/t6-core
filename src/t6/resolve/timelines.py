"""Resolve timelines as a reader shows them: name, Resolve unique id and the first-frame marker stamp.

The stamp is the `t6t_` ID in the custom data of a marker at the timeline's first frame. Reading it needs
Resolve running or the bay scanner, so the reader is a seam. `ScriptingTimelines` reads through the Resolve
scripting API and writes nothing: the stamp is written by the T6 agent's `timeline.stamp` (#863). It
closes every project it loads (Resolve locks a loaded project until it is closed) and makes the database that
was current before current again. `markers` reads the markers of a timeline (#751) and writes nothing, not even a save.
"""

from __future__ import annotations

import importlib
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Protocol

from t6.resolve.markers import MarkerFailure, TimelineMarkers, timeline_markers

FIRST_FRAME = 0  # marker frame ids count from the timeline's start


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


def scripting_resolve() -> Any:
    """The running Resolve app from `DaVinciResolveScript` (shipped with Resolve Studio), or None when Resolve is not
    running. A module that cannot be imported raises ImportError: that is a broken install, not Resolve being closed."""
    return importlib.import_module("DaVinciResolveScript").scriptapp("Resolve")


class ScriptingTimelines:
    """The real `TimelineReader`. `resolve` returns the Resolve app object, or None
    when Resolve is not running; production passes `scripting_resolve`, tests a fake."""

    def __init__(self, resolve: Callable[[], Any] = scripting_resolve) -> None:
        self._resolve = resolve

    def timelines(self, resolve_project: str) -> tuple[ResolveTimeline, ...] | None:
        found = self.read(resolve_project)
        return None if isinstance(found, StampFailure) else found

    def read(self, resolve_project: str) -> tuple[ResolveTimeline, ...] | StampFailure:
        with self._opened(resolve_project) as loaded:
            if isinstance(loaded, StampFailure):
                return loaded
            return tuple(_timeline(t) for t in _scripted(loaded[1]))

    def markers(self, resolve_project: str, stamp: str) -> TimelineMarkers | MarkerFailure:
        """The markers of the timeline carrying `stamp`, in frame order, without the stamp marker. Reads only: nothing is
        added, changed, deleted or saved."""
        with self._opened(resolve_project) as loaded:
            if isinstance(loaded, StampFailure):
                return MarkerFailure(loaded.reason)
            found = [t for t in _scripted(loaded[1]) if t.GetMarkerCustomData(FIRST_FRAME) == stamp]
            if not found:
                return MarkerFailure("No timeline of the Resolve project carries that stamp")
            if len(found) > 1:
                return MarkerFailure("More than one timeline carries that stamp (a duplicate)")
            return timeline_markers(found[0], stamp)

    @contextmanager
    def _opened(self, resolve_project: str) -> Iterator[tuple[Any, Any] | StampFailure]:
        """Load `<database>/<folder>/.../<project>` for the block: the project manager and the project, or why not.
        After the block the project is closed, unless it was already the current project, and the database that was
        current before is made current again."""
        parts = resolve_project.split("/")
        if len(parts) < 2 or not all(parts):
            yield StampFailure("The Resolve project ref must be <database>/<folder>/<project>")
            return
        resolve = self._resolve()
        if resolve is None:
            yield StampFailure("Resolve is not running")
            return
        manager = resolve.GetProjectManager()
        database, name = parts[0], parts[-1]
        before = manager.GetCurrentDatabase() or {}
        current = manager.GetCurrentProject()
        was_current = before.get("DbName") == database and bool(current) and current.GetName() == name
        loaded = self._load(manager, database, parts[1:-1], name)
        try:
            yield loaded if isinstance(loaded, StampFailure) else (manager, loaded)
        finally:
            if not isinstance(loaded, StampFailure) and not was_current:
                manager.CloseProject(loaded)
            if before and (manager.GetCurrentDatabase() or {}).get("DbName") != before.get("DbName"):
                manager.SetCurrentDatabase(before)

    @staticmethod
    def _load(manager: Any, database: str, folders: list[str], name: str) -> Any:
        """The project `name` in `database`/`folders`, loaded, or why not."""
        if (manager.GetCurrentDatabase() or {}).get("DbName") != database:
            wanted = [d for d in manager.GetDatabaseList() or [] if d.get("DbName") == database]
            if not wanted or not manager.SetCurrentDatabase(wanted[0]):
                return StampFailure(f"The Resolve database {database!r} is missing or cannot be opened")
        if not manager.GotoRootFolder() or not all(manager.OpenFolder(f) for f in folders):
            return StampFailure("The Resolve project folder is missing")
        if name not in (manager.GetProjectListInCurrentFolder() or []):
            return StampFailure("The Resolve project is missing")
        project = manager.LoadProject(name)
        if not project:
            return StampFailure("The Resolve project cannot be loaded (locked or open elsewhere)")
        return project


def _scripted(project: Any) -> list[Any]:
    return [project.GetTimelineByIndex(i) for i in range(1, int(project.GetTimelineCount()) + 1)]


def _timeline(scripted: Any) -> ResolveTimeline:
    return ResolveTimeline(uuid=scripted.GetUniqueId(), name=scripted.GetName(), stamp=scripted.GetMarkerCustomData(FIRST_FRAME) or None)
