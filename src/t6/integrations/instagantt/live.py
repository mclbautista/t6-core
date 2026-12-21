"""Live Instagantt contracts: LiveScheduleSnapshot/v1, ApplyResult/v1 and the ScheduleWorker interface.

Pure code. The browser adapter (read and apply) sits behind `ScheduleWorker`; callers see only these
models. Nothing here opens a browser, a network connection or a model, and the CSV export reader in
`t6.integrations.instagantt.reader` is separate and unchanged. `parse_live_snapshot` and `parse_apply_result` validate
a payload the way the planner should.

Rules the models enforce:

- Dates are inclusive, date-only ISO strings. A datetime string is rejected.
- A task is keyed by Instagantt's own `task_id`. An empty ID, an all-digit ID or `row-5` style ID is a
  row number, not an ID, and is rejected.
- An unscheduled task says `unscheduled: true` and has both dates null. It never equals a dated task.
- A snapshot with `coverage.status == "partial"` is valid as a response but `usable_for_apply` is false.
- No free-text command field exists in either contract.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from datetime import date
from typing import Annotated, Any, Final, Literal, Protocol

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    TypeAdapter,
    field_validator,
    model_validator,
)

SNAPSHOT_SCHEMA_VERSION: Final = "LiveScheduleSnapshot/v1"
APPLY_SCHEMA_VERSION: Final = "ApplyResult/v1"

IsoDate = Annotated[str, StringConstraints(pattern=r"^\d{4}-\d{2}-\d{2}$")]
Digest = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
CoverageStatus = Literal["complete", "partial"]
WatchedKind = Literal["dependency", "rollup"]
Stage = Literal["edits", "additions"]
StageStatus = Literal["complete", "incomplete", "not_attempted"]
OutcomeStatus = Literal["verified", "skipped_already_correct", "blocked", "failed", "not_attempted", "uncertain"]
OutcomeReason = Literal[
    "stale_expectation",
    "incomplete_coverage",
    "approval_invalid",
    "wrong_account",
    "wrong_project",
    "auth_expired",
    "unexpected_cascade",
    "verification_failed",
    "not_in_sync",
    "uncertain_save",
    "disconnected",
    "gate_not_met",
    "expected_absence_failed",
    "target_not_unique",
    "checkpoint_failed",
    "unsupported_placement",
]
RefusalCode = Literal["wrong_account", "wrong_project", "auth_expired", "grid_incomplete", "stale_target"]

_ROW_NUMBER = re.compile(r"^(\d+|row[-_ #:]*\d+)$", re.IGNORECASE)
_DONE: Final = ("verified", "skipped_already_correct")


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


def check_id(value: str) -> str:
    if not value.strip() or value != value.strip():
        raise ValueError("an ID must be a non-empty string without surrounding spaces")
    if _ROW_NUMBER.match(value):
        raise ValueError(f"{value!r} looks like a row number; a row number is never an ID")
    return value


def same_title(a: str, b: str) -> bool:
    """Two titles are the same task name when they differ only in case and spacing."""
    return " ".join(a.split()).casefold() == " ".join(b.split()).casefold()


def _check_date(value: str | None) -> str | None:
    if value is not None:
        date.fromisoformat(value)  # rejects 2026-02-30; the pattern already rejects datetimes
    return value


# `account` is a caller label kept for compatibility. The Aside driver does not check it and never produces
# `wrong_account`: Instagantt shows no account. Identity is the configured Aside profile; the workbook and the
# project ID are checked on the page. (A comment, not the docstring: the docstring is in the committed JSON schema.)
class TargetScope(_Model):
    """The account, workbook and project a read or apply is for. Opaque strings the caller chose."""

    account: str = Field(min_length=1)
    workbook: str = Field(min_length=1)
    project_id: str = Field(min_length=1)


class ReadEvidence(_Model):
    """What was read and when. `source` names the surface (for example `gantt-grid`), not a locator."""

    source: str = Field(min_length=1)
    read_at: AwareDatetime
    detail: str | None = None


class Coverage(_Model):
    """Rows rendered against rows expected. Complete exactly when every expected row was seen once."""

    status: CoverageStatus
    rows_rendered: int = Field(ge=0)
    rows_expected: int = Field(ge=0)

    @model_validator(mode="after")
    def _complete_means_all_rows(self) -> Coverage:
        if self.status == "complete" and self.rows_rendered != self.rows_expected:
            raise ValueError("complete coverage needs rows_rendered == rows_expected")
        return self


class Task(_Model):
    task_id: str = Field(min_length=1)
    title: str = Field(min_length=1)
    start: IsoDate | None = None
    due: IsoDate | None = None
    unscheduled: bool = False

    _id = field_validator("task_id")(check_id)
    _dates = field_validator("start", "due")(_check_date)

    @model_validator(mode="after")
    def _dates_match_state(self) -> Task:
        if self.unscheduled:
            if self.start is not None or self.due is not None:
                raise ValueError("an unscheduled task has no start or due")
        else:
            if self.start is None or self.due is None:
                raise ValueError("a task needs both start and due, or unscheduled: true")
            if self.start > self.due:
                raise ValueError("start must not be after due")
        return self

    def date_pair(self) -> DatePair | None:
        """Both dates as a pair, or None for an unscheduled task."""
        if self.start is None or self.due is None:
            return None
        return DatePair(start=self.start, due=self.due)


class Watched(_Model):
    """A dependency or rollup relation needed to judge an authorized change.

    `task_id` is the subject whose start/due are shown; `related_task_id` is what it depends on (dependency: the
    predecessor; rollup: the child). A subject moves when its related task moves.
    """

    task_id: str = Field(min_length=1)
    kind: WatchedKind
    related_task_id: str = Field(min_length=1)
    start: IsoDate | None = None
    due: IsoDate | None = None

    _ids = field_validator("task_id", "related_task_id")(check_id)
    _dates = field_validator("start", "due")(_check_date)

    @model_validator(mode="after")
    def _ordered(self) -> Watched:
        if (self.start is None) != (self.due is None):
            raise ValueError("start and due are both set or both null")
        if self.start is not None and self.due is not None and self.start > self.due:
            raise ValueError("start must not be after due")
        return self


class LiveScheduleSnapshot(_Model):
    """Response of `read`. Task state is accepted only when `usable_for_apply`."""

    schema_version: Literal["LiveScheduleSnapshot/v1"] = SNAPSHOT_SCHEMA_VERSION
    scope: TargetScope
    read_revision: str = Field(min_length=1)
    evidence: ReadEvidence
    view: str = Field(min_length=1)
    coverage: Coverage
    tasks: list[Task] = Field(default_factory=list)
    watched: list[Watched] = Field(default_factory=list)

    @model_validator(mode="after")
    def _unique_tasks(self) -> LiveScheduleSnapshot:
        ids = [t.task_id for t in self.tasks]
        if len(set(ids)) != len(ids):
            raise ValueError("task IDs must be unique within a snapshot")
        if self.coverage.status == "complete" and len(ids) != self.coverage.rows_rendered:
            raise ValueError("complete coverage needs one task per rendered row")
        return self

    @property
    def usable_for_apply(self) -> bool:
        """False for a partial read: its tasks must not be treated as accepted live state."""
        return self.coverage.status == "complete"


class DatePair(_Model):
    start: IsoDate
    due: IsoDate

    _dates = field_validator("start", "due")(_check_date)

    @model_validator(mode="after")
    def _ordered(self) -> DatePair:
        if self.start > self.due:
            raise ValueError("start must not be after due")
        return self


class WatchedEffect(_Model):
    """A dependency or rollup task seen after a write. `within_scope` is whether the plan authorized it.

    `task_id` is the subject whose start/due are shown; `related_task_id` is what it depends on, as in `Watched`.
    `start` and `due` are its dates after the write; `before_start` and `before_due` are its dates on the read taken
    before the write, so a consumer sees what the cascade did. Both pairs are null for an unscheduled task.
    """

    task_id: str = Field(min_length=1)
    kind: WatchedKind
    related_task_id: str = Field(min_length=1)
    before_start: IsoDate | None = None
    before_due: IsoDate | None = None
    start: IsoDate | None = None
    due: IsoDate | None = None
    within_scope: bool

    _ids = field_validator("task_id", "related_task_id")(check_id)
    _dates = field_validator("before_start", "before_due", "start", "due")(_check_date)

    @model_validator(mode="after")
    def _ordered(self) -> WatchedEffect:
        for first, second in ((self.before_start, self.before_due), (self.start, self.due)):
            if (first is None) != (second is None):
                raise ValueError("start and due are both set or both null")
            if first is not None and second is not None and first > second:
                raise ValueError("start must not be after due")
        return self


class ReadBackEvidence(_Model):
    """The read that confirmed an outcome. `reloaded` is true when the page was reloaded first."""

    read_revision: str = Field(min_length=1)
    read_at: AwareDatetime
    reloaded: bool = False
    in_sync: bool | None = None


class Outcome(_Model):
    """One result, keyed by the plan's stable operation ID. `reason` is a code, never a command."""

    operation_id: str = Field(min_length=1)
    stage: Stage
    status: OutcomeStatus
    target_id: str | None = None
    accepted: DatePair | None = None
    watched_effects: list[WatchedEffect] = Field(default_factory=list)
    read_back_evidence: ReadBackEvidence | None = None
    reason: OutcomeReason | None = None

    @field_validator("target_id")
    @classmethod
    def _target_is_an_id(cls, value: str | None) -> str | None:
        return None if value is None else check_id(value)

    @model_validator(mode="after")
    def _status_needs(self) -> Outcome:
        if self.status in _DONE:
            if self.target_id is None or self.accepted is None or self.read_back_evidence is None:
                raise ValueError(f"{self.status} needs target_id, accepted and read_back_evidence")
        elif self.accepted is not None:
            raise ValueError(f"{self.status} must not carry an accepted date pair")
        if self.status in ("blocked", "failed", "uncertain") and self.reason is None:
            raise ValueError(f"{self.status} needs a reason")
        if self.status == "not_attempted" and self.reason not in (None, "gate_not_met"):
            raise ValueError("a not_attempted outcome may carry only gate_not_met")
        if self.status == "skipped_already_correct" and self.stage != "edits":
            raise ValueError("only an edit can be skipped as already correct")
        return self


