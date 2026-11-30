"""Reconcile (#824): decide, from a fresh read, what an interrupted or ambiguous apply actually did.

`reconcile(browser, scope, store=...)` takes every open attempt of the project (`CheckpointStore.unresolved_attempts`:
an `attempt` line with no later outcome or resolution), re-opens the page (reload) and re-reads the whole grid
(`read_snapshot`, `In Sync`), then decides each one from that read and the attempt's own record. It NEVER writes to the
page and never creates a task: the only thing it writes is the durable decision, in the checkpoint file, under the
project's writer lock (`WriterBusy` if an apply holds it).

Per attempt, one of:

- `verified`: it landed. The outcome carries the read-back evidence and is recorded as an ordinary `outcome` line (so a
  replay of the plan sees it), with the attempt's `run_id` and `plan_digest` and `resolved_by` naming this reconcile run.
- `not_attempted` (no reason): it did not land, the page is as before. A `resolution` line closes the attempt, so it is
  safe to re-plan and apply again with a new approval.
- `uncertain`: it stays open, nothing is recorded, and the entry says why.

An edit: the target shows the proposed pair -> `verified`; it still shows `expected_live` -> not landed; any other value
or no such task -> `uncertain` `verification_failed`.

An addition is never decided by title alone. Candidates are tasks on the page now that were not on the page before the
attempt (`known_task_ids`) and that no confirmed outcome already claims as its `target_id`. Exactly one candidate with the
attempt's title, with exactly the planned dates, at the planned place (the end of the project: no earlier-known task
after it; or right after the placement task) -> `verified` with that `target_id`. No candidate with the title and none
with the planned dates -> not landed. Two or more with the title -> `uncertain` `target_not_unique`. One with the
title but other dates or place, or the planned dates under another title -> `uncertain` `verification_failed`. An attempt
without `known_task_ids` (written before #824) -> `uncertain` `uncertain_save`.

Nothing is decided when the checkpoint file has a torn or damaged line (a line that may be one of these attempts'
records): the result sets `checkpoint_damaged` and lists `damaged_lines`, every open attempt is `uncertain`
`checkpoint_failed`, and the page is not touched. Nothing is decided either when the read is refused or unsettled (login,
account, project, coverage, `In Sync`) or the browser is gone: every open attempt is `uncertain` with that reason.

Baseline advance is the caller's decision. The worker only reports: `ReconcileResult.verified(plan_digest=..., run_id=...)`
lists what is confirmed, with evidence, and `CheckpointStore.confirmed` holds the same durably. No callback from an
unconfirmed click exists.

Known limit: the page does not tie a row to an operation ID. If our create silently did nothing and a teammate then added
exactly one task with the same title, dates and place, it reads as ours. See `docs/instagantt-apply-edits.md`.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Mapping
from datetime import datetime
from typing import Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from t6.instagantt.apply import REFUSAL_REASON, SYNC_ATTEMPTS, NotInSync, fresh_read, now
from t6.instagantt.browser import BrowserUnavailable, ScheduleBrowser, WriteNotPossible
from t6.instagantt.checkpoint import Attempt, CheckpointStore
from t6.instagantt.live import (
    DatePair,
    Digest,
    LiveScheduleSnapshot,
    Outcome,
    OutcomeReason,
    ReadBackEvidence,
    TargetScope,
    Task,
    WorkerRefusal,
)

RECONCILE_SCHEMA_VERSION: Final = "ReconcileResult/v1"


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ReconcileEntry(_Model):
    """The decision on one open attempt. `run_id`, `plan_id`, `plan_version` and `plan_digest` are the attempt's own."""

    run_id: str = Field(min_length=1)
    plan_id: str = Field(min_length=1)
    plan_version: int = Field(ge=1)
    plan_digest: Digest
    outcome: Outcome


