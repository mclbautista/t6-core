"""The worker's local, durable record of confirmed outcomes, and its one-writer-per-project lock.

One append-only JSON-lines file per project, `<directory>/<project_id>.jsonl`. A line is written only after the
worker read an outcome back and confirmed it (`verified` or `skipped_already_correct`). A blocked, failed or
uncertain outcome is never checkpointed: it is in the `ApplyResult`, and the reconcile stage (#824) decides it
from a fresh read. A line is fsynced before `record` returns.

Line format (`ApplyCheckpoint/v1`, sorted keys, no credentials, no locators, no page text)::

    {"schema_version": "ApplyCheckpoint/v1", "kind": "outcome", "run_id": ..., "plan_id": ..., "plan_version": ...,
     "plan_digest": ..., "approval_ref": ..., "operation_id": ..., "stage": "edits", "status": "verified",
     "target_id": ..., "accepted": {"start": ..., "due": ...}, "read_revision": ..., "recorded_at": ...}

An `attempt` line (`kind: "attempt"`, stage-tagged and generic) is written BEFORE the first page step of an
operation, with the intended values: `stage`, `operation_id`, `run_id`, `plan_id`, `plan_version`, `plan_digest`,
`target_task_id` (null for a creation), `title` (for a creation), `expected_live` (null for a creation),
`proposed`, `recorded_at`. The edits stage writes one per edit; the additions stage (#823) writes one per creation
(`stage: "additions"`, `target_task_id` and `expected_live` null, `title` set) before it submits. An attempt with no
later outcome line for the same `operation_id` means the operation may or may not have landed (`unresolved_attempts`):
the additions stage never submits it again and #824 reconciles from it. A creation's attempt also carries
`after_task_id` (the planned placement) and `known_task_ids` (every task on the page when the attempt was written):
reconcile proves a created task only among tasks not in that list. A created task's ID is only in the outcome line
(`target_id`). Readers skip kinds they do not know.

A `resolution` line (`kind: "resolution"`, `status: "not_landed"`) closes an open attempt that reconcile (#824) proved
did not land; it is not an outcome and `confirmed` never counts it. A reconcile that proves an operation landed writes
an ordinary `outcome` line (`resolved_by` names the reconcile run; `run_id` and `plan_digest` stay those of the attempt).

A crash can leave a torn last line (no trailing newline). Readers ignore it and report it (`torn_tail`,
`damaged_lines`) so reconcile can see it; the next `record` starts on a fresh line. An unparseable line
anywhere is skipped and listed by `damaged_lines`, never silently trusted.

The lock is `flock` on `<directory>/<project_id>.lock`, non-blocking. It is held for a whole apply and is
released by the OS if the process dies, so a crash never leaves a project locked.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from t6.integrations.instagantt.clock import Clock, now
from t6.integrations.instagantt.live import DatePair, Digest, Outcome, Stage

SCHEMA_VERSION: Final = "ApplyCheckpoint/v1"
_PROJECT_FILE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


class WriterBusy(Exception):
    """Another apply holds this project's writer lock. Nothing was attempted."""


@dataclass(frozen=True)
class PlanIdentity:
    """Which plan a line belongs to. The three fields map one to one onto `ApplyResult`."""

    plan_id: str
    plan_version: int
    plan_digest: str


