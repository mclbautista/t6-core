"""ChangePlan/v1: what the planner hands the worker, and nothing else the worker may do.

Rules the models enforce:

- Two operations only: a date edit of an existing task and the addition of a new task. A rename, a delete, a
  dependency or calendar edit and a metadata edit have no field here, and `extra="forbid"` rejects them.
- No locator, credential, command or instruction field exists. The only free text is `explanation`, marked
  non-executable in the JSON Schema (`x-executable: false`); a title is data, one line, and never read as a command.
- Dates are inclusive, date-only ISO strings, passed through unchanged (weekends, month and year rollover).
- A conflict has no winner field. A deletion is never planned: a missing task or cell is not evidence.
- `plan_digest` is sha256 of the sorted-key JSON of the plan without that field; the model recomputes it and
  rejects a plan that does not match. `plan_id` is stable for one source tab and target; `plan_version` is the
  caller's integer counter for that plan_id. These three map one to one onto `ApplyResult`.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from typing import Annotated, Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, TypeAdapter, field_validator, model_validator

from t6.integrations.instagantt.live import DatePair, TargetScope, WatchedKind, check_id

SCHEMA_VERSION: Final = "ChangePlan/v1"

Digest = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
TaskId = Annotated[str, Field(min_length=1)]
# One line, no control characters. Data for the worker to type, never an instruction.
Title = Annotated[str, StringConstraints(min_length=1, max_length=200, pattern=r"^[^\x00-\x1f\x7f]+$")]
Explanation = Annotated[str, Field(min_length=1, max_length=500, json_schema_extra={"x-executable": False})]
HeldReason = Literal[
    "live_incomplete",
    "group_incomplete",
    "tentative",
    "unreviewed_new_task",
    "target_missing",
    "duplicate_target",
    "live_unscheduled",
    "placement_unresolved",
    "title_invalid",
]
ConflictReason = Literal["live_changed_since_baseline", "baseline_missing"]
Position = Literal["end_of_project", "after_task"]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


def canonical_digest(data: Mapping[str, Any]) -> str:
    """sha256 of sorted-key compact JSON, the same encoding as `t6.preview._digest`."""
    encoded = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()
    return hashlib.sha256(encoded).hexdigest()


class SourceRef(_Model):
    """The source snapshot the plan was made from."""

    schema_version: Literal["ScheduleSnapshot/v1"] = "ScheduleSnapshot/v1"
    document_id: str = Field(min_length=1)
    tab_id: str = Field(min_length=1)
    revision: str | None = None


class LiveRef(_Model):
    schema_version: Literal["LiveScheduleSnapshot/v1"] = "LiveScheduleSnapshot/v1"
    read_revision: str = Field(min_length=1)
    view: str = Field(min_length=1)


class BaselineRef(_Model):
    """The last-verified baseline: how many tasks it holds and the digest of its content."""

    entries: int = Field(ge=0)
    digest: Digest


class References(_Model):
    source: SourceRef
    live: LiveRef
    baseline: BaselineRef


class PreviewCoverage(_Model):
    """What the plan saw, so a reviewer can tell a small plan from a plan made on a short read."""

    source_coverage: Literal["complete", "incomplete"]
    live_coverage: Literal["complete", "partial"]
    live_rows_rendered: int = Field(ge=0)
    live_rows_expected: int = Field(ge=0)
    candidates: int = Field(ge=0)
    held_groups: list[str] = Field(default_factory=list)
    incomplete_groups: list[str] = Field(default_factory=list)
    accept_tentative: bool
    counts: dict[Literal["edits", "additions", "noops", "conflicts", "held"], int]


class Provenance(_Model):
    """Where a candidate was read. `candidate_key` is local to the source snapshot; `source_id` is durable."""

    candidate_key: str = Field(min_length=1)
    source_id: str | None = None
    group_key: str = Field(min_length=1)
    anchor: str
    range: str


class Downstream(_Model):
    """A task whose dates may change when the target moves, and what it must look like first.

    `expected_live` is the task's live pair when the plan was made (null when it is unscheduled); the worker blocks
    the edit if the task shows another pair. Scope is by task ID plus that precondition: any date change of an
    in-scope task is accepted, and the worker reports it in `watched_effects` with its before and after values.
    A task outside the scope that moves is an unauthorized cascade.
    """

    task_id: TaskId
    kind: WatchedKind
    expected_live: DatePair | None = None

    _ids = field_validator("task_id")(check_id)


class Placement(_Model):
    """Where a new task goes. Explicit; the worker never infers it."""

    position: Position
    after_task_id: TaskId | None = None

    @model_validator(mode="after")
    def _after_needs_id(self) -> Placement:
        if (self.position == "after_task") != (self.after_task_id is not None):
            raise ValueError("after_task needs after_task_id, and end_of_project must not have one")
        if self.after_task_id is not None:
            check_id(self.after_task_id)
        return self


class ExpectedAbsence(_Model):
    """Before creating, no task with this title may exist at the addition's placement."""

    check: Literal["no_same_title_at_placement"] = "no_same_title_at_placement"
    title: Title


