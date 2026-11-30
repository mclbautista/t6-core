"""build_plan: the three-way diff. A pure function; the same inputs give the same plan, digest included.

Per candidate, first match wins:

1. live read incomplete          -> held `live_incomplete` (a short read is never evidence)
2. group `incomplete`            -> held `group_incomplete`
3. tentative, not accepted       -> held `tentative` (`accept_tentative=True` lets it through, marker kept)
4. title empty or over 200       -> held `title_invalid` (whitespace, including newlines, is collapsed first)
5. no association                -> held `unreviewed_new_task`
6. association `new`             -> addition (held `placement_unresolved` when the placement names no live task)
7. association `match`:
   task absent from live         -> held `target_missing` (never a delete, never an addition)
   two candidates, one task      -> both held `duplicate_target`
   live task unscheduled         -> held `live_unscheduled` (not a v1 operation)
   proposed == live              -> noop
   live == baseline              -> edit
   otherwise                     -> conflict (`live_changed_since_baseline`, or `baseline_missing`); no winner

A source ID, when the candidate has one and the associations name it, is the association key; otherwise the
`candidate_key`. Held groups carry no candidates (the source contract guarantees it), so they appear only in the
preview. A live task no candidate names is left alone: absence from the source is never a deletion.

IDs: edit `edit-<task_id>`, addition `add-<16 hex>` (sha256 of source document, tab and the source ID or
candidate key), noop/conflict `noop-<task_id>`/`conflict-<task_id>`, held `held-<16 hex>` (same hash as additions).
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from typing import Literal

from pydantic import BaseModel, ConfigDict, model_validator

from t6.instagantt.live import DatePair, LiveScheduleSnapshot, Task, Watched
from t6.schedule.contract import Candidate, ScheduleSnapshot
from t6.schedule_sync.plan import (
    Addition,
    BaselineRef,
    ChangePlan,
    Conflict,
    ConflictReason,
    Downstream,
    Edit,
    ExpectedAbsence,
    Held,
    HeldReason,
    LiveRef,
    Noop,
    Placement,
    PreviewCoverage,
    Provenance,
    References,
    SourceRef,
    canonical_digest,
    compute_digest,
)

_END = Placement(position="end_of_project")


class Association(BaseModel):
    """A reviewed link from a source entry to the live project. Plain input; the review is a later ticket."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["match", "new"]
    task_id: str | None = None
    placement: Placement = _END

    @model_validator(mode="after")
    def _shape(self) -> Association:
        if (self.kind == "match") != (self.task_id is not None):
            raise ValueError("a match names a task_id; a new task does not")
        return self


Associations = Mapping[str, Association | str]  # a bare string is shorthand for a match with that task ID


def _short(*parts: str) -> str:
    return hashlib.sha256("\x1f".join(parts).encode()).hexdigest()[:16]


def _normal(association: Association | str) -> Association:
    return Association(kind="match", task_id=association) if isinstance(association, str) else association


def _pair(task: Task) -> DatePair | None:
    if task.start is None or task.due is None:
        return None
    return DatePair(start=task.start, due=task.due)


def _span(pair: DatePair) -> str:
    return f"{pair.start}..{pair.due}"


