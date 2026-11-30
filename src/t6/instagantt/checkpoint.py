"""The worker's local, durable record of confirmed outcomes, and its one-writer-per-project lock.

One append-only JSON-lines file per project, `<directory>/<project_id>.jsonl`. A line is written only after the
worker read an outcome back and confirmed it (`verified` or `skipped_already_correct`). A blocked, failed or
uncertain outcome is never checkpointed: it is in the `ApplyResult`, and the reconcile stage (#824) decides it
from a fresh read. A line is fsynced before `record` returns.

Line format (`ApplyCheckpoint/v1`, sorted keys, no credentials, no locators, no page text)::

    {"schema_version": "ApplyCheckpoint/v1", "kind": "outcome", "run_id": ..., "plan_id": ..., "plan_version": ...,
     "plan_digest": ..., "approval_ref": ..., "operation_id": ..., "stage": "edits", "status": "verified",
     "target_id": ..., "accepted": {"start": ..., "due": ...}, "read_revision": ..., "recorded_at": ...}

`kind` is always `outcome` here. The additions stage (#823) adds `kind: "attempt"` lines (written before a
submit, with the intended values) to this same file; readers must skip kinds they do not know. The reconcile
stage (#824) reads both.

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
from datetime import datetime, timezone
from pathlib import Path
from typing import Final, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from t6.instagantt.live import DatePair, Digest, Outcome, Stage

SCHEMA_VERSION: Final = "ApplyCheckpoint/v1"
_PROJECT_FILE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


class WriterBusy(Exception):
    """Another apply holds this project's writer lock. Nothing was attempted."""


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


class CheckpointStore:
    def __init__(self, directory: Path) -> None:
        self._dir = Path(directory)

    def record(self, *, run_id: str, plan_id: str, plan_version: int, plan_digest: str, approval_ref: str, project_id: str, outcome: Outcome) -> Checkpoint:
        """Append one confirmed outcome and fsync. Raises ValueError for any other status, OSError if the write fails."""
        status = outcome.status
        if status != "verified" and status != "skipped_already_correct":
            raise ValueError(f"only a confirmed outcome is checkpointed, not {status}")
        assert outcome.target_id is not None and outcome.accepted is not None and outcome.read_back_evidence is not None
        checkpoint = Checkpoint(
            run_id=run_id,
            plan_id=plan_id,
            plan_version=plan_version,
            plan_digest=plan_digest,
            approval_ref=approval_ref,
            operation_id=outcome.operation_id,
            stage=outcome.stage,
            status=status,
            target_id=outcome.target_id,
            accepted=outcome.accepted,
            read_revision=outcome.read_back_evidence.read_revision,
            recorded_at=datetime.now(timezone.utc),
        )
        line = json.dumps(checkpoint.model_dump(mode="json"), sort_keys=True, separators=(",", ":")) + "\n"
        self._dir.mkdir(parents=True, exist_ok=True)
        fd = os.open(self._path(project_id, ".jsonl"), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, line.encode())
            os.fsync(fd)
        finally:
            os.close(fd)
        return checkpoint

    def read(self, project_id: str) -> list[Checkpoint]:
        """Every outcome checkpoint of the project, oldest first. A line of an unknown `kind` is skipped; a
        corrupt line raises, because a reader must not guess."""
        path = self._path(project_id, ".jsonl")
        if not path.exists():
            return []
        out: list[Checkpoint] = []
        for number, line in enumerate(path.read_text().splitlines(), start=1):
            if not line.strip():
                continue
            try:
                data = json.loads(line)
                if isinstance(data, dict) and data.get("kind", "outcome") != "outcome":
                    continue
                out.append(Checkpoint.model_validate(data))
            except ValueError as exc:  # JSONDecodeError and pydantic's ValidationError
                raise ValueError(f"{path.name} line {number} is not a valid checkpoint") from exc
        return out

    def confirmed(self, project_id: str, plan_digest: str) -> list[Checkpoint]:
        return [c for c in self.read(project_id) if c.plan_digest == plan_digest]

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

    def _path(self, project_id: str, suffix: str) -> Path:
        if not _PROJECT_FILE.match(project_id):
            raise ValueError("a project ID used as a file name must be 1-64 letters, digits, '-' or '_'")
        return self._dir / f"{project_id}{suffix}"