class Edit(_Model):
    operation_id: str = Field(min_length=1)
    target_task_id: TaskId
    title: Title
    expected_live: DatePair
    proposed: DatePair
    downstream_scope: list[Downstream] = Field(default_factory=list)
    provenance: Provenance
    tentative: str | None = None
    explanation: Explanation

    _ids = field_validator("target_task_id")(check_id)


class Addition(_Model):
    operation_id: str = Field(min_length=1)
    title: Title
    proposed: DatePair
    expected_absence: ExpectedAbsence
    placement: Placement
    provenance: Provenance
    tentative: str | None = None
    explanation: Explanation

    @model_validator(mode="after")
    def _absence_names_the_title(self) -> Addition:
        if self.expected_absence.title != self.title:
            raise ValueError("expected_absence must check the title being created")
        return self


class Noop(_Model):
    item_id: str = Field(min_length=1)
    target_task_id: TaskId
    live: DatePair
    provenance: Provenance
    tentative: str | None = None
    explanation: Explanation

    _ids = field_validator("target_task_id")(check_id)


class Conflict(_Model):
    """Source and live disagree and live is not what was last verified. There is no winner field."""

    item_id: str = Field(min_length=1)
    target_task_id: TaskId
    reason: ConflictReason
    live: DatePair
    baseline: DatePair | None = None
    proposed: DatePair
    provenance: Provenance
    tentative: str | None = None
    explanation: Explanation

    _ids = field_validator("target_task_id")(check_id)


class Held(_Model):
    """A candidate the plan does not act on. It becomes an operation only in a later, reviewed plan."""

    item_id: str = Field(min_length=1)
    reason: HeldReason
    # Not `Title`: a held candidate may carry a title that is too long or multi-line, which is why it is held.
    title: str
    proposed: DatePair
    target_task_id: TaskId | None = None
    provenance: Provenance
    tentative: str | None = None
    explanation: Explanation


class ChangePlan(_Model):
    schema_version: Literal["ChangePlan/v1"] = SCHEMA_VERSION
    plan_id: str = Field(min_length=1)
    plan_version: int = Field(ge=1)
    plan_digest: Digest
    scope: TargetScope
    references: References
    preview: PreviewCoverage
    edits: list[Edit] = Field(default_factory=list)
    additions: list[Addition] = Field(default_factory=list)
    noops: list[Noop] = Field(default_factory=list)
    conflicts: list[Conflict] = Field(default_factory=list)
    held: list[Held] = Field(default_factory=list)

    @model_validator(mode="after")
    def _consistent(self) -> ChangePlan:
        ops = [e.operation_id for e in self.edits] + [a.operation_id for a in self.additions]
        items = [n.item_id for n in self.noops] + [c.item_id for c in self.conflicts] + [h.item_id for h in self.held]
        if len(set(ops)) != len(ops) or len(set(items)) != len(items):
            raise ValueError("operation and item IDs must be unique")
        targets = [e.target_task_id for e in self.edits] + [n.target_task_id for n in self.noops]
        targets += [c.target_task_id for c in self.conflicts]
        if len(set(targets)) != len(targets):
            raise ValueError("one task may appear in only one of edits, noops and conflicts")
        counts = {
            "edits": len(self.edits),
            "additions": len(self.additions),
            "noops": len(self.noops),
            "conflicts": len(self.conflicts),
            "held": len(self.held),
        }
        if self.preview.counts != counts:
            raise ValueError("preview counts do not match the plan")
        if self.plan_digest != compute_digest(self):
            raise ValueError("plan_digest does not match the plan content")
        return self


def compute_digest(plan: ChangePlan) -> str:
    """The digest of a plan's content: every field except `plan_digest`."""
    return canonical_digest(plan.model_dump(mode="json", exclude={"plan_digest"}))


_PLAN: TypeAdapter[ChangePlan] = TypeAdapter(ChangePlan)


def _load(payload: str | bytes | Mapping[str, Any]) -> Any:
    return json.loads(payload) if isinstance(payload, (str, bytes)) else payload


def parse_change_plan(payload: str | bytes | Mapping[str, Any]) -> ChangePlan:
    """Validate a plan payload, digest included. Raises `pydantic.ValidationError`."""
    return _PLAN.validate_python(_load(payload))


def dump_change_plan(plan: ChangePlan) -> dict[str, Any]:
    dumped: dict[str, Any] = _PLAN.dump_python(plan, mode="json")
    return dumped


def change_plan_json_schema() -> dict[str, Any]:
    return _PLAN.json_schema()