def build_plan(
    source: ScheduleSnapshot,
    live: LiveScheduleSnapshot,
    baseline: Mapping[str, DatePair],
    associations: Associations,
    *,
    accept_tentative: bool = False,
    plan_version: int = 1,
) -> ChangePlan:
    """Diff the source, the live read and the last-verified baseline into a validated `ChangePlan/v1`.

    `plan_version` is the caller's counter for this plan ID (source tab plus target); it is part of the digest.
    """
    assoc = {key: _normal(value) for key, value in associations.items()}
    live_tasks = {t.task_id: t for t in live.tasks}
    group_status = {g.group_key: g.status for g in source.groups}
    scope_id = (source.source_scope.document_id, source.source_scope.tab_id)

    def association_of(c: Candidate) -> Association | None:
        if c.source_id is not None and c.source_id in assoc:
            return assoc[c.source_id]
        return assoc.get(c.candidate_key)

    # A task named by two candidates is ambiguous: neither is acted on.
    claims: dict[str, int] = {}
    for c in source.candidates:
        a = association_of(c)
        if a is not None and a.task_id is not None:
            claims[a.task_id] = claims.get(a.task_id, 0) + 1

    edits: list[Edit] = []
    additions: list[Addition] = []
    noops: list[Noop] = []
    conflicts: list[Conflict] = []
    held: list[Held] = []

    for c in source.candidates:
        proposed = DatePair(start=c.start, due=c.due)
        title = " ".join(c.title.split())
        ident = _short(*scope_id, "source_id" if c.source_id else "candidate_key", c.source_id or c.candidate_key)
        prov = Provenance(
            candidate_key=c.candidate_key,
            source_id=c.source_id,
            group_key=c.group_key,
            anchor=c.provenance.anchor,
            range=c.provenance.range,
        )
        a = association_of(c)

        def hold(reason: HeldReason, why: str, target: str | None = None, *, c: Candidate = c) -> None:
            held.append(
                Held(
                    item_id=f"held-{ident}",
                    reason=reason,
                    title=title,
                    proposed=proposed,
                    target_task_id=target,
                    provenance=prov,
                    tentative=c.tentative,
                    explanation=f"Held, not applied: {why}",
                )
            )

        if not live.usable_for_apply:
            hold("live_incomplete", "the live read covered only part of the project.")
        elif group_status[c.group_key] != "complete":
            hold("group_incomplete", f"group {c.group_key} was not fully read from the source.")
        elif c.tentative is not None and not accept_tentative:
            hold("tentative", f"the source marks this entry tentative ({c.tentative}) and tentative entries were not accepted.")
        elif not title or len(title) > 200:
            hold("title_invalid", "the title is empty or too long to create as a task.")
        elif a is None:
            hold("unreviewed_new_task", "no reviewed match to a live task; it may be a new task.")
        elif a.kind == "new":
            after = a.placement.after_task_id
            if after is not None and after not in live_tasks:
                hold("placement_unresolved", f"the placement names task {after}, which is not in the live read.")
            else:
                additions.append(
                    Addition(
                        operation_id=f"add-{ident}",
                        title=title,
                        proposed=proposed,
                        expected_absence=ExpectedAbsence(title=title),
                        placement=a.placement,
                        provenance=prov,
                        tentative=c.tentative,
                        explanation=f"Create task '{title}' at {_span(proposed)}, reviewed as a new task.",
                    )
                )
        else:
            assert a.task_id is not None
            task = live_tasks.get(a.task_id)
            current = None if task is None else _pair(task)
            if task is None:
                hold("target_missing", f"task {a.task_id} is not in the live read.", a.task_id)
            elif claims[a.task_id] > 1:
                hold("duplicate_target", f"more than one source entry names task {a.task_id}.", a.task_id)
            elif current is None:
                hold("live_unscheduled", f"task {a.task_id} has no dates in the live read.", a.task_id)
            elif current == proposed:
                noops.append(
                    Noop(
                        item_id=f"noop-{a.task_id}",
                        target_task_id=a.task_id,
                        live=current,
                        provenance=prov,
                        tentative=c.tentative,
                        explanation=f"Task {a.task_id} already has {_span(current)}.",
                    )
                )
            elif baseline.get(a.task_id) == current:
                edits.append(
                    Edit(
                        operation_id=f"edit-{a.task_id}",
                        target_task_id=a.task_id,
                        title=task.title,
                        expected_live=current,
                        proposed=proposed,
                        downstream_scope=_downstream(live, live_tasks, a.task_id),
                        provenance=prov,
                        tentative=c.tentative,
                        explanation=(
                            f"Move task {a.task_id} from {_span(current)} to {_span(proposed)}; "
                            "live matches the last verified dates."
                        ),
                    )
                )
            else:
                base = baseline.get(a.task_id)
                reason: ConflictReason = "baseline_missing" if base is None else "live_changed_since_baseline"
                known = "and no last verified dates exist. " if base is None else f"and last verified was {_span(base)}. "
                conflicts.append(
                    Conflict(
                        item_id=f"conflict-{a.task_id}",
                        target_task_id=a.task_id,
                        reason=reason,
                        live=current,
                        baseline=base,
                        proposed=proposed,
                        provenance=prov,
                        tentative=c.tentative,
                        explanation=(
                            f"Source says {_span(proposed)}, live says {_span(current)}, {known}"
                            "No winner is chosen; a person decides."
                        ),
                    )
                )

    edits.sort(key=lambda e: (e.proposed.start, e.proposed.due, e.operation_id))
    additions.sort(key=lambda e: (e.proposed.start, e.proposed.due, e.operation_id))
    noops.sort(key=lambda n: (n.live.start, n.live.due, n.item_id))
    conflicts.sort(key=lambda k: (k.proposed.start, k.proposed.due, k.item_id))
    held.sort(key=lambda h: (h.proposed.start, h.proposed.due, h.item_id))

    unsigned = ChangePlan.model_construct(
        schema_version="ChangePlan/v1",
        plan_id=f"plan-{_short(live.scope.account, live.scope.workbook, live.scope.project_id, *scope_id)}",
        plan_version=plan_version,
        plan_digest="0" * 64,
        scope=live.scope,
        references=References(
            source=SourceRef(
                document_id=source.source_scope.document_id,
                tab_id=source.source_scope.tab_id,
                revision=source.source_revision,
            ),
            live=LiveRef(read_revision=live.read_revision, view=live.view),
            baseline=BaselineRef(
                entries=len(baseline),
                digest=canonical_digest({k: v.model_dump(mode="json") for k, v in baseline.items()}),
            ),
        ),
        preview=PreviewCoverage(
            source_coverage=source.coverage.status,
            live_coverage=live.coverage.status,
            live_rows_rendered=live.coverage.rows_rendered,
            live_rows_expected=live.coverage.rows_expected,
            candidates=len(source.candidates),
            held_groups=sorted(k for k, s in group_status.items() if s == "held"),
            incomplete_groups=sorted(k for k, s in group_status.items() if s == "incomplete"),
            accept_tentative=accept_tentative,
            counts={
                "edits": len(edits),
                "additions": len(additions),
                "noops": len(noops),
                "conflicts": len(conflicts),
                "held": len(held),
            },
        ),
        edits=edits,
        additions=additions,
        noops=noops,
        conflicts=conflicts,
        held=held,
    )
    return ChangePlan.model_validate({**unsigned.model_dump(mode="json"), "plan_digest": compute_digest(unsigned)})


def _downstream(live: LiveScheduleSnapshot, tasks: Mapping[str, Task], target: str) -> list[Downstream]:
    """Every task that may move when `target` moves, transitively and cycle-safe.

    A watched entry's `task_id` moves when its `related_task_id` moves (both kinds), so the walk goes from a task
    to the entries that name it as related. Each result carries its current live pair as the precondition.
    """
    followers: dict[str, list[Watched]] = {}
    for w in live.watched:
        followers.setdefault(w.related_task_id, []).append(w)
    found: dict[str, Downstream] = {}
    queue = [target]
    seen = {target}
    while queue:
        for w in followers.get(queue.pop(0), []):
            if w.task_id in seen:
                continue
            seen.add(w.task_id)
            queue.append(w.task_id)
            subject = tasks.get(w.task_id)
            if subject is not None:
                expected = _pair(subject)
            else:
                expected = DatePair(start=w.start, due=w.due) if w.start is not None and w.due is not None else None
            found[w.task_id] = Downstream(task_id=w.task_id, kind=w.kind, expected_live=expected)
    return sorted(found.values(), key=lambda d: d.task_id)