class Checkpoint(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["ApplyCheckpoint/v1"] = SCHEMA_VERSION
    kind: Literal["outcome"] = "outcome"
    run_id: str = Field(min_length=1)
    plan_id: str = Field(min_length=1)
    plan_version: int = Field(ge=1)
    plan_digest: Digest
    approval_ref: str = Field(min_length=1)
    operation_id: str = Field(min_length=1)
    stage: Stage
    status: Literal["verified", "skipped_already_correct"]
    target_id: str = Field(min_length=1)
    accepted: DatePair
    read_revision: str = Field(min_length=1)
    recorded_at: AwareDatetime
    # The reconcile run that proved it, when it was not the apply run itself. Forward-only format: an older reader
    # forbids the extra field (`extra="forbid"`), so it lists a line that has it as damaged.
    resolved_by: str | None = None


class Attempt(BaseModel):
    """The intent of one operation, written before its first page step."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["ApplyCheckpoint/v1"] = SCHEMA_VERSION
    kind: Literal["attempt"] = "attempt"
    run_id: str = Field(min_length=1)
    plan_id: str = Field(min_length=1)
    plan_version: int = Field(ge=1)
    plan_digest: Digest
    operation_id: str = Field(min_length=1)
    stage: Stage
    target_task_id: str | None = None
    title: str | None = None
    expected_live: DatePair | None = None
    proposed: DatePair
    after_task_id: str | None = None  # creations: the planned placement (None: end of project, or not recorded)
    known_task_ids: list[str] | None = None  # creations: the task IDs on the page before the attempt (None: not recorded)
    recorded_at: AwareDatetime

    @property
    def identity(self) -> PlanIdentity:
        return PlanIdentity(self.plan_id, self.plan_version, self.plan_digest)


class Resolution(BaseModel):
    """An open attempt that reconcile proved did not land. Closes the attempt; it is not an outcome."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["ApplyCheckpoint/v1"] = SCHEMA_VERSION
    kind: Literal["resolution"] = "resolution"
    status: Literal["not_landed"] = "not_landed"
    run_id: str = Field(min_length=1)  # the run of the attempt it closes
    plan_id: str = Field(min_length=1)
    plan_version: int = Field(ge=1)
    plan_digest: Digest
    operation_id: str = Field(min_length=1)
    stage: Stage
    resolved_by: str = Field(min_length=1)
    recorded_at: AwareDatetime


class CheckpointStore:
    """One store directory per worker host: the writer lock is a file lock on this host's directory, so two hosts
    (or two directories) do not exclude each other."""

    def __init__(self, directory: Path, *, clock: Clock = now) -> None:
        self._dir = Path(directory)
        self._clock = clock

    def record(
        self,
        *,
        run_id: str,
        plan: PlanIdentity,
        approval_ref: str,
        project_id: str,
        outcome: Outcome,
        resolved_by: str | None = None,
    ) -> Checkpoint:
        """Append one confirmed outcome and fsync. Raises ValueError for any other status, OSError if the write fails."""
        status = outcome.status
        if status != "verified" and status != "skipped_already_correct":
            raise ValueError(f"only a confirmed outcome is checkpointed, not {status}")
        assert outcome.target_id is not None and outcome.accepted is not None and outcome.read_back_evidence is not None
        checkpoint = Checkpoint(
            run_id=run_id,
            plan_id=plan.plan_id,
            plan_version=plan.plan_version,
            plan_digest=plan.plan_digest,
            approval_ref=approval_ref,
            operation_id=outcome.operation_id,
            stage=outcome.stage,
            status=status,
            target_id=outcome.target_id,
            accepted=outcome.accepted,
            read_revision=outcome.read_back_evidence.read_revision,
            recorded_at=self._clock(),
            resolved_by=resolved_by,
        )
        self._append(project_id, checkpoint.model_dump(mode="json"))
        return checkpoint

    def record_resolution(self, *, project_id: str, attempt: Attempt, resolved_by: str) -> Resolution:
        """Close an open attempt as not landed and fsync. OSError if it cannot be written."""
        resolution = Resolution(
            run_id=attempt.run_id,
            plan_id=attempt.plan_id,
            plan_version=attempt.plan_version,
            plan_digest=attempt.plan_digest,
            operation_id=attempt.operation_id,
            stage=attempt.stage,
            resolved_by=resolved_by,
            recorded_at=self._clock(),
        )
        self._append(project_id, resolution.model_dump(mode="json"))
        return resolution

    def record_attempt(
        self,
        *,
        project_id: str,
        run_id: str,
        plan: PlanIdentity,
        operation_id: str,
        stage: Stage,
        proposed: DatePair,
        target_task_id: str | None = None,
        title: str | None = None,
        expected_live: DatePair | None = None,
        after_task_id: str | None = None,
        known_task_ids: list[str] | None = None,
    ) -> Attempt:
        """Append the intent of an operation and fsync, before its first page step. OSError if it cannot be written."""
        attempt = Attempt(
            run_id=run_id,
            plan_id=plan.plan_id,
            plan_version=plan.plan_version,
            plan_digest=plan.plan_digest,
            operation_id=operation_id,
            stage=stage,
            target_task_id=target_task_id,
            title=title,
            expected_live=expected_live,
            proposed=proposed,
            after_task_id=after_task_id,
            known_task_ids=known_task_ids,
            recorded_at=self._clock(),
        )
        self._append(project_id, attempt.model_dump(mode="json"))
        return attempt

    def read(self, project_id: str) -> list[Checkpoint]:
        """Every outcome checkpoint of the project, oldest first. Other kinds, a torn tail and damaged lines are skipped
        (see `damaged_lines`)."""
        return [Checkpoint.model_validate(d) for d in self._scan(project_id)[0] if d.get("kind", "outcome") == "outcome"]

    def attempts(self, project_id: str) -> list[Attempt]:
        return [Attempt.model_validate(d) for d in self._scan(project_id)[0] if d.get("kind") == "attempt"]

    def unresolved_attempts(self, project_id: str) -> list[Attempt]:
        """Attempts whose operation has no outcome or resolution line after them, oldest first.

        An operation is open from its `attempt` line until a later `outcome` line or a `resolution` line (reconcile
        proved it did not land) for the same operation ID. Open means
        the page may or may not have been changed: the additions stage never submits that operation again (#823) and
        reconcile (#824) decides it from a fresh read. A torn or damaged line cannot be attributed to an operation and
        is not counted here: check `damaged_lines` and `torn_tail` as well.
        """
        open_by_op: dict[str, Attempt] = {}
        for data in self._scan(project_id)[0]:
            kind = data.get("kind", "outcome")
            if kind == "attempt":
                attempt = Attempt.model_validate(data)
                open_by_op[attempt.operation_id] = attempt
            elif kind in ("outcome", "resolution"):
                open_by_op.pop(data["operation_id"], None)
        return list(open_by_op.values())

    def verified_outcome(self, project_id: str, operation_id: str) -> Checkpoint | None:
        """The latest confirmed outcome of this operation, if no attempt or resolution came after it. A new attempt
        means the operation was tried again, so an older confirmation no longer stands for it."""
        found: Checkpoint | None = None
        for data in self._scan(project_id)[0]:
            if data.get("operation_id") != operation_id:
                continue
            kind = data.get("kind", "outcome")
            if kind == "outcome":
                found = Checkpoint.model_validate(data)
            elif kind in ("attempt", "resolution"):
                found = None
        return found

    def confirmed(self, project_id: str, plan_digest: str) -> list[Checkpoint]:
        return [c for c in self.read(project_id) if c.plan_digest == plan_digest]

    def damaged_lines(self, project_id: str) -> list[int]:
        """1-based numbers of lines that could not be read, a torn tail included."""
        return self._scan(project_id)[1]

    def torn_tail(self, project_id: str) -> bool:
        """The file ends in a line with no newline: a write was cut off, so the last operation's record may be missing."""
        return self._scan(project_id)[2]

    @contextmanager
    def writer(self, project_id: str) -> Iterator[None]:
        """Hold the project's writer lock, or raise `WriterBusy`."""
        self._dir.mkdir(parents=True, exist_ok=True)
        fd = os.open(self._path(project_id, ".lock"), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise WriterBusy(f"another apply is writing project {project_id}") from exc
            yield
        finally:
            os.close(fd)  # closing the descriptor releases the lock

    def _append(self, project_id: str, data: dict[str, Any]) -> None:
        line = (json.dumps(data, sort_keys=True, separators=(",", ":")) + "\n").encode()
        self._dir.mkdir(parents=True, exist_ok=True)
        path = self._path(project_id, ".jsonl")
        if self.torn_tail(project_id):
            line = b"\n" + line  # never glue a record onto a cut-off one
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            view = memoryview(line)
            while view:  # os.write may write less than asked
                view = view[os.write(fd, view) :]
            os.fsync(fd)
        finally:
            os.close(fd)

    def _scan(self, project_id: str) -> tuple[list[dict[str, Any]], list[int], bool]:
        path = self._path(project_id, ".jsonl")
        if not path.exists():
            return [], [], False
        raw = path.read_bytes()
        torn = bool(raw) and not raw.endswith(b"\n")
        lines = raw.decode("utf-8", errors="replace").split("\n")
        if not torn:
            lines = lines[:-1]  # the empty piece after the last newline
        records: list[dict[str, Any]] = []
        damaged: list[int] = []
        for number, line in enumerate(lines, start=1):
            if not line.strip():
                continue
            try:
                data = json.loads(line)
                if not isinstance(data, dict):
                    raise ValueError
                kind = data.get("kind", "outcome")
                if kind == "attempt":
                    Attempt.model_validate(data)
                elif kind == "resolution":
                    Resolution.model_validate(data)
                elif kind == "outcome":
                    Checkpoint.model_validate(data)
            except ValueError:  # JSONDecodeError and pydantic's ValidationError
                damaged.append(number)
                continue
            if torn and number == len(lines):
                damaged.append(number)  # parses, but the newline never arrived: not a confirmed write
                continue
            records.append(data)
        return records, damaged, torn

    def _path(self, project_id: str, suffix: str) -> Path:
        if not _PROJECT_FILE.match(project_id):
            raise ValueError("a project ID used as a file name must be 1-64 letters, digits, '-' or '_'")
        return self._dir / f"{project_id}{suffix}"
