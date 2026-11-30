"""`ScheduleWorker` over a browser driver: the live read (#819) and the edits stage of apply (#822).

Additions (#823) extend `apply`; reconcile and replay (#824) add `reconcile` here. The worker only reports: it
never advances a baseline.
"""

from __future__ import annotations

from collections.abc import Callable, Collection
from datetime import datetime

from t6.instagantt.apply import SYNC_ATTEMPTS, ApprovalCheck, apply_plan, new_run_id, now
from t6.instagantt.browser import ScheduleBrowser
from t6.instagantt.checkpoint import CheckpointStore
from t6.instagantt.live import ApplyResult, LiveScheduleSnapshot, PlanPayload, TargetScope
from t6.instagantt.live_read import read_snapshot
from t6.instagantt.reconcile import ReconcileResult, reconcile


class BrowserScheduleWorker:
    """Implements `ScheduleWorker`. The driver holds the browser session and credentials; callers never see it.

    A worker built with only a driver can read. To `apply` it also needs `approvals` (is this approval still valid
    for this plan), a `store` for confirmed outcomes and the lock, and `writable_projects`: the project IDs it may
    write to. The list is empty by default, so a worker never writes to a project nobody named (for #696 only the
    QA project `gS7oSXLixstHMZZNmHTv`).
    """

    def __init__(
        self,
        browser: ScheduleBrowser,
        *,
        approvals: ApprovalCheck | None = None,
        store: CheckpointStore | None = None,
        writable_projects: Collection[str] = (),
        clock: Callable[[], datetime] = now,
        run_id: Callable[[], str] = new_run_id,
        sync_attempts: int = SYNC_ATTEMPTS,
    ) -> None:
        self._browser = browser
        self._approvals = approvals
        self._store = store
        self._writable = frozenset(writable_projects)
        self._clock = clock
        self._run_id = run_id
        self._sync_attempts = sync_attempts

    def read(self, scope: TargetScope, min_revision: str | None = None) -> LiveScheduleSnapshot:
        return read_snapshot(self._browser, scope, min_revision, clock=self._clock)

    def reconcile(self, scope: TargetScope) -> ReconcileResult:
        """Decide every open attempt of the project from a fresh read. Never writes to the page; see
        `t6.instagantt.reconcile`. Baseline advance stays with the caller, who reads `ReconcileResult.verified`."""
        if self._store is None:
            raise RuntimeError("this worker was built read-only: reconcile needs a checkpoint store")
        return reconcile(self._browser, scope, store=self._store, clock=self._clock, sync_attempts=self._sync_attempts)

    def apply(self, plan: PlanPayload, approval_ref: str) -> ApplyResult:
        if self._approvals is None or self._store is None:
            raise RuntimeError("this worker was built read-only: apply needs approvals and a checkpoint store")
        return apply_plan(
            self._browser,
            plan,
            approval_ref,
            approvals=self._approvals,
            store=self._store,
            writable_projects=self._writable,
            clock=self._clock,
            run_id=self._run_id,
            sync_attempts=self._sync_attempts,
        )
