"""Jobs for the fleet Resolve agents: the server's side of the agent protocol (ADR 0002 rule 10, amendment; spec #771, #786).

Each fleet Mac with Resolve Studio runs an agent with its own service identity `agent:<host>` (secret in `T6_API_SECRETS`).
The agent never opens the database: it claims its own host's jobs through `/v1/agent/*` (`claim`, `extend`, `check`,
`report`, `fail`), which call this module. A claim carries the agent's ready kinds (spec #856 D5). Nothing here writes Resolve; the agent does, behind a person's confirm.

A verb queues five kinds of job with the `enqueue_*` methods inside its own transaction:

- `resolve.plan`: read the Resolve project; the report is its state, the plan is built from it, and `fingerprint` of the state is kept.
- `resolve.apply`: apply exact operations. It carries the plan's fingerprint. Before it writes, the agent sends the state it re-read to
  `check`; a state whose fingerprint differs refuses the job for good. A report is accepted only after a `check` that passed.
- `premiere.probe`: read-only on an assistant editor's Premiere Mac; the report is its structure and the XML export's path.
- `resolve.markers` (#870): read-only, the read behind `/tl` and `/tlsync`: the markers of the timeline carrying a stamp, in the Resolve project
  already open on the Mac. The report is the timeline and its markers (`markers_shape`); `t6.apps.worker.lists` reads it.
- `resolve.observe` (#381): read-only; the agent reads the stamps of the one project open in Resolve. The report names the Mac's serial, which
  is tied to a Bay (`bay_of`, as a bay scan report is), and is kept as that Bay's latest observation (`t6.bays.stamps`). It is queued on
  a schedule for each host whose heartbeat shows an open Resolve project (`enqueue_observations`) and on demand by `bay stamps refresh`.

A Timeline stamp (#863, spec #856 D12) is a chain: `enqueue_stamp` queues a plan that carries `timeline_stamp`; its report queues the apply
with the plan's fingerprint and the one `timeline.stamp` operation, and the apply's end marks the Timeline stamped (with the Resolve unique id
the agent verified) or failed with the reason. A plan or apply of the chain that fails, is refused or loses its lease fails the Timeline too
(`fail_dead` sweeps the lost leases).

One write job per Resolve project at a time (spec #771): a project is held from the moment an apply job is queued until the job ends (a
queued job holds it for `QUEUED_HOLD_SECONDS`, a claimed one for as long as its lease runs). A second apply on the project is refused: from
another host with `ProjectOpenElsewhere` (rule `project_open_elsewhere`), from the holding host itself with `ProjectBusy` (rule `project_busy`).
The same idempotency key still returns the same job. The lease is derived from the job table, so there is no table of its own.

Failures are final (ADR 0006, `max_attempts=1`): an expired lease buries the job dead, a refusal ends it dead, and `queue failed` lists
it. A retry is a new call with a new key; the same key returns the same job. Every report records the host (from the identity), the
Resolve version and, for an apply, the restore point.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from typing import Any

from t6.domain.events import JsonValue
from t6.projects.registry.sqlite import RESOLVE_WORKER_RETIRED, SqliteProjectRegistry
from t6.apps.server.queue import Claim
from t6.deliverables.vfxprep.record import record_applied
from t6.apps.worker.internal_queue import InternalJobQueue, JobRecord

IDENTITY_PREFIX = 'agent:'
PLAN, APPLY, PROBE, MARKERS, OBSERVE = 'resolve.plan', 'resolve.apply', 'premiere.probe', 'resolve.markers', 'resolve.observe'
STAMP_OP = 'timeline.stamp'
KINDS = (PLAN, APPLY, PROBE, MARKERS, OBSERVE)
NOT_INSPECTED_REASONS = ('resolve_not_running', 'no_project_open', 'scripting_unavailable')
LEASE_SECONDS = 300
QUEUED_HOLD_SECONDS = 900
RESTORE_FILES = ('drp', 'drt', 'otio')
_HOST = re.compile(r'[a-z0-9][a-z0-9-]{0,62}')
LEASE_EXPIRED = 'The Resolve agent stopped before finishing the job (its lease ran out)'
STATE_CHANGED = 'The Resolve state changed since the plan (fingerprint does not match)'


def agent_identity(host: str) -> str:
    """The service identity of the agent on `host`: `agent:<host>`, a host name of lower-case letters, digits and hyphens."""
    if not _HOST.fullmatch(host):
        raise ValueError('host must be lower-case letters, digits and hyphens')
    return IDENTITY_PREFIX + host


def agent_host(identity: str) -> str | None:
    """The host of an agent identity, None for any other identity."""
    host = identity.removeprefix(IDENTITY_PREFIX)
    return host if identity.startswith(IDENTITY_PREFIX) and _HOST.fullmatch(host) else None


def queue_of(host: str) -> str:
    return 'agent-' + host


def fingerprint(state: object) -> str:
    """A hash of a reported Resolve state: the same state gives the same value whatever its key order."""
    return 'sha256:' + hashlib.sha256(json.dumps(state, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()).hexdigest()


class NotFound(LookupError):
    """The job does not exist on the caller's host queue."""