class StageResult(_Model):
    stage: Stage
    status: StageStatus


class ApplyResult(_Model):
    """Response of `apply`. Partial results are explicit: each outcome carries its own status."""

    schema_version: Literal["ApplyResult/v1"] = APPLY_SCHEMA_VERSION
    plan_id: str = Field(min_length=1)
    plan_version: int = Field(ge=1)
    scope: TargetScope
    plan_digest: Digest
    approval_ref: str = Field(min_length=1)
    run_id: str = Field(min_length=1)
    stages: list[StageResult]
    outcomes: list[Outcome] = Field(default_factory=list)

    @model_validator(mode="after")
    def _consistent(self) -> ApplyResult:
        ops = [o.operation_id for o in self.outcomes]
        if len(set(ops)) != len(ops):
            raise ValueError("operation IDs must be unique")
        stages = [s.stage for s in self.stages]
        if len(set(stages)) != len(stages):
            raise ValueError("each stage appears once")
        for stage in self.stages:
            statuses = [o.status for o in self.outcomes if o.stage == stage.stage]
            all_done = all(s in _DONE for s in statuses)
            if stage.status == "complete" and not all_done:
                raise ValueError(f"stage {stage.stage} is complete but has an unverified outcome")
            if stage.status == "not_attempted" and any(s != "not_attempted" for s in statuses):
                raise ValueError(f"stage {stage.stage} is not_attempted but has attempted outcomes")
        if any(o.stage not in stages for o in self.outcomes):
            raise ValueError("an outcome names a stage with no stage status")
        return self


