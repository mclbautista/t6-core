"""The edits and additions stages of `apply`: verified date edits with cascade checks (#822), then gated creations
(#823).

`apply_plan` takes a `ChangePlan/v1` payload (digest verified by `parse_change_plan`) and an approval reference
and returns `ApplyResult/v1`. It acts on `edits`, then on `additions` (see the end of this docstring). `noops`,
`conflicts` and `held` are never executed and get no outcome.

Order of checks for the plan: approval still valid, project on the writer allowlist, one writer per project
(`WriterBusy`). Then, per edit, in plan order, each on a fresh read (an earlier edit's cascade is seen by the next):

1. Read the whole grid (`read_snapshot`: login, workbook, project, complete coverage). A refusal maps to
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
Only confirmed outcomes are checkpointed (`t6.integrations.instagantt.checkpoint`), and an `attempt` line with the intended
values is written before the first page step of each edit. If the attempt cannot be written the edit is
`blocked` `checkpoint_failed`; if the confirmed outcome cannot be written after a verified write the edit is
reported `uncertain` `checkpoint_failed`. Either stops the run (the edits not yet tried are `not_attempted`) and
no earlier outcome is lost; `apply_plan` never lets a checkpoint `OSError` escape. Races the page cannot exclude are in
`docs/instagantt-apply-edits.md`.

Additions stage (#823). It runs inside the same writer lock, after the edits, and only if the gate holds: no run
stop, and every edit `verified` or `skipped_already_correct`. Otherwise every addition is `not_attempted`
`gate_not_met` and nothing is created. Then, one addition at a time in plan order, each on a fresh read:

0. A torn or damaged checkpoint line: `blocked` `checkpoint_failed`, before any read or write (it could be this
   operation's record). A placement the driver cannot do (`supports_placement`): `blocked` `unsupported_placement`,
   before any attempt line.
1. An `attempt` line for this operation ID with no outcome line after it (`unresolved_attempts`) means an earlier
   submit may have landed: `uncertain` `uncertain_save`, nothing is submitted. Reconcile (#824) decides it.
   Replay (#824): a confirmed outcome line for this operation (apply or reconcile), with no attempt after it, creates
   nothing. The addition is `verified` again from a fresh read only if the checkpointed task ID is still on the page
   with the accepted dates and the planned title; otherwise `blocked` `stale_expectation`. Never by title alone.
2. Fresh read (login, project, complete coverage, `In Sync`), the placement task exists, and no task in
   the project has the title (case and spacing ignored): else `blocked` (`expected_absence_failed` for a same-title
   task). The whole project is checked, not only the placement: a duplicate elsewhere also blocks.
3. A durable `attempt` line (stage `additions`, no target, the title and the date pair) BEFORE the submit. If it
   cannot be written: `blocked` `checkpoint_failed`, nothing submitted.
4. `create_task(operation_id, title, start, due, after_task_id)`. Once. A timeout or disconnect is `uncertain`; a
   step that could not run still goes to the read-back, never to a second try.
5. `In Sync`, reload, read the whole grid. Verified only when the old tasks are untouched (titles, dates, order,
   links) and exactly ONE new task ID exists, with the planned title, the planned date pair and the planned
   placement. Zero or several new tasks, or a new task with another title: `uncertain` `target_not_unique`. Right
   title but other dates or place: `uncertain` `verification_failed` with that `target_id`.
6. The verified outcome is checkpointed with the assigned task ID (the only place the ID is recorded). If that write
   fails the addition is `uncertain` `checkpoint_failed`, so a re-run sees an open attempt and creates nothing.

Any outcome that is not `verified` stops the stage: the additions not yet tried are `not_attempted`. A creation is
never repeated on a retry, a title or a date alone.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Collection
from typing import Any, Protocol

from t6.integrations.instagantt.browser import BrowserUnavailable, ScheduleBrowser, WriteNotPossible
from t6.integrations.instagantt.checkpoint import Checkpoint, CheckpointStore, PlanIdentity
from t6.integrations.instagantt.clock import Clock, new_run_id, now
from t6.integrations.instagantt.live import (
    ApplyResult,
    DatePair,
    LiveScheduleSnapshot,
    Outcome,
    OutcomeReason,
    OutcomeStatus,
    PlanPayload,
    ReadBackEvidence,
    Stage,
    StageResult,
    StageStatus,
    Watched,
    WatchedEffect,
    WorkerRefusal,
    same_title,
)
from t6.integrations.instagantt.live_read import read_snapshot
from t6.integrations.instagantt.readback import REFUSAL_REASON, SYNC_ATTEMPTS, NotInSync, fresh_read, wait_in_sync
from t6.integrations.instagantt.schedule_sync.plan import Addition, ChangePlan, Edit, parse_change_plan


class ApprovalCheck(Protocol):
    """Is this approval reference still valid for exactly this plan (digest and target)? Defined by #816."""

    def is_valid(self, approval_ref: str, plan: ChangePlan) -> bool: ...