class Forbidden(PermissionError):
    """Only an agent identity may act on these jobs."""


class Invalid(ValueError):
    """A report or a request that does not fit the job."""


class ClaimLost(RuntimeError):
    """The caller's lease on the job is gone: expired, replaced, or never held."""


class ProjectOpenElsewhere(RuntimeError):
    """Another host holds the write lease on the Resolve project (rule `project_open_elsewhere`)."""
    rule = 'project_open_elsewhere'

    def __init__(self, resolve_project: str, holder: str) -> None:
        super().__init__(f'The Resolve project is open for writing on {holder}')
        self.resolve_project, self.holder = resolve_project, holder


class ProjectBusy(ProjectOpenElsewhere):
    """The same host already has a live write job on the Resolve project (rule `project_busy`)."""
    rule = 'project_busy'

    def __init__(self, resolve_project: str, holder: str) -> None:
        super().__init__(resolve_project, holder)
        self.args = ('A write job is already live on this Resolve project; wait for it to end',)


class FingerprintMismatch(RuntimeError):
    """The state does not match the plan's fingerprint; the apply job has ended refused."""


def _text(value: object, what: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise Invalid(what)
    return value.strip()


BayOf = Callable[[str], tuple[str | None, str]]
"""The Bay a machine serial belongs to, or why none does (`t6.bays.scan.bay_for_serial` over the Bays rows)."""


class ResolveAgentJobs:
    def __init__(self, registry: SqliteProjectRegistry, bay_of: BayOf | None = None) -> None:
        self.registry = registry
        self.bay_of = bay_of  # ties an observation to its Bay; without it an observation is refused (rule `config`)
        self.queue = InternalJobQueue(registry, clock=registry._clock, max_attempts=1)  # one try: an expired lease buries the job

    # Queued by verbs, inside their own transaction.

    def _submit(self, db: sqlite3.Connection, kind: str, host: str, key: str, payload: dict[str, JsonValue], exact_key: bool = False) -> int:
        agent_identity(host)
        stripped = _text(key, 'key')
        return self.queue.submit(queue_of(host), kind, key if exact_key else stripped, {'host': host, **payload}, db=db).job_id

    def enqueue_plan(self, db: sqlite3.Connection, *, host: str, resolve_project: str, key: str, verb: str | None = None,
                     started_by: str | None = None, exact_key: bool = False) -> int:
        """Queue a read of the Resolve project on `host`; its job id. The same `key` gives the same job; outer whitespace
        does not count, unless `exact_key`. `verb` and `started_by` name the vfxprep verb and the person who queued it, for `vfxprep job`."""
        return self._submit(db, PLAN, host, key, {'resolve_project': _text(resolve_project, 'resolve_project'),
                                                  **({'verb': _text(verb, 'verb')} if verb is not None else {}),
                                                  **({'started_by': _text(started_by, 'started_by')} if started_by is not None else {})},
                            exact_key)

    def enqueue_stamp(self, db: sqlite3.Connection, *, host: str, resolve_project: str, stamp: str, timeline: str, key: str,
                      replaces: str | None = None, canonical: str | None = None) -> int:
        """Queue the plan of a Timeline stamp on `host`; its job id. Its report queues the apply that writes `stamp` on the timeline named
        `timeline` (a name or Resolve unique id); `replaces` is the duplicated stamp a re-stamp overwrites, `canonical` the Resolve unique id
        of the canonical Timeline, never the target."""
        payload: dict[str, JsonValue] = {'resolve_project': _text(resolve_project, 'resolve_project'), 'timeline_stamp': _text(stamp, 'stamp'),
                                         'timeline': _text(timeline, 'timeline')}
        if replaces is not None:
            payload['replaces'] = replaces
        if canonical is not None:
            payload['canonical'] = canonical
        return self._submit(db, PLAN, host, key, payload)

    def enqueue_apply(self, db: sqlite3.Connection, *, host: str, resolve_project: str, plan_job: int, fingerprint: str,
                      operations: Sequence[Mapping[str, JsonValue]], turnover: str | None, key: str, verb: str | None = None, package: str | None = None,
                      timeline_stamp: str | None = None, started_by: str | None = None, exact_key: bool = False) -> int:
        """Queue the exact `operations` on `host`, from the done plan job `plan_job`, whose state has `fingerprint`; its job id.

        Refused with `ProjectOpenElsewhere` (another host) or `ProjectBusy` (this host) when a write job is live on the project, and with `FingerprintMismatch`
        when `fingerprint` is not the plan's. `turnover` is the folder of the Package where the restore point is written (None: the agent's own
        restore folder); `verb` names its backup folder. `package` names the vfxprep Package the job writes for: a validated report is then recorded (`t6.deliverables.vfxprep.record`). `timeline_stamp` names the Timeline a stamp apply settles.
        `started_by` is the person who queued it, for `vfxprep job`. Outer whitespace of `key` does not count, unless `exact_key`."""
        project = _text(resolve_project, 'resolve_project')
        plan = self.queue.get(plan_job, queue=queue_of(host), kind=PLAN, db=db)
        planned = _done(plan)
        if planned is None or planned['host'] != host or plan is None or plan.payload['resolve_project'] != project:
            raise Invalid('plan_job is not a finished plan of this project on this host')
        if planned['fingerprint'] != fingerprint:
            raise FingerprintMismatch(STATE_CHANGED)
        if not operations:
            raise Invalid('operations')
        existing = self.queue.find(APPLY, payload={'host': host}, db=db)
        if not any(job.dedupe_key == key for job in existing):
            holder = self.lease_holder(db, project)
            if holder is not None:
                raise (ProjectBusy if holder == host else ProjectOpenElsewhere)(project, holder)
        return self._submit(db, APPLY, host, key, {'resolve_project': project, 'plan_job': plan_job, 'fingerprint': fingerprint,
                                                   'operations': [dict(op) for op in operations],
                                                   **({'turnover': _text(turnover, 'turnover')} if turnover is not None else {}),
                                                   **({'verb': _text(verb, 'verb')} if verb is not None else {}),
                                                   **({'package': _text(package, 'package')} if package is not None else {}),
                                                   **({'timeline_stamp': timeline_stamp} if timeline_stamp is not None else {}),
                                                   **({'started_by': _text(started_by, 'started_by')} if started_by is not None else {})},
                            exact_key)

    def enqueue_probe(self, db: sqlite3.Connection, *, host: str, turnover: str, key: str) -> int:
        """Queue a read-only Premiere probe on `host`; the XML export goes into `turnover`."""
        return self._submit(db, PROBE, host, key, {'turnover': _text(turnover, 'turnover')})

    def enqueue_markers(self, db: sqlite3.Connection, *, host: str, project: str, resolve_project: str, stamp: str, read: str) -> int:
        """Queue a read of the markers of the timeline carrying `stamp` on `host`, the Mac with the project open; its job id. `read` is the
        `/tl` or `/tlsync` read the answer belongs to; the same read and stamp give the same job. The job writes nothing to Resolve."""
        return self._submit(db, MARKERS, host, f'markers:{read}:{_text(stamp, "stamp")}',
                            {'project': project, 'resolve_project': _text(resolve_project, 'resolve_project'), 'stamp': stamp, 'read': read})

    def enqueue_observe(self, db: sqlite3.Connection, *, host: str, key: str) -> int:
        """Queue a read of the open Resolve project's stamps on `host`; its job id. A job of this host that is queued or claimed is
        returned instead of a second one, and the same `key` gives the same job."""
        agent_identity(host)
        live = self.queue.find(OBSERVE, states=['queued', 'claimed'], payload={'host': host}, db=db)
        return live[0].job_id if live else self._submit(db, OBSERVE, host, key, {})

    def enqueue_observations(self, slot: str) -> list[int]:
        """The scheduled reads (spec #856 D11, read kinds only): one `resolve.observe` for each observed host whose heartbeat shows an open Resolve
        project and an adapter that runs the kind. `slot` names the run, so a repeat of the same slot queues nothing new."""
        from t6.integrations.resolve.agent_heartbeats import AgentHeartbeats  # it imports this module
        hosts = [row['host'] for row in AgentHeartbeats(self.registry).latest()
                 if row['observed'] and row['projects']['resolve'] and any(OBSERVE in adapter['kinds'] for adapter in row['adapters'])]
        with self.registry._transaction() as db:
            return [self.enqueue_observe(db, host=host, key=f'observe:{host}:{slot}') for host in hosts]

    def lease_holder(self, db: sqlite3.Connection, resolve_project: str, *, not_host: str | None = None, not_job: int | None = None) -> str | None:
        """The host that holds the write lease on the project: a queued apply job (for `QUEUED_HOLD_SECONDS`) or a claimed one with a live lease.
        `not_host` and `not_job` leave out that host's jobs and that job, to ask who else holds it."""
        now = self.registry._clock()
        row = db.execute("SELECT json_extract(payload, '$.host') FROM internal_jobs WHERE kind = ? AND json_extract(payload, '$.resolve_project') = ? "
                         "AND ((state = 'queued' AND created_at > ?) OR (state = 'claimed' AND lease_until > ?)) "
                         "AND (? IS NULL OR json_extract(payload, '$.host') != ?) AND (? IS NULL OR id != ?) ORDER BY id LIMIT 1",
                         (APPLY, resolve_project, now - QUEUED_HOLD_SECONDS, now, not_host, not_host, not_job, not_job)).fetchone()
        return None if row is None else str(row[0])

    def job(self, job_id: int) -> JobRecord | None:
        return self.queue.get(job_id)

    def fail_dead(self, db: sqlite3.Connection) -> None:
        """Bury every agent job whose lease ran out, and fail the Timeline of a buried stamp job, so linking it again queues it again. Only a
        Timeline still `pending` with no later job for its stamp is touched: a job that reported, failed or was refused settled it already."""
        for (queue,) in db.execute("SELECT DISTINCT queue FROM internal_jobs WHERE queue LIKE 'agent-%' AND state = 'claimed'").fetchall():
            self.queue.bury(queue, db=db)
        for kind in (PLAN, APPLY):
            for job in self.queue.find(kind, states=['dead'], db=db):
                stamp = job.payload.get('timeline_stamp')
                if isinstance(stamp, str) and not any(self.queue.find(later, after=job.job_id, payload={'timeline_stamp': stamp}, db=db) for later in (PLAN, APPLY)):
                    _settle_timeline(db, stamp, None, LEASE_EXPIRED)

    # Called by the agent routes.

    def _host(self, actor: str) -> str:
        host = agent_host(actor)
        if host is None:
            raise Forbidden(actor)
        return host

    def claim(self, actor: str, kinds: object = None) -> Claim | None:
        """The oldest job queued for the caller's host of one of `kinds` (its ready kinds; None asks for every kind), or None. An unknown
        kind is `Invalid`. An apply job whose project another host now holds is refused for good."""
        host = self._host(actor)
        wanted = KINDS if kinds is None else _kinds(kinds)
        claim = self.queue.claim(queue_of(host), LEASE_SECONDS, wanted)
        with self.registry._transaction() as db:
            self.fail_dead(db)
            if claim is not None and claim.kind == APPLY:
                other = self.lease_holder(db, str(claim.payload['resolve_project']), not_host=host, not_job=claim.job_id)
                if other is not None:
                    job = self.queue.get(claim.job_id, db=db)
                    if job is not None:
                        self._refuse(db, job, 'project_open_elsewhere', f'The Resolve project is open for writing on {other}')
                    return None
        return claim

    def _held(self, db: sqlite3.Connection | None, job_id: int, token: object, actor: str) -> JobRecord:
        host = self._host(actor)
        job = self.queue.get(job_id, queue=queue_of(host), db=db)
        if job is None:
            raise NotFound(job_id)
        if job.state != 'claimed' or job.lease_token != token or (job.lease_until or 0) <= self.registry._clock():
            raise ClaimLost(job_id)
        return job

    def extend(self, job_id: int, token: object, actor: str) -> None:
        self._held(None, job_id, token, actor)
        if not self.queue.extend(job_id, str(token), LEASE_SECONDS):
            raise ClaimLost(job_id)

    def check(self, job_id: int, token: object, state: object, actor: str) -> None:
        """Before an apply writes: the agent sends the state it re-read. A fingerprint that differs from the plan's ends the job refused
        (`FingerprintMismatch`); a match is recorded, and only then is a report accepted."""
        if not isinstance(state, dict):
            raise Invalid('state')
        with self.registry._transaction() as db:
            job = self._held(db, job_id, token, actor)
            if job.kind != APPLY:
                raise Invalid('only an apply job is checked')
            matches = fingerprint(state) == job.payload['fingerprint']
            if matches:
                db.execute("UPDATE internal_jobs SET payload = json_set(payload, '$.checked', json('true')) WHERE id = ?", (job_id,))
            else:
                self._refuse(db, job, 'fingerprint', STATE_CHANGED)
        if not matches:  # raised after the transaction, so the refusal is kept
            raise FingerprintMismatch(STATE_CHANGED)

    def report(self, job_id: int, token: object, data: object, actor: str) -> None:
        """The agent finished. `data` by kind: plan `{resolve_version, state}`; apply `{resolve_version, restore_point: {drp, drt, otio}, validation: {ok, ...}}`;
        probe `{premiere_version, structure, xml}`; markers `{uuid, name, stamp, markers}` (`markers_shape`). The job ends with the host from the identity added."""
        if not isinstance(data, dict):
            raise Invalid('data')
        found = self.queue.get(job_id)  # read before the transaction: the Bay lookup may read Notion
        bay = self._bay(data) if found is not None and found.kind == OBSERVE else None
        with self.queue.as_agent(job_id), self.registry._transaction() as db:
            job = self._held(db, job_id, token, actor)
            host = str(job.payload['host'])
            if job.kind == OBSERVE:
                self._observed(db, job, host, data, bay)
                return
            if job.kind == PLAN:
                if not isinstance(data.get('state'), dict):
                    raise Invalid('state')
                result: dict[str, JsonValue] = {'resolve_version': _text(data.get('resolve_version'), 'resolve_version'), 'state': data['state'], 'fingerprint': fingerprint(data['state'])}
            elif job.kind == APPLY:
                if not job.payload.get('checked'):
                    raise Invalid('the re-read state was not checked against the fingerprint')
                result = {'resolve_version': _text(data.get('resolve_version'), 'resolve_version'), 'restore_point': _restore_point(data.get('restore_point')),
                          'validation': _validation(data.get('validation'))}
            elif job.kind == MARKERS:
                if not markers_shape(data, job):
                    raise Invalid('a markers report needs uuid, name, the job\'s stamp and markers')
                result = dict(data)
            else:
                if not isinstance(data.get('structure'), dict):
                    raise Invalid('structure')
                result = {'premiere_version': _text(data.get('premiere_version'), 'premiere_version'), 'structure': data['structure'], 'xml': _text(data.get('xml'), 'xml')}
            result = {'job_id': job_id, 'host': host, **result}
            validation = result.get('validation')
            if isinstance(validation, dict) and validation['ok'] is not True:
                self.queue.finish(job_id, {'outcome': 'refused', 'rule': 'validation', 'reason': 'Validation failed after the apply', 'result': result}, state='dead', db=db)
                _settle_timeline(db, job.payload.get('timeline_stamp'), None, 'Validation failed after the apply')
            else:
                self.queue.finish(job_id, {'outcome': 'done', 'result': result}, state='done', db=db)
                if job.kind == APPLY:
                    self._record(db, job, host, result)
                elif job.kind == PLAN and 'timeline_stamp' in job.payload:
                    self._stamp_planned(db, job, str(result['fingerprint']))

    def _bay(self, data: dict[str, Any]) -> tuple[str | None, str]:
        serial = data.get('serial')
        if self.bay_of is None or not isinstance(serial, str) or not serial.strip():
            return None, 'The Bay lookup is not configured' if self.bay_of is None else 'The report has no serial'
        return self.bay_of(serial)

    def _observed(self, db: sqlite3.Connection, job: JobRecord, host: str, data: dict[str, Any], bay: tuple[str | None, str] | None) -> None:
        """A `resolve.observe` report: validate it, tie it to its Bay by the serial and keep it. A serial that maps to no Bay ends the job
        refused (rule `no_bay`) and stores nothing."""
        from t6.bays.stamps import BayStamps
        result: dict[str, JsonValue] = {'job_id': job.job_id, 'host': host, **_observation(data)}
        bay_id, why = bay if bay is not None else (None, 'No Bay')
        if bay_id is None:
            self.queue.finish(job.job_id, {'outcome': 'refused', 'rule': 'no_bay', 'reason': why, 'host': host}, state='dead', db=db)
            return
        BayStamps(self.registry).record(db, bay_id, host, result, self.registry._clock())
        self.queue.finish(job.job_id, {'outcome': 'done', 'result': {**result, 'bay_id': bay_id}}, state='done', db=db)

    def _stamp_planned(self, db: sqlite3.Connection, plan: JobRecord, fingerprint: str) -> None:
        """The plan of a Timeline stamp reported: queue its apply, or fail the Timeline when another write holds the project."""
        payload, stamp = plan.payload, str(plan.payload['timeline_stamp'])
        operation: dict[str, JsonValue] = {'op': STAMP_OP, 'timeline': payload['timeline'], 'stamp': stamp,
                                           'replaces': payload.get('replaces'), 'canonical': payload.get('canonical')}
        try:
            self.enqueue_apply(db, host=str(payload['host']), resolve_project=str(payload['resolve_project']), plan_job=plan.job_id, fingerprint=fingerprint,
                               operations=[operation], turnover=None, key=f'{plan.dedupe_key}:apply', verb='timeline_stamp', timeline_stamp=stamp)
        except ProjectOpenElsewhere as error:
            _settle_timeline(db, stamp, None, str(error))

    def _record(self, db: sqlite3.Connection, job: JobRecord, host: str, result: Mapping[str, JsonValue]) -> None:
        """A validated apply is recorded in the same transaction: a stamp marks its Timeline stamped with the Resolve unique id the agent
        verified; a vfxprep write records its plates, shot states and names; other jobs have nothing to record."""
        if 'timeline_stamp' in job.payload:
            validation = result.get('validation')
            checks = validation.get('checks') if isinstance(validation, dict) else None
            found = [c.get('uuid') for c in checks if isinstance(c, dict) and c.get('check') == 'stamp'] if isinstance(checks, list) else []
            uuid = found[0] if len(found) == 1 and isinstance(found[0], str) and found[0] else None
            _settle_timeline(db, job.payload['timeline_stamp'], uuid, None if uuid else 'The agent did not report the Resolve ID of the stamped timeline')
            return
        planned = _done(self.queue.get(int(str(job.payload['plan_job'])), db=db))
        state = planned.get('state') if planned else None
        record_applied(db, job.payload, str(state.get('main')) if isinstance(state, dict) else None, agent_identity(host), self.registry._clock())

    def fail(self, job_id: int, token: object, reason: object, actor: str, data: object = None) -> None:
        """The agent could not do the job: it ends dead with the reason and is never run again. `data` may carry what was already recorded
        (`resolve_version`, `restore_point`) so a failed apply still says which restore point to use."""
        text = _text(reason, 'reason')
        if data is not None and not isinstance(data, dict):
            raise Invalid('data')
        with self.registry._transaction() as db:
            job = self._held(db, job_id, token, actor)
            outcome: dict[str, JsonValue] = {'outcome': 'refused', 'rule': 'resolve', 'reason': text[:300], 'host': str(job.payload['host'])}
            if data:
                outcome['recorded'] = {key: value for key, value in data.items() if key in ('resolve_version', 'restore_point', 'premiere_version')}
            self.queue.finish(job_id, outcome, state='dead', db=db)
            _settle_timeline(db, job.payload.get('timeline_stamp'), None, text[:300])

    def _refuse(self, db: sqlite3.Connection, job: JobRecord, rule: str, reason: str) -> None:
        self.queue.finish(job.job_id, {'outcome': 'refused', 'rule': rule, 'reason': reason, 'host': str(job.payload['host'])}, state='dead', db=db)
        _settle_timeline(db, job.payload.get('timeline_stamp'), None, reason)


def _settle_timeline(db: sqlite3.Connection, stamp: object, uuid: str | None, reason: str | None) -> None:
    """Mark the pending Timeline of a stamp job stamped (written, read back and verified, on the Resolve unique id `uuid`) or failed with
    `reason`. Nothing for a job that is not a stamp. A Timeline the Resolve worker's retirement failed while its stamp was queued on the
    agent (#861 D26) is settled the same way: the agent's outcome replaces the retirement's reason."""
    if not isinstance(stamp, str):
        return
    waiting = "(stamp_state='pending' OR (stamp_state='failed' AND stamp_reason=?))"
    if uuid is not None:
        db.execute(f"UPDATE timelines SET stamp_state='stamped', stamp_reason=NULL, resolve_uuid=? WHERE id=? AND {waiting}", (uuid, stamp, RESOLVE_WORKER_RETIRED))
    else:
        db.execute(f"UPDATE timelines SET stamp_state='failed', stamp_reason=? WHERE id=? AND {waiting}", (reason, stamp, RESOLVE_WORKER_RETIRED))


def markers_shape(data: object, job: JobRecord) -> bool:
    """A markers report: the timeline's `uuid`, `name` and `stamp` (the job's) and a list of markers with their frame,
    color, name, note, duration and timecode."""
    if not isinstance(data, dict) or set(data) != {'uuid', 'name', 'stamp', 'markers'} or data['stamp'] != job.payload['stamp'] \
            or not isinstance(data['uuid'], str) or not isinstance(data['name'], str) or not isinstance(data['markers'], list):
        return False
    text, number = ('color', 'name', 'note', 'timecode'), ('frame', 'duration')
    return all(isinstance(m, dict) and set(m) == {*text, *number} and all(isinstance(m[k], str) for k in text)
               and all(type(m[k]) is int for k in number) for m in data['markers'])


def _kinds(value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(kind, str) for kind in value):
        raise Invalid('kinds is a list of job kinds')
    unknown = sorted(set(value) - set(KINDS))
    if unknown:
        raise Invalid('unknown kinds: ' + ', '.join(unknown))
    return tuple(kind for kind in KINDS if kind in value)


def _done(job: JobRecord | None) -> dict[str, Any] | None:
    """The result of a finished job, or None."""
    if job is None or job.state != 'done' or not isinstance(job.result, dict):
        return None
    value = job.result.get('value')
    result = value.get('result') if isinstance(value, dict) else None
    return result if isinstance(result, dict) else None


def _observation(data: dict[str, Any]) -> dict[str, JsonValue]:
    """A `resolve.observe` report: `{serial, observed_at, result, reason, resolve_version, project, timelines}`. `observed` has a project and
    timelines, each with a stamp (`stamped`) or the explicit result `no_stamp`; `not_inspected` has one of the agent's three reasons; `failed`
    has a reason. Nothing else is accepted, so an empty read is never taken for a clean one."""
    result, reason = data.get('result'), data.get('reason')
    if result not in ('observed', 'not_inspected', 'failed'):
        raise Invalid('result is observed, not_inspected or failed')
    try:
        observed_at = datetime.fromisoformat(_text(data.get('observed_at'), 'observed_at'))
    except ValueError:
        raise Invalid('observed_at') from None
    if observed_at.tzinfo is None:
        raise Invalid('observed_at needs a UTC offset')
    version = data.get('resolve_version')
    body: dict[str, JsonValue] = {'serial': _text(data.get('serial'), 'serial').strip(), 'observed_at': observed_at.isoformat(), 'result': result,
                                  'reason': None, 'resolve_version': None if version is None else _text(version, 'resolve_version'),
                                  'project': None, 'timelines': []}
    if result == 'observed':
        project = data.get('project')
        if not isinstance(project, dict) or project.get('matched_by') != ('unique_id' if project.get('unique_id') else 'name'):
            raise Invalid('project needs name, unique_id and matched_by')
        timelines = data.get('timelines')
        if reason is not None or not isinstance(timelines, list):
            raise Invalid('an observed report has timelines and no reason')
        body['project'] = {'name': _text(project.get('name'), 'project name'), 'unique_id': _optional_text(project.get('unique_id'), 'project unique_id'),
                           'matched_by': str(project['matched_by'])}
        body['timelines'] = [_timeline(timeline) for timeline in timelines]
    else:
        if not isinstance(reason, str) or not reason.strip() or (result == 'not_inspected' and reason not in NOT_INSPECTED_REASONS) or data.get('project') is not None or data.get('timelines'):
            raise Invalid('a report that read nothing has a reason, no project and no timelines')
        body['reason'] = reason.strip()[:300]
    return body


def _optional_text(value: object, what: str) -> str | None:
    return None if value is None else _text(value, what)


def _timeline(value: object) -> dict[str, JsonValue]:
    if not isinstance(value, dict) or value.get('result') not in ('stamped', 'no_stamp') or (value.get('stamp') is None) != (value.get('result') == 'no_stamp'):
        raise Invalid('each timeline needs name, unique_id and a stamp or the result no_stamp')
    stamp = _optional_text(value.get('stamp'), 'stamp')
    return {'name': _text(value.get('name'), 'timeline name'), 'unique_id': _text(value.get('unique_id'), 'timeline unique_id'),
            'stamp': stamp, 'result': str(value['result'])}


def _restore_point(value: object) -> dict[str, JsonValue]:
    if not isinstance(value, dict) or set(value) != set(RESTORE_FILES):
        raise Invalid('restore_point needs drp, drt and otio')
    return {name: _text(value[name], 'restore_point') for name in RESTORE_FILES}


def _validation(value: object) -> dict[str, JsonValue]:
    if not isinstance(value, dict) or not isinstance(value.get('ok'), bool):
        raise Invalid('validation needs ok')
    return dict(value)
