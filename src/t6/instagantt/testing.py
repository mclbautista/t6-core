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
from datetime import date, datetime, timezone
from typing import Literal

from t6.instagantt.browser import PageState, RawRow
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

    def apply(self, plan: PlanPayload) -> ApplyResult:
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
            editor_open=self._editor_open,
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

    # --- internals -------------------------------------------------------------------------------

    def _move_to(self, pos: int) -> None:
        self._pos = pos
        self._unsettled_dates = self._late_reads
        if pos == 0:
            self._unsettled_placeholder = self._placeholder_reads

    def _row(self, task_id: str) -> _FakeRow:
        return next(r for r in self._rows if r.task_id == task_id)
