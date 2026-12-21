"""One Resolve connection per job, and the rule that the main timeline is current again on every path out."""
from __future__ import annotations

from typing import Any


class Refused(Exception):
    """The job must not touch Resolve (wrong project, unknown operation, no backup); the message is the reason."""


class ResolveBlocked(Exception):
    """A Resolve scripting call did not answer within its time limit (#579 rule 2); the message is the `resolve_blocked` reason."""


class Session:
    """One `scriptapp` connection. `main` is the timeline that was current when the job started."""

    def __init__(self, resolve: Any) -> None:
        self.resolve = resolve
        self.manager = resolve.GetProjectManager()
        self.project = self.manager.GetCurrentProject()
        if self.project is None:
            raise Refused("Resolve has no open project")
        main = self.project.GetCurrentTimeline()
        if main is None:
            raise Refused("The Resolve project has no current timeline")
        self.main = main
        self.main_name: str = main.GetName()
        self.pool = self.project.GetMediaPool()

    def __enter__(self) -> "Session":
        return self

    def __exit__(self, *exc: object) -> None:
        self.restore_main()

    def version(self) -> str:
        return str(self.resolve.GetVersionString())

    def restore_main(self) -> bool:
        """Make the main timeline current again; True when it is."""
        try:
            current = self.project.GetCurrentTimeline()
            if current is not None and current.GetName() == self.main_name:
                return True
            return bool(self.project.SetCurrentTimeline(self.find_timeline(self.main_name)))
        except Exception:
            return False

    def timelines(self) -> list[Any]:
        return [self.project.GetTimelineByIndex(i) for i in range(1, self.project.GetTimelineCount() + 1)]

    def find_timeline(self, name: str) -> Any:
        found = [t for t in self.timelines() if t.GetName() == name]
        if len(found) != 1:
            raise LookupError(f"{len(found)} timelines named {name!r}")
        return found[0]

    def pool_clips(self) -> list[Any]:
        out: list[Any] = []
        stack = [self.pool.GetRootFolder()]
        while stack:
            folder = stack.pop()
            out.extend(folder.GetClipList())
            stack.extend(folder.GetSubFolderList())
        return out

    def find_clip(self, name: str) -> Any:
        found = [c for c in self.pool_clips() if c.GetName() == name]
        if len(found) != 1:
            raise LookupError(f"{len(found)} media pool clips named {name!r}")
        return found[0]
