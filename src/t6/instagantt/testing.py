"""A scripted fake schedule worker for tests. No browser, no network.

Hold an in-memory project, then script what the next calls do::

    fake = FakeScheduleWorker(scope)
    fake.add_task("t-1", "Edit lock", "2026-03-02", "2026-03-06")
    fake.add_task("t-2", "Not yet planned")                  # unscheduled
    fake.read(scope)                                         # complete snapshot

    fake.partial_grid(rows=1)         # next read: only the first rows, coverage partial
    fake.expire_auth()                # next read raises WorkerRefusal("auth_expired")
    fake.wrong_project()              # next read raises WorkerRefusal("wrong_project")
    fake.wrong_account()              # next read raises WorkerRefusal("wrong_account")
    fake.set_dates("t-1", "2026-03-09", "2026-03-13")        # teammate edit before apply (bumps revision)
    fake.edit_during_apply("t-2", "2026-03-02", "2026-03-03")  # lands when the next apply runs: a teammate
                                                             # edit mid-sequence or an unexpected cascade
    fake.read(scope, min_revision="rev-3")   # raises WorkerRefusal("stale_target") while older than rev-3
    fake.apply_returns(result)        # next apply returns this ApplyResult (an uncertain save is one whose
                                      # outcome has status "uncertain")
    fake.disconnect_after_submit()    # next apply runs its queued edits, then raises WorkerDisconnected

`reads` and `applies` record the calls. `apply` without a scripted step raises AssertionError, as
`FakeProvider` does. Later tickets extend this class.
"""

from __future__ import annotations

import dataclasses
from collections import deque
from datetime import date, datetime, timedelta, timezone
from typing import Literal

from t6.instagantt.browser import BrowserUnavailable, PageState, PickerState, RawRow, SyncState, WriteNotPossible
from t6.instagantt.live import (
    ApplyResult,
    Coverage,
    CoverageStatus,
    LiveScheduleSnapshot,
    PlanPayload,
    ReadEvidence,
    RefusalCode,
    TargetScope,
    Task,
    WorkerDisconnected,
    WorkerRefusal,
    revision_number,
)

READ_AT = datetime(2026, 1, 5, 9, 0, tzinfo=timezone.utc)


@dataclasses.dataclass
class _Mutation:
    task_id: str
    start: str | None
    due: str | None


