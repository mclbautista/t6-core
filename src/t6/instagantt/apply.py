"""The edits stage of `apply`: verified date edits with cascade checks (#822).

`apply_plan` takes a `ChangePlan/v1` payload (digest verified by `parse_change_plan`) and an approval reference
and returns `ApplyResult/v1`. It acts on `edits` only. Additions are `not_attempted` (#823), and `noops`,
`conflicts` and `held` are never executed and get no outcome.

Order of checks for the plan: approval still valid, project on the writer allowlist, one writer per project
(`WriterBusy`). Then, per edit, in plan order, each on a fresh read (an earlier edit's cascade is seen by the next):

1. Read the whole grid (`read_snapshot`: login, account, workbook, project, complete coverage). A refusal maps to
   a blocked outcome. Then require `In Sync`.
2. Coverage: the target and every `downstream_scope` task are in the read.
3. Proven no-op: the target already shows the proposed pair -> `skipped_already_correct`, zero writes.
4. Exact before-values: the target shows `expected_live` and every scope task shows its `expected_live`, else
   `blocked` `stale_expectation`. A task an earlier edit's cascade moved fails here, closed.
5. No unauthorized cascade: every task that moves with the target (dependents, transitively; the children of a
   rollup parent) is in `downstream_scope`, else `blocked` `unexpected_cascade`. Nothing is written.
6. Write: choose Start, check the Due picker that opens belongs to this task and that the task's saved dates
   did not change under it, then choose Due. The first selection is a draft and is never taken as the result.
7. Verify on a reloaded read: tasks and titles unchanged, no task outside the scope moved, both endpoints equal
   the proposal, scope tasks still dated, `In Sync`. Only then `verified`.

Statuses. `blocked`: nothing was written. `failed`: the write ran and the read-back proves it did not take
(target still at `expected_live`). `uncertain`: the write may have landed or been disturbed (disconnect, a
teammate edit during or after the picker, a third value, an unexpected cascade, not In Sync, an unreadable
read-back). No blind retry and no rollback: an edit is attempted once per run.

A disconnect or a sync that never settles stops the run: the edits not yet tried are `not_attempted`. Every other
stop ends only that edit; later edits continue if their own preconditions hold on their own fresh read.
Only confirmed outcomes are checkpointed (`t6.instagantt.checkpoint`), and an `attempt` line with the intended
values is written before the first page step of each edit. If the attempt cannot be written the edit is
`blocked` `checkpoint_failed`; if the confirmed outcome cannot be written after a verified write the edit is
reported `uncertain` `checkpoint_failed`. Either stops the run (the edits not yet tried are `not_attempted`) and
no earlier outcome is lost; `apply_plan` never lets a checkpoint `OSError` escape. Races the page cannot exclude are in
`docs/instagantt-apply-edits.md`.
"""

from __future__ import annotations

import uuid
from collections import deque
from collections.abc import Callable, Collection
from datetime import datetime, timezone
from typing import Final, Protocol

from t6.instagantt.browser import BrowserUnavailable, ScheduleBrowser, WriteNotPossible
from t6.instagantt.checkpoint import CheckpointStore
from t6.instagantt.live import (
    ApplyResult,
    DatePair,
    LiveScheduleSnapshot,
    Outcome,
    OutcomeReason,
    OutcomeStatus,
    PlanPayload,
    ReadBackEvidence,
    RefusalCode,
    StageResult,
    StageStatus,
    Task,
    Watched,
    WatchedEffect,
    WorkerRefusal,
)
from t6.instagantt.live_read import read_snapshot
from t6.schedule_sync.plan import ChangePlan, Edit, parse_change_plan

SYNC_ATTEMPTS: Final = 5

_REFUSAL_REASON: Final[dict[RefusalCode, OutcomeReason]] = {
    "auth_expired": "auth_expired",
    "wrong_account": "wrong_account",
    "wrong_project": "wrong_project",
    "grid_incomplete": "incomplete_coverage",
    "stale_target": "stale_expectation",
}


class ApprovalCheck(Protocol):
    """Is this approval reference still valid for exactly this plan (digest and target)? Defined by #816."""

    def is_valid(self, approval_ref: str, plan: ChangePlan) -> bool: ...