class ReconcileResult(_Model):
    schema_version: Literal["ReconcileResult/v1"] = RECONCILE_SCHEMA_VERSION
    scope: TargetScope
    reconcile_run_id: str = Field(min_length=1)
    read_revision: str | None = None
    checkpoint_damaged: bool = False
    damaged_lines: list[int] = Field(default_factory=list)
    torn_tail: bool = False
    entries: list[ReconcileEntry] = Field(default_factory=list)

    def verified(self, *, plan_digest: str | None = None, run_id: str | None = None) -> list[ReconcileEntry]:
        """What reconcile proved landed, optionally for one plan digest or one apply run."""
        return [
            e
            for e in self.entries
            if e.outcome.status == "verified"
            and (plan_digest is None or e.plan_digest == plan_digest)
            and (run_id is None or e.run_id == run_id)
        ]


_RESULT: TypeAdapter[ReconcileResult] = TypeAdapter(ReconcileResult)


def parse_reconcile_result(payload: Mapping[str, Any]) -> ReconcileResult:
    return _RESULT.validate_python(payload)


def dump_reconcile_result(result: ReconcileResult) -> dict[str, Any]:
    dumped: dict[str, Any] = _RESULT.dump_python(result, mode="json")
    return dumped


def new_reconcile_id() -> str:
    return f"reconcile-{uuid.uuid4().hex[:16]}"


def _same_title(a: str, b: str) -> bool:
    return " ".join(a.split()).casefold() == " ".join(b.split()).casefold()


def _pair(task: Task) -> DatePair | None:
    if task.start is None or task.due is None:
        return None
    return DatePair(start=task.start, due=task.due)


def _entry(attempt: Attempt, outcome: Outcome) -> ReconcileEntry:
    return ReconcileEntry(
        run_id=attempt.run_id,
        plan_id=attempt.plan_id,
        plan_version=attempt.plan_version,
        plan_digest=attempt.plan_digest,
        outcome=outcome,
    )


def _uncertain(attempt: Attempt, reason: OutcomeReason, target_id: str | None = None) -> Outcome:
    return Outcome(operation_id=attempt.operation_id, stage=attempt.stage, status="uncertain", reason=reason, target_id=target_id)


class _Verdict:
    """What the read says about one attempt: landed (with the task and its pair), not landed, or uncertain."""

    def __init__(
        self,
        kind: Literal["landed", "not_landed", "uncertain"],
        *,
        task_id: str | None = None,
        pair: DatePair | None = None,
        reason: OutcomeReason = "verification_failed",
        candidate: str | None = None,
    ) -> None:
        self.kind, self.task_id, self.pair, self.reason, self.candidate = kind, task_id, pair, reason, candidate


def _decide_edit(attempt: Attempt, tasks: dict[str, Task]) -> _Verdict:
    if attempt.target_task_id is None or attempt.expected_live is None:
        return _Verdict("uncertain", reason="uncertain_save")
    target = tasks.get(attempt.target_task_id)
    if target is None:
        return _Verdict("uncertain")
    live = _pair(target)
    if live == attempt.proposed:
        return _Verdict("landed", task_id=target.task_id, pair=live)
    if live == attempt.expected_live:
        return _Verdict("not_landed")
    return _Verdict("uncertain")  # a third value: a teammate, a partial save, or a cascade


def _decide_addition(attempt: Attempt, snapshot: LiveScheduleSnapshot, claimed: set[str]) -> _Verdict:
    if attempt.known_task_ids is None or attempt.title is None:
        return _Verdict("uncertain", reason="uncertain_save")  # no record of what was on the page before
    known = set(attempt.known_task_ids)
    fresh = [t for t in snapshot.tasks if t.task_id not in known and t.task_id not in claimed]
    same_title = [t for t in fresh if _same_title(t.title, attempt.title)]
    if len(same_title) > 1:
        return _Verdict("uncertain", reason="target_not_unique")
    if not same_title:
        if any(_pair(t) == attempt.proposed for t in fresh):
            return _Verdict("uncertain")  # the planned dates under another title: not provably ours, not provably absent
        return _Verdict("not_landed")
    candidate = same_title[0]
    order = [t.task_id for t in snapshot.tasks]
    index = order.index(candidate.task_id)
    if attempt.after_task_id is None:
        placed = not any(i in known for i in order[index + 1 :])
    else:
        placed = attempt.after_task_id in order and order.index(attempt.after_task_id) + 1 == index
    live = _pair(candidate)
    if live != attempt.proposed or not placed:
        return _Verdict("uncertain", candidate=candidate.task_id)
    return _Verdict("landed", task_id=candidate.task_id, pair=live)