class FakeScheduleWorker:
    """An in-memory project plus a queue of faults. Implements `ScheduleWorker`."""

    def __init__(self, scope: TargetScope, *, view: str = "gantt") -> None:
        self._scope = scope
        self._view = view
        self._tasks: dict[str, Task] = {}
        self._revision = 1
        self._read_faults: deque[tuple[RefusalCode | Literal["partial"], int | None]] = deque()
        self._apply_script: deque[ApplyResult | Exception] = deque()
        self._during_apply: list[_Mutation] = []
        self.reads: list[TargetScope] = []
        self.applies: list[PlanPayload] = []

    @property
    def read_revision(self) -> str:
        return f"rev-{self._revision}"

    def add_task(self, task_id: str, title: str, start: str | None = None, due: str | None = None) -> FakeScheduleWorker:
        """Add a task, in row order. No dates means unscheduled."""
        task = Task(task_id=task_id, title=title, start=start, due=due, unscheduled=start is None and due is None)
        if task_id in self._tasks:
            raise ValueError(f"task {task_id} already exists")
        self._tasks[task_id] = task
        return self

    def set_dates(self, task_id: str, start: str | None, due: str | None) -> FakeScheduleWorker:
        """Change a task now, as a teammate would. Bumps the read revision."""
        self._mutate(_Mutation(task_id, start, due))
        return self

    def edit_during_apply(self, task_id: str, start: str | None, due: str | None) -> FakeScheduleWorker:
        """Queue a change that lands when the next `apply` runs."""
        self._during_apply.append(_Mutation(task_id, start, due))
        return self

    def partial_grid(self, rows: int) -> FakeScheduleWorker:
        """The next read returns only the first `rows` tasks, with partial coverage."""
        self._read_faults.append(("partial", rows))
        return self

    def expire_auth(self) -> FakeScheduleWorker:
        self._read_faults.append(("auth_expired", None))
        return self

    def wrong_project(self) -> FakeScheduleWorker:
        self._read_faults.append(("wrong_project", None))
        return self

    def wrong_account(self) -> FakeScheduleWorker:
        self._read_faults.append(("wrong_account", None))
        return self

    def apply_returns(self, result: ApplyResult) -> FakeScheduleWorker:
        self._apply_script.append(result)
        return self

    def disconnect_after_submit(self) -> FakeScheduleWorker:
        self._apply_script.append(WorkerDisconnected("scripted disconnect after submit"))
        return self

    @property
    def tasks(self) -> tuple[Task, ...]:
        """The project's current state, for before/after assertions."""
        return tuple(self._tasks.values())

    @property
    def pending(self) -> int:
        """Scripted read faults and apply steps not used yet."""
        return len(self._read_faults) + len(self._apply_script)

    def read(self, scope: TargetScope, min_revision: str | None = None) -> LiveScheduleSnapshot:
        self.reads.append(scope)
        fault = self._read_faults.popleft() if self._read_faults else None
        if fault is not None and fault[0] != "partial":
            raise WorkerRefusal(fault[0])
        if scope != self._scope:
            raise WorkerRefusal("wrong_project", "the fake holds a different scope")
        if min_revision is not None and self._revision < revision_number(min_revision):
            raise WorkerRefusal("stale_target", f"{self.read_revision} is older than {min_revision}")
        tasks = list(self._tasks.values())
        rendered = tasks if fault is None else tasks[: fault[1] or 0]
        status: CoverageStatus = "complete" if len(rendered) == len(tasks) else "partial"
        return LiveScheduleSnapshot(
            scope=self._scope,
            read_revision=self.read_revision,
            evidence=ReadEvidence(source="fake-grid", read_at=READ_AT),
            view=self._view,
            coverage=Coverage(status=status, rows_rendered=len(rendered), rows_expected=len(tasks)),
            tasks=rendered,
        )

    def apply(self, plan: PlanPayload, approval_ref: str) -> ApplyResult:
        self.applies.append(plan)
        if not self._apply_script:
            raise AssertionError("FakeScheduleWorker has no scripted apply step left")
        step = self._apply_script.popleft()
        for mutation in self._during_apply:
            self._mutate(mutation)
        self._during_apply.clear()
        if isinstance(step, Exception):
            raise step
        return step

    def _mutate(self, m: _Mutation) -> None:
        old = self._tasks[m.task_id]
        self._tasks[m.task_id] = Task(
            task_id=m.task_id, title=old.title, start=m.start, due=m.due, unscheduled=m.start is None and m.due is None
        )
        self._revision += 1


DateStyle = Literal["iso", "day-mon-yy", "day-month-year", "day-mon-year"]
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def render_date(value: str | None, style: DateStyle) -> str:
    """How the grid shows a date. None is an empty cell (an unscheduled task)."""
    if value is None:
        return ""
    d = date.fromisoformat(value)
    return {
        "iso": value,
        "day-mon-yy": f"{d.day:02d}/{_MONTHS[d.month - 1]}/{d.year % 100:02d}",
        "day-month-year": f"{d.day:02d}/{d.month:02d}/{d.year}",
        "day-mon-year": f"{d.day:02d} {_MONTHS[d.month - 1]} {d.year}",
    }[style]


@dataclasses.dataclass
class _FakeRow:
    task_id: str
    title: str
    start: str | None
    due: str | None
    parent_id: str | None
    after: tuple[str, ...]


@dataclasses.dataclass
class _Picker:
    task_id: str
    draft_start: str | None


def _shift(value: str, days: int) -> str:
    return (date.fromisoformat(value) + timedelta(days=days)).isoformat()


class SimulatedCrash(BaseException):
    """The worker process dies at this point (a `BaseException`, so no `except Exception` in the worker can absorb it).
    A test catches it, then builds a new worker over the same `FakeBrowser` and store, as a restart would."""


