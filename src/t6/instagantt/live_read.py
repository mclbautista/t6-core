"""The read side of the live schedule worker: preflight, scroll-window merge, coverage and dates.

Pure logic over a `ScheduleBrowser` driver (`t6.instagantt.browser`). It opens nothing and clicks nothing;
the driver only reports the page and scrolls the grid. Every doubt is a typed `WorkerRefusal`, never a
snapshot: a snapshot from `read_snapshot` always has complete coverage.

Snapshot revision. The page shows no revision, so `read_snapshot` builds one per read:
`rev-<read start, ISO UTC>-<12 hex of sha256 over the merged (task_id, title, start, due) rows in row
order>`. `min_revision`/`stale_target` order revisions by the time part, so a caller that holds an
earlier snapshot is never refused for it; revision is not a value-staleness guard. Stale values are
caught at apply (#822) by the exact before-values in the plan, not by revision. A change during the read
is caught by re-reading the top window after the last scroll and comparing it with the first window.

Order of checks: login (`auth_expired`), workbook and project (`wrong_project`). There is no account check: Instagantt
shows no account, so `scope.account` is a caller label that this read does not compare, and `wrong_account` is not
produced here (it stays in the contract for compatibility). Identity is the configured browser profile.
Then:
open editor (`grid_incomplete`), required revision (`stale_target`). A workbook or project the
page does not show counts as wrong. Then the grid is read window by window from the top. Windows overlap;
rows are merged by task ID. A row number is only used to resolve dependency cells, inside one read.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from datetime import date, datetime, timezone
from typing import NoReturn

from t6.instagantt.browser import PageState, RawRow, ScheduleBrowser
from t6.instagantt.live import (
    Coverage,
    LiveScheduleSnapshot,
    ReadEvidence,
    TargetScope,
    Task,
    Watched,
    WorkerRefusal,
)

SETTLE_ATTEMPTS = 3
MAX_WINDOWS = 500

_MONTHS = {m: i + 1 for i, m in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"))}
_DAY_MON_YEAR = re.compile(r"^(\d{1,2})[/ ]([A-Za-z]{3})[/ ](\d{2}|\d{4})$")
_DAY_MONTH_YEAR = re.compile(r"^(\d{1,2})/(\d{1,2})/(\d{4})$")
_ISO = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def parse_grid_date(text: str) -> str:
    """A date cell to an ISO date. Day first: `27/Oct/26`, `27/10/2026`, `27 Oct 2026` and ISO are read.

    Raises ValueError for anything else. Never guesses a month-first reading.
    """
    value = text.strip()
    try:
        if _ISO.match(value):
            return date.fromisoformat(value).isoformat()
        if m := _DAY_MON_YEAR.match(value):
            month = _MONTHS[m.group(2).lower()]
            year = int(m.group(3))
            return date(year + 2000 if len(m.group(3)) == 2 else year, month, int(m.group(1))).isoformat()
        if m := _DAY_MONTH_YEAR.match(value):
            return date(int(m.group(3)), int(m.group(2)), int(m.group(1))).isoformat()
    except KeyError as exc:
        raise ValueError(f"unknown month in date {text!r}") from exc
    raise ValueError(f"unreadable date {text!r}")


def _refuse(code: str, detail: str) -> NoReturn:
    raise WorkerRefusal(code, detail)  # type: ignore[arg-type]


def _preflight(state: PageState, scope: TargetScope) -> None:
    if not state.authenticated:
        _refuse("auth_expired", "the page shows the login screen")
    if state.workbook != scope.workbook:
        _refuse("wrong_project", "the open workbook is not the one requested or is not shown")
    if state.project_id != scope.project_id:
        _refuse("wrong_project", "the open project is not the one requested or is not shown")
    if state.editor_open:
        _refuse("grid_incomplete", "an editor is open on the grid")


def _is_settled(row: RawRow) -> bool:
    return bool(row.task_id) and bool(row.title) and row.start_text is not None and row.due_text is not None


def _settled_rows(browser: ScheduleBrowser, attempts: int) -> list[RawRow]:
    """Read the current window, waiting for names, placeholders and date cells to finish rendering."""
    for attempt in range(attempts + 1):
        rows = browser.read_rows()
        if all(_is_settled(r) for r in rows):
            return rows
        if attempt < attempts:
            browser.settle()
    _refuse("grid_incomplete", "rows or date cells still loading after waiting")


def _merge_windows(browser: ScheduleBrowser, attempts: int, max_windows: int) -> dict[str, RawRow]:
    merged: dict[str, RawRow] = {}
    numbers: dict[int, str] = {}
    browser.scroll_to_top()
    first: list[RawRow] | None = None
    for _ in range(max_windows):
        rows = _settled_rows(browser, attempts)
        first = rows if first is None else first
        for row in rows:
            assert row.task_id is not None
            seen = merged.setdefault(row.task_id, row)
            if seen != row:
                _refuse("grid_incomplete", "the grid changed between overlapping windows")
            if row.row_number is not None and numbers.setdefault(row.row_number, row.task_id) != row.task_id:
                _refuse("grid_incomplete", "two tasks share a row number; the grid changed during the read")
        if not browser.scroll_next():
            break
    else:
        _refuse("grid_incomplete", f"the grid did not end within {max_windows} windows")
    if not browser.at_end():
        _refuse("grid_incomplete", "scrolling stopped before the end of the grid")
    browser.scroll_to_top()
    if _settled_rows(browser, attempts) != first:
        _refuse("grid_incomplete", "the project changed during the read")
    return merged


def _to_task(row: RawRow) -> Task:
    assert row.task_id is not None and row.title is not None
    start_text, due_text = (row.start_text or "").strip(), (row.due_text or "").strip()
    try:
        if not start_text and not due_text:
            return Task(task_id=row.task_id, title=row.title, unscheduled=True)
        if not start_text or not due_text:
            _refuse("grid_incomplete", "a task shows one date only")
        return Task(task_id=row.task_id, title=row.title, start=parse_grid_date(start_text), due=parse_grid_date(due_text))
    except ValueError as exc:  # pydantic's ValidationError is a ValueError too
        _refuse("grid_incomplete", f"a row could not be read: {type(exc).__name__}")


def _watched(rows: dict[str, RawRow], tasks: dict[str, Task]) -> list[Watched]:
    """`task_id` is the task whose dates can move; `related_task_id` is the task that moves it."""
    by_number = {r.row_number: r.task_id for r in rows.values() if r.row_number is not None}

    def watch(kind: str, watched_id: str, related_id: str) -> Watched:
        t = tasks[watched_id]
        return Watched(task_id=watched_id, kind=kind, related_task_id=related_id, start=t.start, due=t.due)  # type: ignore[arg-type]

    out: list[Watched] = []
    for row in rows.values():
        assert row.task_id is not None
        for number in row.predecessor_rows:
            predecessor = by_number.get(number)
            if predecessor is None:
                _refuse("grid_incomplete", "a dependency points at a row that was not read")
            out.append(watch("dependency", row.task_id, predecessor))
        if row.parent_id is not None:
            if row.parent_id not in tasks:
                _refuse("grid_incomplete", "a subtask's parent was not read")
            out.append(watch("rollup", row.parent_id, row.task_id))
    return out


def _now() -> datetime:
    return datetime.now(timezone.utc)


_REVISION = re.compile(r"^rev-(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z)-[0-9a-f]{12}$")


def _revision_time(revision: str) -> datetime:
    """The read-start time inside a revision built here. Raises ValueError for any other form."""
    match = _REVISION.match(revision)
    if match is None:
        raise ValueError(f"revision {revision!r} has no read time; it cannot be ordered")
    return datetime.strptime(match.group(1), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def _revision(started: datetime, tasks: list[Task]) -> str:
    rows = [[t.task_id, t.title, t.start, t.due] for t in tasks]
    digest = hashlib.sha256(json.dumps(rows, separators=(",", ":")).encode()).hexdigest()[:12]
    return f"rev-{started.astimezone(timezone.utc):%Y-%m-%dT%H:%M:%SZ}-{digest}"


def read_snapshot(
    browser: ScheduleBrowser,
    scope: TargetScope,
    min_revision: str | None = None,
    *,
    clock: Callable[[], datetime] = _now,
    settle_attempts: int = SETTLE_ATTEMPTS,
    max_windows: int = MAX_WINDOWS,
) -> LiveScheduleSnapshot:
    """Read the whole grid into a complete `LiveScheduleSnapshot`, or raise `WorkerRefusal`."""
    started = clock().astimezone(timezone.utc).replace(microsecond=0)
    state = browser.page_state()
    _preflight(state, scope)
    if min_revision is not None:
        try:
            stale = started < _revision_time(min_revision)
        except ValueError:
            _refuse("stale_target", "the required revision could not be ordered")
        if stale:
            _refuse("stale_target", f"this read ({started:%Y-%m-%dT%H:%M:%SZ}) is older than {min_revision}")
    if state.rows_expected is None:
        _refuse("grid_incomplete", "the page does not say how many rows the grid holds")

    rows = _merge_windows(browser, settle_attempts, max_windows)

    if len(rows) != state.rows_expected:
        _refuse("grid_incomplete", f"read {len(rows)} rows, the grid holds {state.rows_expected}")
    _preflight(browser.page_state(), scope)

    tasks = {task_id: _to_task(row) for task_id, row in rows.items()}
    return LiveScheduleSnapshot(
        scope=scope,
        read_revision=_revision(started, list(tasks.values())),
        evidence=ReadEvidence(source="gantt-grid", read_at=clock(), detail=f"{len(rows)} rows"),
        view=state.view,
        coverage=Coverage(status="complete", rows_rendered=len(rows), rows_expected=state.rows_expected),
        tasks=list(tasks.values()),
        watched=_watched(rows, tasks),
    )