def _outcome(
    op: Edit | Addition, status: OutcomeStatus, reason: OutcomeReason | None = None, *, target_id: str | None = None
) -> Outcome:
    stage: Stage = "edits" if isinstance(op, Edit) else "additions"
    return Outcome(operation_id=op.operation_id, stage=stage, status=status, reason=reason, target_id=target_id)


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
    """One apply: the edits stage, then the additions stage. Holds what the per-operation steps share; the only state
    between operations is `halted`."""

    def __init__(
        self,
        browser: ScheduleBrowser,
        plan: ChangePlan,
        approval_ref: str,
        run_id: str,
        store: CheckpointStore,
        clock: Clock,
        sync_attempts: int,
    ) -> None:
        self.browser = browser
        self.plan = plan
        self.approval_ref = approval_ref
        self.identity = PlanIdentity(plan.plan_id, plan.plan_version, plan.plan_digest)
        self.project = plan.scope.project_id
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
            outcomes.append(self._checkpointed(self._edit(edit)))
        return outcomes

    def _checkpointed(self, outcome: Outcome) -> Outcome:
        """Record a confirmed outcome. If the store cannot take it the operation is on the page but not in the store:
        say so (`uncertain`, keeping the target ID) and stop the run."""
        if outcome.status not in ("verified", "skipped_already_correct"):
            return outcome
        try:
            self.store.record(
                run_id=self.run_id,
                plan=self.identity,
                approval_ref=self.approval_ref,
                project_id=self.project,
                outcome=outcome,
            )
        except OSError:
            self.halted = True
            # An addition's task ID exists only in this outcome, so it is kept for the report. An edit's target is a
            # task the plan already names, so the downgrade drops it.
            target = outcome.target_id if outcome.stage == "additions" else None
            return Outcome(
                operation_id=outcome.operation_id,
                stage=outcome.stage,
                status="uncertain",
                reason="checkpoint_failed",
                target_id=target,
            )
        return outcome

    def _record_attempt(self, operation_id: str, stage: Stage, **intent: Any) -> None:
        """Write the intent line before the first page step. `intent` is the stage's own fields; raises OSError."""
        self.store.record_attempt(
            project_id=self.project, run_id=self.run_id, plan=self.identity, operation_id=operation_id, stage=stage, **intent
        )

    def _read_or_block(self, op: Edit | Addition) -> LiveScheduleSnapshot | Outcome:
        """A fresh read of the whole grid, or the `blocked` outcome of an operation that cannot start from it."""
        try:
            return fresh_read(self.browser, self.plan.scope, self.clock, self.sync_attempts)
        except WorkerRefusal as refusal:
            return _outcome(op, "blocked", REFUSAL_REASON[refusal.code])
        except BrowserUnavailable:
            self.halted = True
            return _outcome(op, "blocked", "disconnected")
        except NotInSync:
            return _outcome(op, "blocked", "not_in_sync")

    # --- one edit ------------------------------------------------------------------------------

    def _edit(self, edit: Edit) -> Outcome:
        before = self._read_or_block(edit)
        if isinstance(before, Outcome):
            return before

        decision = self._precheck(edit, before)
        if isinstance(decision, Outcome):
            return decision
        return self._write_and_verify(edit, before)

    def _precheck(self, edit: Edit, snapshot: LiveScheduleSnapshot) -> Outcome | None:
        """A blocked or skipped outcome, or None when the edit may be written."""
        tasks = {t.task_id: t for t in snapshot.tasks}
        scope = {d.task_id: d for d in edit.downstream_scope}
        target = tasks.get(edit.target_task_id)
        if not snapshot.usable_for_apply or target is None or any(task_id not in tasks for task_id in scope):
            return _outcome(edit, "blocked", "incomplete_coverage")
        live = target.date_pair()
        if live == edit.proposed:
            return self._skipped(edit, snapshot, live)
        if live != edit.expected_live or any(tasks[task_id].date_pair() != d.expected_live for task_id, d in scope.items()):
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
            self._record_attempt(
                edit.operation_id, "edits", target_task_id=target, expected_live=edit.expected_live, proposed=edit.proposed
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
        after = self._read_back(lambda status, reason: _outcome(edit, status, reason))
        return after if isinstance(after, Outcome) else self._judge(edit, before, after)

    def _read_back(self, stop: Callable[[OutcomeStatus, OutcomeReason], Outcome]) -> LiveScheduleSnapshot | Outcome:
        """After a write: close any picker, wait for `In Sync`, reload, read the whole grid, check `In Sync` again.
        Returns the usable snapshot, or the `uncertain` outcome (made by `stop`) when that cannot be had."""
        browser = self.browser
        try:
            if browser.picker_state().open:
                browser.cancel_picker()
            if wait_in_sync(self.browser, self.sync_attempts) is None:
                self.halted = True
                return stop("uncertain", "not_in_sync")
            browser.reload()
            if wait_in_sync(self.browser, self.sync_attempts) is None:
                self.halted = True
                return stop("uncertain", "not_in_sync")
            after = read_snapshot(browser, self.plan.scope, clock=self.clock)
        except WriteNotPossible:
            return stop("uncertain", "verification_failed")
        except WorkerRefusal as refusal:
            self.halted = refusal.code != "grid_incomplete"
            return stop("uncertain", REFUSAL_REASON[refusal.code])
        if not after.usable_for_apply:
            return stop("uncertain", "incomplete_coverage")
        try:
            settled = browser.sync_state() == "in_sync"  # still In Sync after the whole read-back
        except WriteNotPossible:
            settled = False
        if not settled:
            self.halted = True
            return stop("uncertain", "not_in_sync")
        return after

    def _judge(self, edit: Edit, before: LiveScheduleSnapshot, after: LiveScheduleSnapshot) -> Outcome:
        old = {t.task_id: t for t in before.tasks}
        new = {t.task_id: t for t in after.tasks}
        target = edit.target_task_id
        scope = {d.task_id for d in edit.downstream_scope}

        if set(new) != set(old) or any(new[i].title != old[i].title for i in old):
            return _outcome(edit, "uncertain", "verification_failed")
        if any(i != target and i not in scope and new[i].date_pair() != old[i].date_pair() for i in old):
            return _outcome(edit, "uncertain", "unexpected_cascade")
        if _links(_closure(before.watched, target)) != _links(_closure(after.watched, target)):
            return _outcome(edit, "uncertain", "verification_failed")  # a dependency or rollup link changed
        accepted = new[target].date_pair()
        if accepted != edit.proposed:
            return _outcome(edit, "failed" if accepted == edit.expected_live else "uncertain", "verification_failed")
        if any(old[i].date_pair() is not None and new[i].date_pair() is None for i in scope):
            return _outcome(edit, "uncertain", "unexpected_cascade")

        effects = [
            WatchedEffect(
                task_id=w.task_id,
                kind=w.kind,
                related_task_id=w.related_task_id,
                before_start=old[w.task_id].start,
                before_due=old[w.task_id].due,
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

    # --- the additions stage (#823) --------------------------------------------------------------

    def run_additions(self) -> list[Outcome]:
        """One creation at a time, in plan order. Any outcome that is not `verified` stops the stage."""
        outcomes: list[Outcome] = []
        for add in self.plan.additions:
            if self.halted:
                outcomes.append(_outcome(add, "not_attempted"))
                continue
            outcome = self._checkpointed(self._add(add))
            if outcome.status != "verified":
                self.halted = True
            outcomes.append(outcome)
        return outcomes

    def _add(self, add: Addition) -> Outcome:
        project = self.project
        try:
            if self.store.damaged_lines(project):
                return _outcome(add, "blocked", "checkpoint_failed")  # a torn or damaged line could be this operation's record
            if any(a.operation_id == add.operation_id for a in self.store.unresolved_attempts(project)):
                return _outcome(add, "uncertain", "uncertain_save")  # may have landed: never submit it again
            confirmed = self.store.verified_outcome(project, add.operation_id)
        except OSError:
            return _outcome(add, "blocked", "checkpoint_failed")  # cannot prove there was no earlier attempt
        after_id = add.placement.after_task_id
        if confirmed is None and not self.browser.supports_placement(after_id):
            return _outcome(add, "blocked", "unsupported_placement")  # refused before any attempt line exists
        before = self._read_or_block(add)
        if isinstance(before, Outcome):
            return before

        if not before.usable_for_apply:
            return _outcome(add, "blocked", "incomplete_coverage")
        if confirmed is not None:
            return self._replayed(add, confirmed, before)
        ids = {t.task_id for t in before.tasks}
        if after_id is not None and after_id not in ids:
            return _outcome(add, "blocked", "incomplete_coverage")
        if any(same_title(t.title, add.title) for t in before.tasks):
            return _outcome(add, "blocked", "expected_absence_failed")

        try:
            self._record_attempt(
                add.operation_id,
                "additions",
                title=add.title,
                proposed=add.proposed,
                after_task_id=after_id,
                known_task_ids=[t.task_id for t in before.tasks],
            )
        except OSError:
            return _outcome(add, "blocked", "checkpoint_failed")  # no durable intent, so no submit
        try:
            try:
                self.browser.create_task(add.operation_id, add.title, add.proposed.start, add.proposed.due, after_id)
            except WriteNotPossible:
                pass  # the step may have acted before it stopped: the read-back decides, never a second submit
            after = self._read_back(lambda status, reason: _outcome(add, status, reason))
        except BrowserUnavailable:
            self.halted = True
            return _outcome(add, "uncertain", "disconnected")
        return after if isinstance(after, Outcome) else self._judge_creation(add, before, after)

    def _replayed(self, add: Addition, confirmed: Checkpoint, snapshot: LiveScheduleSnapshot) -> Outcome:
        """An addition an earlier run (or reconcile) confirmed. Nothing is created: it is verified again only if the
        checkpointed task ID is still on the page with the accepted dates and the planned title, and the plan still
        asks for those dates. Never matched by title alone; if the task is gone or changed, nothing is created either."""
        target = next((t for t in snapshot.tasks if t.task_id == confirmed.target_id), None)
        if (
            target is None
            or confirmed.accepted != add.proposed
            or target.date_pair() != confirmed.accepted
            or not same_title(target.title, add.title)
        ):
            return _outcome(add, "blocked", "stale_expectation")
        return Outcome(
            operation_id=add.operation_id,
            stage="additions",
            status="verified",
            target_id=target.task_id,
            accepted=confirmed.accepted,
            read_back_evidence=ReadBackEvidence(
                read_revision=snapshot.read_revision, read_at=snapshot.evidence.read_at, reloaded=False, in_sync=True
            ),
        )

    def _judge_creation(self, add: Addition, before: LiveScheduleSnapshot, after: LiveScheduleSnapshot) -> Outcome:
        old = {t.task_id: t for t in before.tasks}
        new = {t.task_id: t for t in after.tasks}
        if any(i not in new or new[i].title != old[i].title for i in old):
            return _outcome(add, "uncertain", "verification_failed")
        if any(new[i].date_pair() != old[i].date_pair() for i in old):
            return _outcome(add, "uncertain", "unexpected_cascade")
        order_before = [t.task_id for t in before.tasks]
        order_after = [t.task_id for t in after.tasks]
        created = [i for i in order_after if i not in old]
        if [i for i in order_after if i in old] != order_before or _links(before.watched) != _links(after.watched):
            return _outcome(add, "uncertain", "verification_failed")
        if len(created) != 1 or not same_title(new[created[0]].title, add.title):
            return _outcome(add, "uncertain", "target_not_unique")
        target = created[0]
        wanted_index = len(order_after) - 1 if add.placement.after_task_id is None else order_after.index(add.placement.after_task_id) + 1
        accepted = new[target].date_pair()
        if accepted != add.proposed or order_after.index(target) != wanted_index:
            return _outcome(add, "uncertain", "verification_failed", target_id=target)
        return Outcome(
            operation_id=add.operation_id,
            stage="additions",
            status="verified",
            target_id=target,
            accepted=accepted,
            read_back_evidence=ReadBackEvidence(
                read_revision=after.read_revision, read_at=after.evidence.read_at, reloaded=True, in_sync=True
            ),
        )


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
    clock: Clock = now,
    run_id: Callable[[], str] = new_run_id,
    sync_attempts: int = SYNC_ATTEMPTS,
) -> ApplyResult:
    """Apply the `edits`, then the gated `additions`, of an approved plan.

    Raises `pydantic.ValidationError` for a plan that does not parse or whose digest does not match, and `WriterBusy` when another apply holds the project. Every other stop is an
    outcome in the result."""
    plan = parse_change_plan(payload)
    rid = run_id()
    if not approvals.is_valid(approval_ref, plan):
        edits = [_outcome(e, "blocked", "approval_invalid") for e in plan.edits]
        additions = [_outcome(a, "not_attempted") for a in plan.additions]
    elif plan.scope.project_id not in writable_projects:
        edits = [_outcome(e, "blocked", "wrong_project") for e in plan.edits]
        additions = [_outcome(a, "not_attempted") for a in plan.additions]
    else:
        with store.writer(plan.scope.project_id):  # one lock for both stages
            run = _Run(browser, plan, approval_ref, rid, store, clock, sync_attempts)
            edits = run.run()
            if not run.halted and all(o.status in ("verified", "skipped_already_correct") for o in edits):
                additions = run.run_additions()
            else:
                additions = [_outcome(a, "not_attempted", "gate_not_met") for a in plan.additions]
    additions_status: StageStatus = _stage_status(additions) if additions else "not_attempted"
    return ApplyResult(
        plan_id=plan.plan_id,
        plan_version=plan.plan_version,
        scope=plan.scope,
        plan_digest=plan.plan_digest,
        approval_ref=approval_ref,
        run_id=rid,
        stages=[StageResult(stage="edits", status=_stage_status(edits)), StageResult(stage="additions", status=additions_status)],
        outcomes=edits + additions,
    )
