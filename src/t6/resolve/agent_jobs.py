"""The Resolve agent protocol, API side (#786, spec #771, ADR 0002 rule 10 amendment).

Every fleet Mac with Resolve Studio runs an agent with its own service identity `resolve-agent:<host>`. The agent pulls
jobs for its own host from `/v1/agent/*`; nothing reaches into the Mac. A job is `resolve.plan` (read Resolve, report its
state) or `resolve.apply` (write, after a person's confirm), on the queue of one host: plan and apply run on the same host.

- Lease: one write job per Resolve project across all hosts, in `resolve_agent_leases`. Taken when an apply job is claimed.
  A project leased by another host is refused with `project_open_elsewhere`, a project already being written on this host
  with `project_busy`. A lease ends with its job, or when it runs out (the agent stopped).
- Fingerprint: the plan report's state is hashed. An apply job carries that hash; the agent re-reads Resolve and sends the
  state to `begin` before it writes; a state with another hash ends the job with `state_changed`, and nothing is written.
- Final: a job never runs again. A failure ends it `dead` (`queue failed` lists it, `queue dismiss` clears it); a retry is
  a new call with a new key. The same key returns the same job.
- Every finished job records the host, the agent's Resolve version and, for an apply, the restore point.

The verbs that build plans and ask the person to confirm are later tickets; they call `enqueue_plan` and `enqueue_apply`.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Any

from t6.domain.events import JsonValue
from t6.person import agent_host
from t6.registry.sqlite import SqliteProjectRegistry
from t6.server.queue import Claim
from t6.worker.internal_queue import InternalJobQueue, JobRecord
from t6.vfxprep import VfxprepReads

PLAN = 'resolve.plan'
APPLY = 'resolve.apply'
LEASE_SECONDS = 300
OPERATIONS = frozenset({'marker.add', 'timeline.create', 'timeline.place', 'timeline.rename'})  # the writes a plan may ask an agent for (ADR 0002 rule 10)


class NotFound(LookupError):
    """The job does not exist on the agent's queue."""


class Forbidden(PermissionError):
    """Only a Resolve agent identity may act here, and only on its own host's jobs."""


class Invalid(ValueError):
    """A call that does not match the job."""


class ClaimLost(RuntimeError):
    """The caller's lease on the job is gone: expired, replaced, or never held."""


class Refusal(Exception):
    """A request the protocol refuses, with the rule (`project_open_elsewhere`, `state_changed`, ...) and a reason."""
    def __init__(self, rule: str, reason: str) -> None:
        super().__init__(reason)
        self.rule, self.reason = rule, reason


def queue_name(host: str) -> str:
    return f'resolve-agent:{host}'