def reconcile(
    browser: ScheduleBrowser,
    scope: TargetScope,
    *,
    store: CheckpointStore,
    clock: Callable[[], datetime] = now,
    run_id: Callable[[], str] = new_reconcile_id,
    sync_attempts: int = SYNC_ATTEMPTS,
) -> ReconcileResult:
    """Decide every open attempt of `scope.project_id`. Reads the page; writes only the durable decisions.

    Raises `WriterBusy` when an apply holds the project and `OSError` when the checkpoint file cannot be read."""
    rid = run_id()
    project = scope.project_id
    with store.writer(project):
        damaged, torn = store.damaged_lines(project), store.torn_tail(project)
        open_attempts = store.unresolved_attempts(project)

        def done(entries: list[ReconcileEntry], revision: str | None = None) -> ReconcileResult:
            return ReconcileResult(
                scope=scope,
                reconcile_run_id=rid,
                read_revision=revision,
                checkpoint_damaged=bool(damaged),
                damaged_lines=damaged,
                torn_tail=torn,
                entries=entries,
            )

        def all_uncertain(reason: OutcomeReason) -> ReconcileResult:
            return done([_entry(a, _uncertain(a, reason)) for a in open_attempts])

        if not open_attempts:
            return done([])
        if damaged:
            return all_uncertain("checkpoint_failed")  # a damaged line may be one of these attempts' records
        try:
            browser.reload()  # re-open: saved values only
            snapshot = fresh_read(browser, scope, clock, sync_attempts)
        except WorkerRefusal as refusal:
            return all_uncertain(REFUSAL_REASON[refusal.code])
        except BrowserUnavailable:
            return all_uncertain("disconnected")
        except NotInSync:
            return all_uncertain("not_in_sync")
        except WriteNotPossible:
            return all_uncertain("verification_failed")
        if not snapshot.usable_for_apply:
            return all_uncertain("incomplete_coverage")

        tasks = {t.task_id: t for t in snapshot.tasks}
        claimed = {c.target_id for c in store.read(project) if c.stage == "additions"}
        evidence = ReadBackEvidence(read_revision=snapshot.read_revision, read_at=snapshot.evidence.read_at, reloaded=True, in_sync=True)
        entries: list[ReconcileEntry] = []
        for attempt in open_attempts:
            verdict = _decide_edit(attempt, tasks) if attempt.stage == "edits" else _decide_addition(attempt, snapshot, claimed)
            entries.append(_entry(attempt, _settle(store, project, rid, attempt, verdict, evidence, claimed)))
        return done(entries, snapshot.read_revision)


def _settle(
    store: CheckpointStore, project: str, rid: str, attempt: Attempt, verdict: _Verdict, evidence: ReadBackEvidence, claimed: set[str]
) -> Outcome:
    """Turn the verdict into an outcome and write it down. A decision the store cannot take is not reported as decided."""
    if verdict.kind == "uncertain":
        return _uncertain(attempt, verdict.reason, verdict.candidate)
    try:
        if verdict.kind == "not_landed":
            store.record_resolution(project_id=project, attempt=attempt, resolved_by=rid)
            return Outcome(operation_id=attempt.operation_id, stage=attempt.stage, status="not_attempted")
        assert verdict.task_id is not None and verdict.pair is not None
        landed = Outcome(
            operation_id=attempt.operation_id,
            stage=attempt.stage,
            status="verified",
            target_id=verdict.task_id,
            accepted=verdict.pair,
            read_back_evidence=evidence,
        )
        store.record(
            run_id=attempt.run_id,
            plan_id=attempt.plan_id,
            plan_version=attempt.plan_version,
            plan_digest=attempt.plan_digest,
            approval_ref=rid,
            project_id=project,
            outcome=landed,
            resolved_by=rid,
        )
    except OSError:
        return _uncertain(attempt, "checkpoint_failed", verdict.task_id)
    if attempt.stage == "additions":
        claimed.add(verdict.task_id)
    return landed