def new_run_id() -> str:
    return f"run-{uuid.uuid4().hex[:16]}"


def now() -> datetime:
    return datetime.now(timezone.utc)


def _pair(task: Task) -> DatePair | None:
    if task.start is None or task.due is None:
        return None
    return DatePair(start=task.start, due=task.due)


def _outcome(edit: Edit, status: OutcomeStatus, reason: OutcomeReason | None = None) -> Outcome:
    return Outcome(operation_id=edit.operation_id, stage="edits", status=status, reason=reason)


def _closure(watched: list[Watched], target_id: str) -> list[Watched]:
    """Every watched entry that moves when `target_id` moves, transitively (cycle-safe)."""
    seen = {target_id}
    queue = deque([target_id])
    out: list[Watched] = []
    while queue:
        current = queue.popleft()
        for w in watched:
            if w.related_task_id == current:
                out.append(w)
                if w.task_id not in seen:
                    seen.add(w.task_id)
                    queue.append(w.task_id)
    return out


class _Run:
    """One apply of the edits stage. Holds what the per-edit steps share; has no state between edits except `halted`."""

    def __init__(
        self,
        browser: ScheduleBrowser,
        plan: ChangePlan,
        approval_ref: str,
        run_id: str,
        store: CheckpointStore,
        clock: Callable[[], datetime],
        sync_attempts: int,
    ) -> None:
        self.browser = browser
        self.plan = plan
        self.approval_ref = approval_ref
        self.run_id = run_id
        self.store = store
        self.clock = clock
        self.sync_attempts = sync_attempts
        self.halted = False

    # --- the whole stage -----------------------------------------------------------------------

    def run(self) -> list[Outcome]:
        outcomes: list[Outcome] = []
        for edit in self.plan.edits:
            if self.halted:
                outcomes.append(_outcome(edit, "not_attempted"))
                continue
            outcome = self._edit(edit)
            if outcome.status in ("verified", "skipped_already_correct"):
                try:
                    self.store.record(
                        run_id=self.run_id,
                        plan_id=self.plan.plan_id,
                        plan_version=self.plan.plan_version,
                        plan_digest=self.plan.plan_digest,
                        approval_ref=self.approval_ref,
                        project_id=self.plan.scope.project_id,
                        outcome=outcome,
                    )
                except OSError:
                    self.halted = True  # the edit is on the page but not in the store: say so, and stop
                    outcome = _outcome(edit, "uncertain", "checkpoint_failed")
            outcomes.append(outcome)
        return outcomes

    # --- one edit ------------------------------------------------------------------------------

    def _edit(self, edit: Edit) -> Outcome:
        try:
            before = self._fresh_read()
        except WorkerRefusal as refusal:
            return _outcome(edit, "blocked", _REFUSAL_REASON[refusal.code])
        except BrowserUnavailable:
            self.halted = True
            return _outcome(edit, "blocked", "disconnected")
        except _NotInSync:
            return _outcome(edit, "blocked", "not_in_sync")

        decision = self._precheck(edit, before)
        if isinstance(decision, Outcome):
            return decision
        return self._write_and_verify(edit, before)

    def _fresh_read(self) -> LiveScheduleSnapshot:
        snapshot = read_snapshot(self.browser, self.plan.scope, clock=self.clock)
        waited = self._wait_in_sync()
        if waited is None:
            raise _NotInSync
        if waited:  # the page was still saving: what it showed may have been old
            snapshot = read_snapshot(self.browser, self.plan.scope, clock=self.clock)
        return snapshot

    def _wait_in_sync(self) -> int | None:
        """Poll the sync label. Return how many waits it took, or None if it never reached `In Sync`."""
        for waits in range(self.sync_attempts + 1):
            if self.browser.sync_state() == "in_sync":
                return waits
            if waits < self.sync_attempts:
                self.browser.settle()
        return None

    def _precheck(self, edit: Edit, snapshot: LiveScheduleSnapshot) -> Outcome | None:
        """A blocked or skipped outcome, or None when the edit may be written."""
        tasks = {t.task_id: t for t in snapshot.tasks}
        scope = {d.task_id: d for d in edit.downstream_scope}
        target = tasks.get(edit.target_task_id)
        if not snapshot.usable_for_apply or target is None or any(task_id not in tasks for task_id in scope):
            return _outcome(edit, "blocked", "incomplete_coverage")
        live = _pair(target)
        if live == edit.proposed:
            return self._skipped(edit, snapshot, live)
        if live != edit.expected_live or any(_pair(tasks[task_id]) != d.expected_live for task_id, d in scope.items()):
            return _outcome(edit, "blocked", "stale_expectation")
        moves_with = {w.task_id for w in _closure(snapshot.watched, edit.target_task_id)}
        moves_with |= {w.related_task_id for w in snapshot.watched if w.kind == "rollup" and w.task_id == edit.target_task_id}
        moves_with.discard(edit.target_task_id)
        if not moves_with <= set(scope):
            return _outcome(edit, "blocked", "unexpected_cascade")
        return None

    def _skipped(self, edit: Edit, snapshot: LiveScheduleSnapshot, live: DatePair) -> Outcome:
        return Outcome(
            operation_id=edit.operation_id,
            stage="edits",
            status="skipped_already_correct",
            target_id=edit.target_task_id,
            accepted=live,
            read_back_evidence=ReadBackEvidence(
                read_revision=snapshot.read_revision, read_at=snapshot.evidence.read_at, reloaded=False, in_sync=True
            ),
        )

    # --- the write -----------------------------------------------------------------------------

    def _write_and_verify(self, edit: Edit, before: LiveScheduleSnapshot) -> Outcome:
        browser, target = self.browser, edit.target_task_id
        try:
            self.store.record_attempt(
                project_id=self.plan.scope.project_id,
                run_id=self.run_id,
                plan_id=self.plan.plan_id,
                plan_version=self.plan.plan_version,
                plan_digest=self.plan.plan_digest,
                operation_id=edit.operation_id,
                stage="edits",
                target_task_id=target,
                expected_live=edit.expected_live,
                proposed=edit.proposed,
            )
        except OSError:
            self.halted = True  # no durable intent, so no write
            return _outcome(edit, "blocked", "checkpoint_failed")
        try:
            try:
                try:
                    browser.choose_start(target, edit.proposed.start)
                except WriteNotPossible:
                    self._cancel_quietly()  # nothing was written: the row or the picker was not there
                    return _outcome(edit, "blocked", "incomplete_coverage")
                picker = browser.picker_state()
                if not (picker.open and picker.task_id == target and picker.field == "due"):
                    browser.cancel_picker()  # wrong row, or no Due picker: the Start is a draft; discard it
                elif _disturbed(picker.committed_start, picker.committed_due, edit.expected_live):
                    browser.cancel_picker()
                    return _outcome(edit, "uncertain", "stale_expectation")  # a teammate edited it under our picker
                else:
                    browser.confirm_due(target, edit.proposed.due)
            except WriteNotPossible:
                self._cancel_quietly()
            return self._verify(edit, before)
        except BrowserUnavailable:
            self.halted = True
            return _outcome(edit, "uncertain", "disconnected")

    def _cancel_quietly(self) -> None:
        try:
            self.browser.cancel_picker()
        except WriteNotPossible:
            pass

    def _verify(self, edit: Edit, before: LiveScheduleSnapshot) -> Outcome:
        browser = self.browser
        try:
            if browser.picker_state().open:
                browser.cancel_picker()
            if self._wait_in_sync() is None:
                self.halted = True
                return _outcome(edit, "uncertain", "not_in_sync")
            browser.reload()
            if self._wait_in_sync() is None:
                self.halted = True
                return _outcome(edit, "uncertain", "not_in_sync")
            after = read_snapshot(browser, self.plan.scope, clock=self.clock)
        except WriteNotPossible:
            return _outcome(edit, "uncertain", "verification_failed")
        except WorkerRefusal as refusal:
            self.halted = refusal.code != "grid_incomplete"
            return _outcome(edit, "uncertain", _REFUSAL_REASON[refusal.code])
        if not after.usable_for_apply:
            return _outcome(edit, "uncertain", "incomplete_coverage")
        try:
            settled = browser.sync_state() == "in_sync"  # still In Sync after the whole read-back
        except WriteNotPossible:
            settled = False
        if not settled:
            self.halted = True
            return _outcome(edit, "uncertain", "not_in_sync")
        return self._judge(edit, before, after)

    def _judge(self, edit: Edit, before: LiveScheduleSnapshot, after: LiveScheduleSnapshot) -> Outcome:
        old = {t.task_id: t for t in before.tasks}
        new = {t.task_id: t for t in after.tasks}
        target = edit.target_task_id
        scope = {d.task_id for d in edit.downstream_scope}

        if set(new) != set(old) or any(new[i].title != old[i].title for i in old):
            return _outcome(edit, "uncertain", "verification_failed")
        if any(i != target and i not in scope and _pair(new[i]) != _pair(old[i]) for i in old):
            return _outcome(edit, "uncertain", "unexpected_cascade")
        if _links(_closure(before.watched, target)) != _links(_closure(after.watched, target)):
            return _outcome(edit, "uncertain", "verification_failed")  # a dependency or rollup link changed
        accepted = _pair(new[target])
        if accepted != edit.proposed:
            return _outcome(edit, "failed" if accepted == edit.expected_live else "uncertain", "verification_failed")
        if any(_pair(old[i]) is not None and _pair(new[i]) is None for i in scope):
            return _outcome(edit, "uncertain", "unexpected_cascade")

        effects = [
            WatchedEffect(
                task_id=w.task_id,
                kind=w.kind,
                related_task_id=w.related_task_id,
                start=new[w.task_id].start,
                due=new[w.task_id].due,
                within_scope=w.task_id in scope,
            )
            for w in _closure(after.watched, target)
            if w.task_id != target
        ]
        return Outcome(
            operation_id=edit.operation_id,
            stage="edits",
            status="verified",
            target_id=target,
            accepted=accepted,
            watched_effects=effects,
            read_back_evidence=ReadBackEvidence(
                read_revision=after.read_revision, read_at=after.evidence.read_at, reloaded=True, in_sync=True
            ),
        )


