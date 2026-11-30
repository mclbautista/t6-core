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
from datetime import datetime, timezone
from typing import Literal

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
