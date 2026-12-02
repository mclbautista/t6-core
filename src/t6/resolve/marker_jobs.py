"""`resolve.markers` jobs in the internal job table: the server's side of the legacy Resolve worker, until the read moves to the agent
(#870) and the worker retires (#861). The stamp it once wrote is the agent's `timeline.stamp` now (#863).

A `/tl` read queues a job with `enqueue_markers` inside its own transaction (#751): a read of a stamped timeline's markers. The Resolve
worker (`t6.resolve.worker`) never opens the database: it claims, extends and finishes jobs through `/v1/resolve/*`, which call `claim`,
`extend`, `report` and `fail` here. A job is never run again: it ends done with the markers as its result, or dead with a reason, so
`queue failed` lists it and `queue dismiss` clears it (#414). A read changes no Timeline row.
"""
from __future__ import annotations

import secrets
import sqlite3
from typing import Any, cast

from t6.domain.events import JsonValue
from t6.registry.sqlite import SqliteProjectRegistry
from t6.server.queue import Claim
from t6.worker.internal_queue import InternalJobQueue, JobRecord

QUEUE = 'resolve'
KIND_MARKERS = 'resolve.markers'
IDENTITY = 'resolve'
LEASE_SECONDS = 300


class NotFound(LookupError):
    """The job does not exist on the resolve queue."""


class Forbidden(PermissionError):
    """Only the Resolve worker may act on these jobs."""


class Invalid(ValueError):
    """A report that does not match the job."""


class ClaimLost(RuntimeError):
    """The caller's lease on the job is gone: expired, replaced, or never held."""


class ResolveMarkerJobs:
    def __init__(self, registry: SqliteProjectRegistry) -> None:
        self.registry = registry
        self.queue = InternalJobQueue(registry, clock=registry._clock, max_attempts=1)  # one try: an expired lease buries the job

    def enqueue_markers(self, db: sqlite3.Connection, *, project: str, resolve_project: str, stamp: str, read: str) -> int:
        """Queue a read of the markers of the timeline carrying `stamp`, in the caller's transaction `db`; its job id. `read` is
        the `/tl` read the answer belongs to. The job writes nothing to Resolve."""
        payload: dict[str, JsonValue] = {'project': project, 'resolve_project': resolve_project, 'stamp': stamp, 'read': read}
        return self.queue.submit(QUEUE, KIND_MARKERS, secrets.token_urlsafe(24), payload, db=db).job_id

    def claim(self, actor: str) -> Claim | None:
        if actor != IDENTITY:
            raise Forbidden(actor)
        return self.queue.claim(QUEUE, LEASE_SECONDS, (KIND_MARKERS,))

    def _held(self, db: sqlite3.Connection | None, job_id: int, token: object, actor: str) -> JobRecord:
        if actor != IDENTITY:
            raise Forbidden(actor)
        job = self.queue.get(job_id, queue=QUEUE, db=db)
        if job is None or job.kind != KIND_MARKERS:
            raise NotFound(job_id)
        if job.state != 'claimed' or job.lease_token != token or (job.lease_until or 0) <= self.registry._clock():
            raise ClaimLost(job_id)
        return job

    def extend(self, job_id: int, token: object, actor: str) -> None:
        self._held(None, job_id, token, actor)
        if not self.queue.extend(job_id, str(token), LEASE_SECONDS):
            raise ClaimLost(job_id)

    def report(self, job_id: int, token: object, data: object, actor: str) -> None:
        """The worker read the markers: `data` is the timeline as Resolve shows it, with its markers."""
        with self.registry._transaction() as db:
            job = self._held(db, job_id, token, actor)
            if not _markers_shape(data, job):
                raise Invalid()
            self.queue.finish(job_id, {'outcome': 'done', 'result': cast(JsonValue, data)}, state='done', db=db)

    def fail(self, job_id: int, token: object, reason: object, actor: str) -> None:
        """The worker could not read: the job ends dead with the reason, and is never run again."""
        if not isinstance(reason, str) or not reason.strip():
            raise Invalid()
        with self.registry._transaction() as db:
            self._held(db, job_id, token, actor)
            outcome: dict[str, Any] = {'outcome': 'refused', 'rule': 'resolve', 'reason': reason.strip()[:300]}
            self.queue.finish(job_id, outcome, state='dead', db=db)


def _markers_shape(data: object, job: JobRecord) -> bool:
    """A markers report: the timeline's `uuid`, `name` and `stamp` (the job's) and a list of markers with their frame,
    color, name, note, duration and timecode."""
    if not isinstance(data, dict) or set(data) != {'uuid', 'name', 'stamp', 'markers'} or data['stamp'] != job.payload['stamp'] \
            or not isinstance(data['uuid'], str) or not isinstance(data['name'], str) or not isinstance(data['markers'], list):
        return False
    text, number = ('color', 'name', 'note', 'timecode'), ('frame', 'duration')
    return all(isinstance(m, dict) and set(m) == {*text, *number} and all(isinstance(m[k], str) for k in text)
               and all(type(m[k]) is int for k in number) for m in data['markers'])
