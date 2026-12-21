"""The thin browser-driver interface behind the live schedule worker.

A driver reports what the page shows and scrolls the grid. It decides nothing: preflight refusals, the
scroll-window merge, coverage and date parsing live in `t6.integrations.instagantt.live_read` and are tested against
`FakeBrowser` (in `t6.integrations.instagantt.testing`). The real driver is `t6.integrations.instagantt.aside.AsideBrowser`.

Contract for any driver:

- It reads the page it is on. It never logs in, never opens a project and never clicks. The read side
  moves nothing but the grid's scroll position.
- A fact it cannot see is `None`, never a guess. The read logic treats an unknown workbook or
  project as a refusal.
- Write operations are part of this same `ScheduleBrowser` protocol. Each one is a small, named action on
  a task ID (`choose_start`, `confirm_due`, `cancel_picker`, `reload`), never a free-text command or a
  run-any-script hook. A write step either runs or raises `WriteNotPossible`; it never retries and it
  never decides whether the write worked. `t6.integrations.instagantt.apply` reads the page back to decide that.
"""

from __future__ import annotations

import dataclasses
from typing import Literal, Protocol


class BrowserUnavailable(Exception):
    """The browser could not be reached (not connected, timed out, bad output). Not a login failure.

    Raised during a write step it means the step may or may not have landed.
    """


class WriteNotPossible(Exception):
    """A write step could not run: the task row, the picker or a control was not there. The step changed
    nothing by itself (an open picker may remain; `cancel_picker` discards it)."""


SyncState = Literal["in_sync", "syncing", "error"]


@dataclasses.dataclass(frozen=True)
class PageState:
    """What the page shows right now, before any row is read.

    `rows_expected` is the number of task rows the whole grid holds, or None when the page does not say.
    The page shows no revision, so a driver reports none; `read_snapshot` builds the snapshot revision.
    """

    authenticated: bool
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


@dataclasses.dataclass(frozen=True)
class PickerState:
    """The date picker the page has open right now.

    `field` is the endpoint the open picker sets next. After the first Start selection on a dated task the
    page opens a Due picker on the same row: that Start is only a draft. `committed_start` and
    `committed_due` are the task's saved dates under the open picker (None when the driver cannot tell).
    """

    open: bool
    task_id: str | None = None
    field: Literal["start", "due"] | None = None
    committed_start: str | None = None
    committed_due: str | None = None


class ScheduleBrowser(Protocol):
    """Read operations, then write operations. Everything the live read and the edits stage need from the page."""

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

    # --- write operations (the edits stage, #822) --------------------------------------------------

    def choose_start(self, task_id: str, start: str) -> None:
        """Open the Start picker of this task's row and select `start` (ISO date). On a dated task this is
        only a draft: the page opens a Due picker on the same row and nothing is saved yet."""
        ...

    def confirm_due(self, task_id: str, due: str) -> None:
        """Select `due` (ISO date) on the open Due picker of this task's row. This commits the pair."""
        ...

    def picker_state(self) -> PickerState:
        """A pure read of the open picker, if any."""
        ...

    def cancel_picker(self) -> None:
        """Close any open picker without selecting (Escape). A draft is discarded. Safe to call with none open."""
        ...

    def sync_state(self) -> SyncState | None:
        """The page's sync label: `in_sync` ("In Sync"), `syncing` or `error`. None when it cannot be read."""
        ...

    def reload(self) -> None:
        """Reload the page so a read-back shows saved values only. Returns when the page has loaded."""
        ...

    # --- write operation of the additions stage (#823) ---------------------------------------------

    def supports_placement(self, after_task_id: str | None) -> bool:
        """A pure answer from the driver, no page access: can `create_task` place a task here? False means it would
        raise `WriteNotPossible` for this placement, so the worker refuses before it records an attempt."""
        ...

    def create_task(self, operation_id: str, title: str, start: str, due: str, after_task_id: str | None) -> None:
        """Create ONE task with this title and (ISO) dates at the placement: after `after_task_id`, or at the end
        of the project when it is None. `operation_id` keys the submit: a driver must never submit the same
        operation ID twice in one page session. Only the title and the date pair are set.

        Returning proves nothing: the task may or may not exist (the worker reads the page back). Raises
        `WriteNotPossible` when a control is missing, `BrowserUnavailable` when the browser is gone mid-step.
        The driver does not return or guess the new task's ID."""
        ...
