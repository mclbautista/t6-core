"""The thin browser-driver interface behind the live schedule worker.

A driver reports what the page shows and scrolls the grid. It decides nothing: preflight refusals, the
scroll-window merge, coverage and date parsing live in `t6.instagantt.live_read` and are tested against
`FakeBrowser` (in `t6.instagantt.testing`). The real driver is `t6.instagantt.aside.AsideBrowser`.

Contract for any driver:

- It reads the page it is on. It never logs in, never opens a project and never clicks. The read side
  moves nothing but the grid's scroll position.
- A fact it cannot see is `None`, never a guess. The read logic treats an unknown account, workbook or
  project as a refusal.
- Write operations (#822 and later) are added to this same `ScheduleBrowser` protocol. Each one is a
  small, named action on a task ID, not a free-text command.
"""

from __future__ import annotations

import dataclasses
from typing import Protocol


class BrowserUnavailable(Exception):
    """The browser could not be reached (not connected, timed out, bad output). Not a login failure."""


@dataclasses.dataclass(frozen=True)
class PageState:
    """What the page shows right now, before any row is read.

    `rows_expected` is the number of task rows the whole grid holds, or None when the page does not say.
    The page shows no revision, so a driver reports none; `read_snapshot` builds the snapshot revision.
    """

    authenticated: bool
    account: str | None
    workbook: str | None
    project_id: str | None
    view: str
    editor_open: bool
    rows_expected: int | None


@dataclasses.dataclass(frozen=True)
class RawRow:
    """One rendered task row, as text. Nothing is parsed or validated here.

    `start_text` and `due_text` are None while the date cell is not rendered yet, and "" when it is
    rendered and empty (an unscheduled task). A row with no `task_id` or no `title` is a placeholder that
    is still loading. `row_number` is the display number; it is view-local and never an ID.
    `predecessor_rows` are display numbers, as the dependency cell shows them.
    """

    task_id: str | None
    title: str | None
    start_text: str | None
    due_text: str | None
    row_number: int | None = None
    parent_id: str | None = None
    predecessor_rows: tuple[int, ...] = ()


class ScheduleBrowser(Protocol):
    """Read operations. Everything the live read needs from the page."""

    def page_state(self) -> PageState: ...

    def scroll_to_top(self) -> None: ...

    def read_rows(self) -> list[RawRow]:
        """The task rows rendered at the current scroll position (section rows and create controls left out)."""
        ...

    def scroll_next(self) -> bool:
        """Scroll one step down, less than one window, so consecutive windows overlap.
        Return False when the grid cannot scroll further."""
        ...

    def at_end(self) -> bool:
        """A pure read: is the grid scrolled to its end (`scrollTop + clientHeight >= scrollHeight`)?"""
        ...

    def settle(self) -> None:
        """Wait briefly for lazily rendered cells (dates render after names)."""
        ...
