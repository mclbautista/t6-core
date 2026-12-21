"""Build `ChangePlan/v1` payloads for tests and the live smoke test. Test support, like `t6.integrations.instagantt.testing`.

`make_plan` returns the plan as plain JSON values with a valid digest, the shape `apply` takes. It builds edits
exactly as given (it is not the planner): use it to script a worker, not to check the planner.
"""

from __future__ import annotations

from typing import Any

from t6.integrations.instagantt.live import ApplyResult, DatePair, TargetScope, WatchedKind
from t6.integrations.instagantt.schedule_sync.plan import (
    Addition,
    BaselineRef,
    ChangePlan,
    Conflict,
    Downstream,
    Edit,
    ExpectedAbsence,
    Held,
    LiveRef,
    Noop,
    Placement,
    PreviewCoverage,
    Provenance,
    References,
    SourceRef,
    compute_digest,
)


def pair(start: str, due: str) -> DatePair:
    return DatePair(start=start, due=due)


def describe_results(results: list[ApplyResult]) -> str:
    """Status, reason and watched effects of every outcome, for a smoke failure message (no page text, no secrets)."""
    return "; ".join(
        f"{o.operation_id}: status={o.status} reason={o.reason} "
        f"watched_effects={[e.model_dump(mode='json') for e in o.watched_effects]}"
        for result in results
        for o in result.outcomes
    )


def prov(key: str) -> Provenance:
    return Provenance(candidate_key=key, group_key="g", anchor="a", range="r")


def edit(task: str, expected: tuple[str, str], proposed: tuple[str, str], downstream: list[Downstream] | None = None) -> Edit:
    return Edit(
        operation_id=f"edit-{task}",
        target_task_id=task,
        title=f"Title of {task}",
        expected_live=pair(*expected),
        proposed=pair(*proposed),
        downstream_scope=downstream or [],
        provenance=prov(task),
        explanation="test",
    )


def down(task: str, kind: WatchedKind = "dependency", expected: tuple[str, str] | None = None) -> Downstream:
    return Downstream(task_id=task, kind=kind, expected_live=pair(*expected) if expected else None)


def addition(
    title: str = "New thing",
    proposed: tuple[str, str] = ("2026-04-01", "2026-04-02"),
    *,
    after: str | None = None,
    operation_id: str = "add-0123456789abcdef",
) -> Addition:
    """An addition at the end of the project, or right after task `after`."""
    return Addition(
        operation_id=operation_id,
        title=title,
        proposed=pair(*proposed),
        expected_absence=ExpectedAbsence(title=title),
        placement=Placement(position="end_of_project") if after is None else Placement(position="after_task", after_task_id=after),
        provenance=prov(operation_id),
        explanation="test",
    )


def make_plan(
    scope: TargetScope,
    edits: list[Edit],
    *,
    additions: list[Addition] | None = None,
    noops: list[Noop] | None = None,
    conflicts: list[Conflict] | None = None,
    held: list[Held] | None = None,
    plan_version: int = 1,
) -> dict[str, Any]:
    additions, noops, conflicts, held = additions or [], noops or [], conflicts or [], held or []
    fields: dict[str, Any] = {
        "plan_id": "plan-0123456789abcdef",
        "plan_version": plan_version,
        "scope": scope,
        "references": References(
            source=SourceRef(document_id="doc", tab_id="tab"),
            live=LiveRef(read_revision="rev-1", view="gantt"),
            baseline=BaselineRef(entries=0, digest="0" * 64),
        ),
        "preview": PreviewCoverage(
            source_coverage="complete",
            live_coverage="complete",
            live_rows_rendered=8,
            live_rows_expected=8,
            candidates=len(edits),
            accept_tentative=False,
            counts={"edits": len(edits), "additions": len(additions), "noops": len(noops), "conflicts": len(conflicts), "held": len(held)},
        ),
        "edits": edits,
        "additions": additions,
        "noops": noops,
        "conflicts": conflicts,
        "held": held,
    }
    draft = ChangePlan.model_construct(plan_digest="0" * 64, **fields)
    payload = draft.model_dump(mode="json")
    payload["plan_digest"] = compute_digest(draft)
    ChangePlan.model_validate(payload)  # the helper itself must build a valid plan
    return payload