class FakeBrowser:
    """A scriptable virtualized grid behind the `ScheduleBrowser` driver interface. No browser.

    Only `window` rows render at a time and a scroll moves `step` rows, so consecutive windows overlap.
    Script it, then read through `t6.instagantt.live_read.read_snapshot`::

        fake = FakeBrowser(scope, window=10, step=6)
        fake.add_task("a1", "Edit lock", "2026-03-02", "2026-03-06").add_task("b2", "Same title")
        fake.reorder(["b2", "a1"])        # row order and row numbers change; task IDs do not
        fake.late_dates()                 # date cells render after the name, on a later read
        fake.transient_placeholder()      # a nameless row on the first read, gone after a settle
        fake.logged_out()                 # page shows the login screen
        fake.stuck_after(1)               # the grid stops scrolling after one window (a short chunk)

    Faults are not one-shot: they hold until cleared with `clear_faults()`. `calls` records the driver calls.

    Writes (the edits stage) behave like the page does. `choose_start` on a dated task opens a Due picker on the
    same row and saves nothing (the draft); `confirm_due` commits the pair. A commit cascades: a task that depends
    on the changed task (`after=`) is pushed to start after it when they would overlap, and a parent shows the
    span of its children. The grid shows `In Sync` unless scripted otherwise. `writes` records every commit and
    `draft_starts` every Start chosen. Script faults before the apply::

        fake.link_hidden("a1", "x9")                # a dependency the grid does not show (an unauthorized cascade)
        fake.no_cascade()                           # links do not move anything
        fake.teammate_edit("a1", s, d)              # a teammate changed it already (no cascade)
        fake.teammate_edit_during_picker("a1", s, d)    # lands when the Due picker opens
        fake.teammate_edit_after_confirm("a1", s, d)    # lands right after our commit
        fake.teammate_rename_after_confirm("a2", "x")   # a title change lands right after our commit
        fake.picker_never_opens()                   # choose_start leaves no Due picker
        fake.picker_opens_on("a2")                  # the Due picker opens on another task's row
        fake.lose_write()                           # confirm_due returns, nothing is saved
        fake.persist_other(s, d)                    # confirm_due saves a different pair
        fake.drop_on_reload()                       # the commit shows in the page but reload brings the old dates back
        fake.syncing_for(2)                         # In Sync only after 2 polls (a slow save)
        fake.never_in_sync() / fake.sync_error()
        fake.disconnect_after_submit(landed=True)   # confirm_due commits (or not) then the browser is gone
        fake.disconnect_on_choose()                 # the browser is gone at the first selection

    Creations (the additions stage). `create_task` adds a row with an assigned ID (`new-1`, `new-2`, ...) at the end
    or after a task, with the given title and dates, and saves nothing else. `creates` lists the creations that landed
    as (operation_id, assigned task ID); `create_calls` every submit, landed or not. Script faults before the apply::

        fake.create_timeout(landed=True)        # the submit raises BrowserUnavailable; the task exists (or not)
        fake.lose_create()                      # the submit returns normally and nothing is created
        fake.crash_before_create()              # the process dies at the submit, before the page acts
        fake.crash_after_create(landed=True)    # the process dies right after the submit
        fake.teammate_creates_on_create(title, start, due)   # a second new task shows up with our creation
        fake.create_misplaced()                 # the new row lands at the end whatever the placement
        fake.create_with_dates(start, due)      # the page saves other dates than the ones submitted
        fake.drop_create_on_reload()            # the creation shows in the page but reload brings it back gone
        fake.unsupported_placement()            # the driver cannot place a task after another one

    Other helpers: `remove_task(id)` (a teammate deleted it), `reopen()` (a closed and reopened session; the worker
    reconciles after a crash this way) and `write_calls` (the number of Start, Due and create submits so far, for
    "zero writes" assertions; reads and reloads are not counted).

    A task that already has the title is just `add_task` with that title (a duplicate-title pre-existing).
    """

    def __init__(self, scope: TargetScope, *, window: int = 10, step: int = 6, view: str = "gantt") -> None:
        if not 0 < step < window:
            raise ValueError("step must be positive and smaller than window so windows overlap")
        self._scope = scope
        self._window = window
        self._step = step
        self._view = view
        self._rows: list[_FakeRow] = []
        self._pos = 0
        self._date_style: DateStyle = "day-mon-yy"
        self._late_reads = 0
        self._placeholder_reads = 0
        self._unsettled_dates = 0
        self._unsettled_placeholder = 0
        self._logged_out = False
        self._account: str | None = scope.account
        self._workbook: str | None = scope.workbook
        self._project_id: str | None = scope.project_id
        self._editor_open = False
        self._expected_known = True
        self._extra_expected = 0
        self._stuck_after: int | None = None
        self._windows_read = 0
        self._bump_after: int | None = None
        self._picker: _Picker | None = None
        self._hidden_links: list[tuple[str, str]] = []
        self._cascade = True
        self._during_picker: tuple[str, str | None, str | None] | None = None
        self._after_confirm: tuple[str, str | None, str | None] | None = None
        self._rename_after_confirm: tuple[str, str] | None = None
        self._picker_never_opens = False
        self._picker_opens_on: str | None = None
        self._lose_write = False
        self._persist_other: tuple[str, str] | None = None
        self._drop_on_reload = False
        self._saved_dates: dict[str, tuple[str | None, str | None]] | None = None
        self._syncing_for = 0
        self._sync_polls_left = 0
        self._never_in_sync = False
        self._sync_error = False
        self._disconnect_after_submit: bool | None = None  # None: off; else whether the commit lands
        self._disconnect_on_choose = False
        self._create_timeout: bool | None = None  # None: off; else whether the creation lands
        self._lose_create = False
        self._crash_before_create = False
        self._crash_after_create: bool | None = None
        self._extra_on_create: tuple[str, str, str] | None = None
        self._misplace = False
        self._create_dates: tuple[str, str] | None = None
        self._drop_create_on_reload = False
        self._placement_after_task = True
        self._unsaved: set[str] = set()
        self._created = 0
        self.creates: list[tuple[str, str]] = []
        self.create_calls: list[tuple[str, str, str, str, str | None]] = []
        self.writes: list[tuple[str, str, str]] = []
        self.draft_starts: list[tuple[str, str]] = []
        self.calls: list[str] = []

    # --- project content -------------------------------------------------------------------------

    def add_task(
        self,
        task_id: str,
        title: str,
        start: str | None = None,
        due: str | None = None,
        *,
        parent: str | None = None,
        after: tuple[str, ...] = (),
    ) -> FakeBrowser:
        """Add a task at the end. `after` are predecessor task IDs; `parent` makes it a subtask."""
        self._rows.append(_FakeRow(task_id, title, start, due, parent, after))
        return self

    def half_dated(self, task_id: str, start: str | None, due: str | None) -> FakeBrowser:
        """Give a task only one of its two dates (the grid can show this; a snapshot cannot)."""
        row = self._row(task_id)
        row.start, row.due = start, due
        return self

    def dates(self, task_id: str) -> tuple[str | None, str | None]:
        """The task's dates as the page holds them now, for before/after assertions."""
        row = self._row(task_id)
        return row.start, row.due

    def snapshot(self) -> dict[str, tuple[str, str | None, str | None]]:
        """Every task's (title, start, due), for before/after assertions."""
        return {r.task_id: (r.title, r.start, r.due) for r in self._rows}

    def reorder(self, task_ids: list[str]) -> FakeBrowser:
        by_id = {r.task_id: r for r in self._rows}
        if sorted(task_ids) != sorted(by_id):
            raise ValueError("reorder needs every task ID exactly once")
        self._rows = [by_id[t] for t in task_ids]
        return self

    def set_date_style(self, style: DateStyle) -> FakeBrowser:
        self._date_style = style
        return self

    # --- faults ----------------------------------------------------------------------------------

    def logged_out(self) -> FakeBrowser:
        self._logged_out = True
        return self

    def account(self, account: str | None) -> FakeBrowser:
        self._account = account
        return self

    def workbook(self, workbook: str | None) -> FakeBrowser:
        self._workbook = workbook
        return self

    def project(self, project_id: str | None) -> FakeBrowser:
        self._project_id = project_id
        return self

    def editor_open(self) -> FakeBrowser:
        self._editor_open = True
        return self

    def late_dates(self, reads: int = 1) -> FakeBrowser:
        """At each scroll position the first `reads` reads show names without dates."""
        self._late_reads = reads
        self._unsettled_dates = reads
        return self

    def transient_placeholder(self, reads: int = 1) -> FakeBrowser:
        """At the top, the first `reads` reads include a nameless loading row. A large number never clears."""
        self._placeholder_reads = reads
        self._unsettled_placeholder = reads
        return self

    def stuck_after(self, windows: int) -> FakeBrowser:
        """The grid refuses to scroll after `windows` windows."""
        self._stuck_after = windows
        return self

    def unknown_row_count(self) -> FakeBrowser:
        self._expected_known = False
        return self

    def expect_extra_rows(self, extra: int) -> FakeBrowser:
        """The page claims more rows than it ever renders."""
        self._extra_expected = extra
        return self

    def edit_after_windows(self, windows: int) -> FakeBrowser:
        """A teammate edit renames the first task once `windows` windows were read."""
        self._bump_after = windows
        return self

    def link_hidden(self, predecessor: str, successor: str) -> FakeBrowser:
        """A dependency that moves `successor` with `predecessor` but is not in the grid's dependency cells."""
        self._hidden_links.append((predecessor, successor))
        return self

    def no_cascade(self) -> FakeBrowser:
        self._cascade = False
        return self

    def teammate_edit(self, task_id: str, start: str | None, due: str | None) -> FakeBrowser:
        """A teammate changed the task already. No cascade."""
        row = self._row(task_id)
        row.start, row.due = start, due
        return self

    def teammate_edit_during_picker(self, task_id: str, start: str | None, due: str | None) -> FakeBrowser:
        self._during_picker = (task_id, start, due)
        return self

    def teammate_edit_after_confirm(self, task_id: str, start: str | None, due: str | None) -> FakeBrowser:
        self._after_confirm = (task_id, start, due)
        return self

    def teammate_rename_after_confirm(self, task_id: str, title: str) -> FakeBrowser:
        self._rename_after_confirm = (task_id, title)
        return self

    def picker_never_opens(self) -> FakeBrowser:
        self._picker_never_opens = True
        return self

    def picker_opens_on(self, task_id: str) -> FakeBrowser:
        self._picker_opens_on = task_id
        return self

    def lose_write(self) -> FakeBrowser:
        self._lose_write = True
        return self

    def persist_other(self, start: str, due: str) -> FakeBrowser:
        self._persist_other = (start, due)
        return self

    def drop_on_reload(self) -> FakeBrowser:
        self._drop_on_reload = True
        return self

    def syncing_for(self, polls: int) -> FakeBrowser:
        self._syncing_for = polls
        return self

    def never_in_sync(self) -> FakeBrowser:
        self._never_in_sync = True
        return self

    def sync_error(self) -> FakeBrowser:
        self._sync_error = True
        return self

    def disconnect_after_submit(self, landed: bool = True) -> FakeBrowser:
        self._disconnect_after_submit = landed
        return self

    def disconnect_on_choose(self) -> FakeBrowser:
        self._disconnect_on_choose = True
        return self

    def create_timeout(self, landed: bool = True) -> FakeBrowser:
        self._create_timeout = landed
        return self

    def lose_create(self) -> FakeBrowser:
        self._lose_create = True
        return self

    def crash_before_create(self) -> FakeBrowser:
        self._crash_before_create = True
        return self

    def crash_after_create(self, landed: bool = True) -> FakeBrowser:
        self._crash_after_create = landed
        return self

    def teammate_creates_on_create(self, title: str, start: str, due: str) -> FakeBrowser:
        self._extra_on_create = (title, start, due)
        return self

    def create_misplaced(self) -> FakeBrowser:
        self._misplace = True
        return self

    def create_with_dates(self, start: str, due: str) -> FakeBrowser:
        self._create_dates = (start, due)
        return self

    def drop_create_on_reload(self) -> FakeBrowser:
        self._drop_create_on_reload = True
        return self

    def unsupported_placement(self) -> FakeBrowser:
        """The driver cannot create a task after another task (as the Aside driver today); only at the end."""
        self._placement_after_task = False
        return self

    def remove_task(self, task_id: str) -> FakeBrowser:
        """A teammate deleted the task."""
        self._rows.remove(self._row(task_id))
        return self

    def reopen(self) -> FakeBrowser:
        """The session was closed and opened again on the same project: no picker, scrolled to the top, only saved
        state shown. A test that crashed mid-run uses this, then reconciles."""
        self.calls.append("reopen")
        self.reload()
        self.calls.pop()  # reload recorded itself; the reopen is one event
        return self

    @property
    def write_calls(self) -> int:
        """How many write steps were submitted so far: Start choices, Due confirmations and create submits."""
        return sum(1 for c in self.calls if c in ("choose_start", "confirm_due", "create_task"))

    def clear_faults(self) -> FakeBrowser:
        self._logged_out = self._editor_open = False
        self._late_reads = self._placeholder_reads = 0
        self._unsettled_dates = self._unsettled_placeholder = 0
        self._stuck_after = self._bump_after = None
        self._expected_known = True
        self._extra_expected = 0
        self._account, self._workbook = self._scope.account, self._scope.workbook
        self._project_id = self._scope.project_id
        return self

    # --- ScheduleBrowser -------------------------------------------------------------------------

    def page_state(self) -> PageState:
        self.calls.append("page_state")
        return PageState(
            authenticated=not self._logged_out,
            account=self._account,
            workbook=self._workbook,
            project_id=self._project_id,
            view=self._view,
            editor_open=self._editor_open or self._picker is not None,
            rows_expected=len(self._rows) + self._extra_expected if self._expected_known else None,
        )

    def scroll_to_top(self) -> None:
        self.calls.append("scroll_to_top")
        self._move_to(0)
        self._windows_read = 0

    def scroll_next(self) -> bool:
        self.calls.append("scroll_next")
        if self._pos + self._window >= len(self._rows):
            return False
        if self._stuck_after is not None and self._windows_read >= self._stuck_after:
            return False
        self._move_to(self._pos + self._step)
        return True

    def at_end(self) -> bool:
        self.calls.append("at_end")
        return self._pos + self._window >= len(self._rows)

    def settle(self) -> None:
        self.calls.append("settle")

    def read_rows(self) -> list[RawRow]:
        self.calls.append("read_rows")
        numbers = {r.task_id: i + 1 for i, r in enumerate(self._rows)}
        late = self._unsettled_dates > 0
        self._unsettled_dates = max(0, self._unsettled_dates - 1)
        style = self._date_style
        out: list[RawRow] = []
        if self._pos == 0 and self._unsettled_placeholder > 0:
            self._unsettled_placeholder -= 1
            out.append(RawRow(None, None, None, None))
        for r in self._rows[self._pos : self._pos + self._window]:
            out.append(
                RawRow(
                    task_id=r.task_id,
                    title=r.title,
                    start_text=None if late else render_date(r.start, style),
                    due_text=None if late else render_date(r.due, style),
                    row_number=numbers[r.task_id],
                    parent_id=r.parent_id,
                    predecessor_rows=tuple(numbers[a] for a in r.after),
                )
            )
        self._windows_read += 1
        if self._bump_after is not None and self._windows_read == self._bump_after and self._rows:
            self._rows[0].title += " (edited)"
        return out

    def choose_start(self, task_id: str, start: str) -> None:
        self.calls.append("choose_start")
        if self._disconnect_on_choose:
            raise BrowserUnavailable("scripted disconnect at the first selection")
        row = self._find(task_id)
        self.draft_starts.append((task_id, start))
        self._picker = None
        if self._picker_never_opens:
            return
        if row.start is None:  # an undated task takes both endpoints from one selection: not an edit this worker makes
            raise WriteNotPossible("the task has no dates; the picker sequence differs")
        self._picker = _Picker(self._picker_opens_on or task_id, start)
        if self._during_picker is not None:
            tid, s, d = self._during_picker
            self._during_picker = None
            self.teammate_edit(tid, s, d)

    def confirm_due(self, task_id: str, due: str) -> None:
        self.calls.append("confirm_due")
        picker = self._picker
        if picker is None or picker.task_id != task_id or picker.draft_start is None:
            raise WriteNotPossible("no Due picker is open on this task")
        self._picker = None
        landed = self._disconnect_after_submit is not False
        if landed and not self._lose_write:
            start, end = self._persist_other or (picker.draft_start, due)
            self._commit(task_id, start, end)
        if self._disconnect_after_submit is not None:
            raise BrowserUnavailable("scripted disconnect after submit")
        if self._after_confirm is not None:
            tid, s, d = self._after_confirm
            self._after_confirm = None
            self.teammate_edit(tid, s, d)
        if self._rename_after_confirm is not None:
            tid, title = self._rename_after_confirm
            self._rename_after_confirm = None
            self._row(tid).title = title

    def create_task(self, operation_id: str, title: str, start: str, due: str, after_task_id: str | None) -> None:
        self.calls.append("create_task")
        self.create_calls.append((operation_id, title, start, due, after_task_id))
        if self._crash_before_create:
            raise SimulatedCrash("scripted crash at the create submit")
        if after_task_id is not None:
            self._find(after_task_id)  # no such row: the step cannot run
        landed = not self._lose_create
        for flag in (self._create_timeout, self._crash_after_create):
            landed = landed and flag is not False
        if landed:
            saved_start, saved_due = self._create_dates or (start, due)
            row = self._insert(title, saved_start, saved_due, None if self._misplace else after_task_id)
            self.creates.append((operation_id, row.task_id))
            if self._extra_on_create is not None:
                extra_title, extra_start, extra_due = self._extra_on_create
                self._insert(extra_title, extra_start, extra_due, None)
            if self._drop_create_on_reload:
                self._unsaved |= {r.task_id for r in self._rows if r.task_id.startswith("new-")}
            self._sync_polls_left = self._syncing_for
        if self._create_timeout is not None:
            raise BrowserUnavailable("scripted timeout after the create submit")
        if self._crash_after_create is not None:
            raise SimulatedCrash("scripted crash after the create submit")

    def supports_placement(self, after_task_id: str | None) -> bool:
        return after_task_id is None or self._placement_after_task

    def picker_state(self) -> PickerState:
        self.calls.append("picker_state")
        if self._picker is None:
            return PickerState(open=False)
        row = self._row(self._picker.task_id)
        return PickerState(open=True, task_id=row.task_id, field="due", committed_start=row.start, committed_due=row.due)

    def cancel_picker(self) -> None:
        self.calls.append("cancel_picker")
        self._picker = None

    def sync_state(self) -> SyncState | None:
        self.calls.append("sync_state")
        if self._logged_out:
            return None
        if self._sync_error:
            return "error"
        if self._never_in_sync:
            return "syncing"
        if self._sync_polls_left > 0:
            self._sync_polls_left -= 1
            return "syncing"
        return "in_sync"

    def reload(self) -> None:
        self.calls.append("reload")
        self._picker = None
        self._pos = 0
        if self._unsaved:
            self._rows = [r for r in self._rows if r.task_id not in self._unsaved]
            self._unsaved = set()
        if self._saved_dates is not None:
            for row in self._rows:
                row.start, row.due = self._saved_dates.get(row.task_id, (row.start, row.due))
            self._saved_dates = None

    # --- internals -------------------------------------------------------------------------------

    def _find(self, task_id: str) -> _FakeRow:
        try:
            return self._row(task_id)
        except StopIteration as exc:
            raise WriteNotPossible("no row for this task ID") from exc

    def _insert(self, title: str, start: str, due: str, after_task_id: str | None) -> _FakeRow:
        """Add a row with the next free assigned ID, at the end or right after `after_task_id`."""
        taken = {r.task_id for r in self._rows}
        while f"new-{self._created + 1}" in taken:
            self._created += 1
        self._created += 1
        row = _FakeRow(f"new-{self._created}", title, start, due, None, ())
        if after_task_id is None:
            self._rows.append(row)
        else:
            self._rows.insert(self._rows.index(self._row(after_task_id)) + 1, row)
        return row

    def _commit(self, task_id: str, start: str, due: str) -> None:
        if self._drop_on_reload:
            self._saved_dates = {r.task_id: (r.start, r.due) for r in self._rows}
        row = self._row(task_id)
        row.start, row.due = start, due
        self.writes.append((task_id, start, due))
        self._sync_polls_left = self._syncing_for
        self._propagate(task_id)

    def _propagate(self, changed: str) -> None:
        """Dependents are pushed to start after their predecessor; a parent spans its children."""
        queue = deque([changed])
        for _ in range(10_000):
            if not queue:
                return
            row = self._row(queue.popleft())
            if self._cascade and row.due is not None:
                for succ in self._rows:
                    linked = row.task_id in succ.after or (row.task_id, succ.task_id) in self._hidden_links
                    if linked and succ.start is not None and succ.due is not None and succ.start <= row.due:
                        days = (date.fromisoformat(row.due) - date.fromisoformat(succ.start)).days + 1
                        succ.start, succ.due = _shift(succ.start, days), _shift(succ.due, days)
                        queue.append(succ.task_id)
            if row.parent_id is not None:
                parent = self._row(row.parent_id)
                kids = [r for r in self._rows if r.parent_id == parent.task_id and r.start is not None and r.due is not None]
                span = (min(k.start for k in kids if k.start), max(k.due for k in kids if k.due))
                if (parent.start, parent.due) != span:
                    parent.start, parent.due = span
                    queue.append(parent.task_id)

    def _move_to(self, pos: int) -> None:
        self._pos = pos
        self._unsettled_dates = self._late_reads
        if pos == 0:
            self._unsettled_placeholder = self._placeholder_reads

    def _row(self, task_id: str) -> _FakeRow:
        return next(r for r in self._rows if r.task_id == task_id)