def fingerprint(state: object) -> str:
    """The hash of a reported Resolve state: the same state always gives the same hash, whatever its key order."""
    return hashlib.sha256(json.dumps(state, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


class ResolveAgentJobs:
    def __init__(self, registry: SqliteProjectRegistry) -> None:
        self.registry = registry
        self.queue = InternalJobQueue(registry, clock=registry._clock, max_attempts=1)  # one try: an expired lease buries the job

    # -- t6-core side: the verbs call these after the person's confirm ---------------------------------------------------------

    def enqueue_plan(self, db: sqlite3.Connection, *, package: str, host: str, resolve_project: str, read: dict[str, JsonValue], key: str) -> tuple[int, bool]:
        """Queue a read of Resolve on `host` in the caller's transaction: (job id, whether it is new). The same `key` is the same job."""
        self._target(db, package, host, resolve_project)
        payload: dict[str, JsonValue] = {'package': package, 'host': host, 'resolve_project': resolve_project, 'read': read}
        submitted = self.queue.submit(queue_name(host), PLAN, f'{package}:{key}', payload, db=db)
        return submitted.job_id, submitted.created

    def enqueue_apply(self, db: sqlite3.Connection, *, plan_job: int, operations: list[dict[str, JsonValue]], key: str) -> tuple[int, bool]:
        """Queue the writes planned against a finished plan job's state: same host, same Resolve project, bound to that state's fingerprint."""
        plan = self.queue.get(plan_job, kind=PLAN, db=db)
        reported = self.result(db, plan_job)
        done = reported.get('result') if reported and reported.get('outcome') == 'done' else None
        if plan is None or not isinstance(done, dict) or not isinstance(done.get('fingerprint'), str):
            raise Refusal('plan', 'The plan job has not reported a state')
        fingerprint_ = done['fingerprint']
        if not operations or not all(isinstance(o, dict) and isinstance(o.get('op'), str) and o['op'] for o in operations):
            raise Refusal('operations', 'An apply needs at least one operation, each with a name')
        if unknown := sorted({str(o['op']) for o in operations} - OPERATIONS):
            raise Refusal('operation', f'Not a registered operation: {", ".join(unknown)}')
        host, package, project = (str(plan.payload[k]) for k in ('host', 'package', 'resolve_project'))
        self._target(db, package, host, project)
        payload: dict[str, JsonValue] = {'package': package, 'host': host, 'resolve_project': project, 'plan_job': plan_job,
                                         'fingerprint': fingerprint_, 'operations': list(operations)}
        submitted = self.queue.submit(queue_name(host), APPLY, f'{package}:{key}', payload, db=db)
        return submitted.job_id, submitted.created

    def _target(self, db: sqlite3.Connection, package: str, host: str, resolve_project: str) -> None:
        if not VfxprepReads._package(db, package):
            raise Refusal('package', 'Not a vfx_prep Package')
        if not resolve_project.strip():
            raise Refusal('resolve_project', 'The Resolve project is required')
        if agent_host(f'resolve-agent:{host}') != host:
            raise Refusal('host', 'Not a valid agent host name')
        held = self._lease(db, resolve_project)
        if held and held['host'] != host:
            raise Refusal('project_open_elsewhere', f"The Resolve project is being written from {held['host']}")

    def result(self, db: sqlite3.Connection | None, job_id: int) -> dict[str, Any] | None:
        """What the agent reported for a finished job: `{'outcome': 'done'|'refused', ...}` with host, Resolve version and restore point, or None."""
        job = self.queue.get(job_id, db=db)
        value = job.result.get('value') if job and isinstance(job.result, dict) else None
        return value if isinstance(value, dict) else None

    # -- the agent's side, through /v1/agent/* ---------------------------------------------------------------------------------

    def claim(self, identity: str) -> Claim | None:
        host = self._host(identity)
        with self.registry._transaction() as db:
            while True:
                claim = self.queue.claim(queue_name(host), LEASE_SECONDS, [PLAN, APPLY], db=db)
                if claim is None or claim.kind != APPLY:
                    return claim
                project = str(claim.payload['resolve_project'])
                held = self._lease(db, project)
                if held is None:
                    db.execute('DELETE FROM resolve_agent_leases WHERE resolve_project = ?', (project,))
                    db.execute('INSERT INTO resolve_agent_leases VALUES (?, ?, ?, ?, 0)', (project, host, claim.job_id, claim.lease_until))
                    return claim
                rule = 'project_open_elsewhere' if held['host'] != host else 'project_busy'
                reason = f"The Resolve project is being written from {held['host']}" if rule == 'project_open_elsewhere' else 'Another write job holds the Resolve project'
                self.queue.finish(claim.job_id, {'outcome': 'refused', 'rule': rule, 'reason': reason, 'host': host}, state='dead', db=db)

    def extend(self, job_id: int, token: object, identity: str) -> None:
        with self.registry._transaction() as db:
            job = self._held(db, job_id, token, identity)
            if not self.queue.extend(job_id, str(token), LEASE_SECONDS, db=db):
                raise ClaimLost(job_id)
            db.execute('UPDATE resolve_agent_leases SET expires_at = ? WHERE job_id = ?', (self.registry._clock() + LEASE_SECONDS, job.job_id))

    def begin(self, job_id: int, token: object, data: object, identity: str) -> None:
        """An apply job's agent re-read Resolve and sends the state before it writes. Another fingerprint ends the job: `Refusal('state_changed')`."""
        version, state = _read(data, 'resolve_version', 'state')
        reason = 'Resolve changed since the plan was made'
        with self.registry._transaction() as db:
            job = self._held(db, job_id, token, identity, kind=APPLY)
            changed = fingerprint(state) != job.payload['fingerprint']
            if changed:  # ended in this transaction, so the refusal below is raised after it commits
                self._end(db, job, {'outcome': 'refused', 'rule': 'state_changed', 'reason': reason, 'host': job.payload['host'], 'resolve_version': version})
            elif not db.execute('UPDATE resolve_agent_leases SET verified = 1 WHERE job_id = ?', (job_id,)).rowcount:
                raise ClaimLost(job_id)
        if changed:
            raise Refusal('state_changed', reason)

    def report(self, job_id: int, token: object, data: object, identity: str) -> None:
        """A plan job reports the state it read; an apply job reports the restore point it made and what it did (after `begin`)."""
        with self.registry._transaction() as db:
            job = self._held(db, job_id, token, identity)
            version, extra = _read(data, 'resolve_version', 'state' if job.kind == PLAN else 'restore_point')
            done: dict[str, Any] = {'host': job.payload['host'], 'resolve_version': version}
            if job.kind == PLAN:
                if not isinstance(extra, dict):
                    raise Invalid()
                done.update(fingerprint=fingerprint(extra), state=extra)
            else:
                if not isinstance(extra, str) or not extra.strip():
                    raise Invalid()
                if not db.execute('SELECT 1 FROM resolve_agent_leases WHERE job_id = ? AND verified = 1', (job_id,)).fetchone():
                    raise Invalid()
                result = data['result'] if isinstance(data, dict) and 'result' in data else None
                done.update(restore_point=extra.strip(), result=result if isinstance(result, dict) else {})
            self._end(db, job, {'outcome': 'done', 'result': done})

    def fail(self, job_id: int, token: object, reason: object, identity: str, data: object = None) -> None:
        """The agent could not do the job: it ends `dead` with the reason, final. The restore point, when one was made, is kept."""
        if not isinstance(reason, str) or not reason.strip():
            raise Invalid()
        with self.registry._transaction() as db:
            job = self._held(db, job_id, token, identity)
            failure: dict[str, Any] = {'outcome': 'refused', 'rule': 'agent', 'reason': reason.strip()[:300], 'host': job.payload['host']}
            if isinstance(data, dict):
                for name in ('resolve_version', 'restore_point'):
                    if isinstance(data.get(name), str) and data[name].strip():
                        failure[name] = data[name].strip()
            self._end(db, job, failure)

    # -- internals -------------------------------------------------------------------------------------------------------------

    @staticmethod
    def _host(identity: str) -> str:
        host = agent_host(identity)
        if host is None:
            raise Forbidden(identity)
        return host

    def _lease(self, db: sqlite3.Connection, project: str) -> dict[str, Any] | None:
        row = db.execute('SELECT host, job_id FROM resolve_agent_leases WHERE resolve_project = ? AND expires_at > ?', (project, self.registry._clock())).fetchone()
        return None if row is None else {'host': row[0], 'job_id': row[1]}

    def _held(self, db: sqlite3.Connection, job_id: int, token: object, identity: str, kind: str | None = None) -> JobRecord:
        host = self._host(identity)
        job = self.queue.get(job_id, queue=queue_name(host), db=db)
        if job is None or (kind is not None and job.kind != kind):
            raise NotFound(job_id)
        if job.state != 'claimed' or job.lease_token != token or (job.lease_until or 0) <= self.registry._clock():
            raise ClaimLost(job_id)
        return job

    def _end(self, db: sqlite3.Connection, job: JobRecord, outcome: dict[str, Any]) -> None:
        self.queue.finish(job.job_id, outcome, state='done' if outcome['outcome'] == 'done' else 'dead', db=db)
        db.execute('DELETE FROM resolve_agent_leases WHERE job_id = ?', (job.job_id,))


def _read(data: object, *names: str) -> tuple[str, Any]:
    """`resolve_version` (a non-blank string) and one more required field of a report."""
    if not isinstance(data, dict) or any(name not in data for name in names):
        raise Invalid()
    version = data['resolve_version']
    if not isinstance(version, str) or not version.strip():
        raise Invalid()
    return version.strip(), data[names[1]]