class _NotInSync(Exception):
    pass


def _links(entries: list[Watched]) -> set[tuple[str, str, str]]:
    return {(w.task_id, w.kind, w.related_task_id) for w in entries}


def _disturbed(start: str | None, due: str | None, expected: DatePair) -> bool:
    """The saved dates under the open picker are not what the plan expected. Fail closed: a value the driver could
    not read (None) counts as a difference."""
    return start != expected.start or due != expected.due


def _stage_status(outcomes: list[Outcome]) -> StageStatus:
    if all(o.status in ("verified", "skipped_already_correct") for o in outcomes):
        return "complete"
    if all(o.status == "not_attempted" for o in outcomes):
        return "not_attempted"
    return "incomplete"


def apply_plan(
    browser: ScheduleBrowser,
    payload: PlanPayload,
    approval_ref: str,
    *,
    approvals: ApprovalCheck,
    store: CheckpointStore,
    writable_projects: Collection[str],
    clock: Callable[[], datetime] = now,
    run_id: Callable[[], str] = new_run_id,
    sync_attempts: int = SYNC_ATTEMPTS,
) -> ApplyResult:
    """Apply the `edits` of an approved plan. Raises `pydantic.ValidationError` for a plan that does not parse or
    whose digest does not match, and `WriterBusy` when another apply holds the project. Every other stop is an
    outcome in the result."""
    plan = parse_change_plan(payload)
    rid = run_id()
    if not approvals.is_valid(approval_ref, plan):
        edits = [_outcome(e, "blocked", "approval_invalid") for e in plan.edits]
    elif plan.scope.project_id not in writable_projects:
        edits = [_outcome(e, "blocked", "wrong_project") for e in plan.edits]
    else:
        with store.writer(plan.scope.project_id):
            edits = _Run(browser, plan, approval_ref, rid, store, clock, sync_attempts).run()
    additions = [Outcome(operation_id=a.operation_id, stage="additions", status="not_attempted") for a in plan.additions]
    return ApplyResult(
        plan_id=plan.plan_id,
        plan_version=plan.plan_version,
        scope=plan.scope,
        plan_digest=plan.plan_digest,
        approval_ref=approval_ref,
        run_id=rid,
        stages=[StageResult(stage="edits", status=_stage_status(edits)), StageResult(stage="additions", status="not_attempted")],
        outcomes=edits + additions,
    )