def revision_number(revision: str) -> int:
    """Order revisions. A revision is `<label>-<integer>` (for example `rev-12`); a higher integer is newer.

    Compare numbers, never strings (`rev-10` is newer than `rev-9`). A revision with no trailing integer
    has no order and raises `ValueError`, so a caller cannot silently skip the freshness check.
    """
    match = re.search(r"-(\d+)$", revision)
    if match is None:
        raise ValueError(f"revision {revision!r} has no trailing integer; it cannot be ordered")
    return int(match.group(1))


class WorkerRefusal(Exception):
    """A typed preflight refusal. `read` raises it instead of returning a snapshot."""

    def __init__(self, code: RefusalCode, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code: RefusalCode = code


class WorkerDisconnected(Exception):
    """The worker lost its session. After a submit, the write may or may not have landed."""


PlanPayload = Mapping[str, Any]
"""The approved `ChangePlan/v1` as plain JSON values; parse it with `t6.integrations.instagantt.schedule_sync.plan.parse_change_plan`.

The model cannot be named here: `t6.integrations.instagantt.schedule_sync.plan` imports this module, so importing it back would be a cycle
(import-linter forbids it). Its `plan_id`, `plan_version` and `plan_digest` are the `ApplyResult` fields of the same names.
"""


class ScheduleWorker(Protocol):
    """The service contract. The browser session and credentials stay behind it."""

    def read(self, scope: TargetScope, min_revision: str | None = None) -> LiveScheduleSnapshot:
        """Read the project. With `min_revision`, raise `WorkerRefusal("stale_target")` when the read
        revision is older (see `revision_number`)."""
        ...

    def apply(self, plan: PlanPayload, approval_ref: str) -> ApplyResult:
        """Apply an approved plan. `approval_ref` is the reference from #816; the worker checks it is still valid
        for exactly this plan (digest and target) before anything is written."""
        ...


_SNAPSHOT: TypeAdapter[LiveScheduleSnapshot] = TypeAdapter(LiveScheduleSnapshot)
_APPLY: TypeAdapter[ApplyResult] = TypeAdapter(ApplyResult)


def _load(payload: str | bytes | Mapping[str, Any]) -> Any:
    return json.loads(payload) if isinstance(payload, (str, bytes)) else payload


def parse_live_snapshot(payload: str | bytes | Mapping[str, Any]) -> LiveScheduleSnapshot:
    """Validate a read response. Raises `pydantic.ValidationError`."""
    return _SNAPSHOT.validate_python(_load(payload))


def parse_apply_result(payload: str | bytes | Mapping[str, Any]) -> ApplyResult:
    """Validate an apply response. Raises `pydantic.ValidationError`."""
    return _APPLY.validate_python(_load(payload))


def dump_live_snapshot(snapshot: LiveScheduleSnapshot) -> dict[str, Any]:
    dumped: dict[str, Any] = _SNAPSHOT.dump_python(snapshot, mode="json")
    return dumped


def dump_apply_result(result: ApplyResult) -> dict[str, Any]:
    dumped: dict[str, Any] = _APPLY.dump_python(result, mode="json")
    return dumped


def live_snapshot_json_schema() -> dict[str, Any]:
    return _SNAPSHOT.json_schema()


def apply_result_json_schema() -> dict[str, Any]:
    return _APPLY.json_schema()


__all__ = [
    "ApplyResult",
    "Coverage",
    "CoverageStatus",
    "DatePair",
    "LiveScheduleSnapshot",
    "Outcome",
    "PlanPayload",
    "ReadEvidence",
    "RefusalCode",
    "ScheduleWorker",
    "TargetScope",
    "Task",
    "Watched",
    "WorkerDisconnected",
    "WorkerRefusal",
    "dump_apply_result",
    "dump_live_snapshot",
    "parse_apply_result",
    "parse_live_snapshot",
    "revision_number",
    "same_title",
]
