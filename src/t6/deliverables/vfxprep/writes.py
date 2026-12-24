"""`vfxprep mark`, `nest` and `rename` writes (spec #771, #788): preview, then confirm, behind the grant and the gates.

`plan` queues the read of Resolve that those writes are built from, and `job` says how a plan or apply job ended (#936).

Every call, preview or confirm, first asks `People.vfxprep_write_refusal` (rule `no_grant`) and `gate_refusal` (ADR 0011: open blocking
`mise` items stop pipeline verbs). The plan is built from the state a finished `resolve.plan` job reported (`plan_job`), never from names
alone; the confirm queues one `resolve.apply` job with the plan's fingerprint, so the agent refuses if Resolve changed in between. The
token covers the inputs, and the plan is a pure function of them, so the preview and the confirm are the same plan.
A case no rule covers is `Refused(rule=<named rule>)`: the caller asks the person, then calls again.
"""
from __future__ import annotations

import json
import secrets
from pathlib import Path
from typing import Any

from t6 import verbflow
from t6.deliverables.package import PackageStore, gate_refusal
from t6.persons.person import People
from t6.preview import PreviewTokens
from t6.projects.registry.sqlite import SqliteProjectRegistry, _audit
from t6.integrations.resolve.agent_jobs import (APPLY, LEASE_EXPIRED, PLAN, FingerprintMismatch, Invalid, ProjectOpenElsewhere, ResolveAgentJobs, _done,
                                             agent_identity, queue_of)
from t6.integrations.resolve.agent_hosts import HostNames, pick_host
from t6.verbs import Done, NeedsPerson, Outcome, Refused
from t6.deliverables.vfxprep.plans import STAMP_FRAME, TMP_PREFIX, PlanRefusal, marker_operations, nest_operations, rename_operations, validate_operations
from t6.deliverables.vfxprep.stored import package_profile, package_spec, stored_shots, vfx_prep_package
from t6.deliverables.vfxprep.rules import SheetError, decode_sheet
from t6.deliverables.vfxprep.undo import restore_operations, undo_operations

VERBS = ('mark', 'nest', 'rename', 'undo', 'restore')
RECOVERY = ('undo', 'restore')
"""Recovery verbs: not stopped by the ADR 0011 gates (a blocked pipeline must still be undoable); `restore` is the owner's alone."""
UNDOABLE = ('vfxprep_mark', 'vfxprep_nest', 'vfxprep_rename')
REFUSALS = ('fingerprint', 'project_open_elsewhere')
"""The rules of a dead job that wrote nothing in Resolve; any other rule (`resolve`, `validation`) may have changed it, so it failed."""


class VfxprepWrites:
    def __init__(self, registry: SqliteProjectRegistry, tokens: PreviewTokens, people: People, jobs: ResolveAgentJobs | None = None,
                 names: HostNames | None = None) -> None:
        self.registry, self.tokens, self.people = registry, tokens, people
        self.jobs = jobs or ResolveAgentJobs(registry)
        self.names = names  # maps Resolve project names and hosts for the host pick (#862); without it, Media locations and host names only

    def write(self, verb: str, values: dict[str, Any], *, actor: str, idempotency_key: str | None = None, confirm: str | None = None) -> Outcome:
        """`values`: `package`, `host`, `resolve_project`, `plan_job`, `turnover`, and by verb `sheet` (rename, the CSV text) or `apply_job` (undo:
        the job to reverse; restore: the job whose restore point to import). `plan_job` is a fresh plan of the current state. `mark` and `nest` take
        no shot list: they use the shots `vfxprep read` stored. Without `host`, the Mac with the Package's Project open is picked from the agents'
        heartbeats (`t6.integrations.resolve.agent_hosts`); none or several is `NeedsPerson` with the Macs as `choices`."""
        if verb not in VERBS:
            return Refused(rule='verb', reason='Unknown vfxprep write verb')
        package = values.get('package')
        if not isinstance(package, str) or any(not isinstance(values.get(k), str) or not values[k].strip() for k in ('resolve_project', 'turnover')) \
                or not isinstance(values.get('plan_job'), int) or (values.get('host') is not None and (not isinstance(values['host'], str) or not values['host'].strip())):
            return Refused(rule='input', reason='Package, resolve_project, plan_job and turnover are required; an AI agent\'s turnover comes from vfxprep read')
        if values.get('host') is None:
            picked = self._pick_host(verb, package, actor)
            if not isinstance(picked, str):
                return picked
            values = {**values, 'host': picked}
        request = verbflow.begin(self.tokens, 'vfxprep ' + verb, actor, values, idempotency_key, confirm)
        if isinstance(request, Refused):
            return request
        if verb in RECOVERY and not isinstance(values.get('apply_job'), int):
            return Refused(rule='input', reason='apply_job is required')
        refusal = self.people.vfxprep_owner_refusal(actor) if verb == 'restore' else self.people.vfxprep_write_refusal(actor, package)
        if refusal:
            return refusal
        with self.registry._transaction() as db:
            settled = verbflow.settle(db, self.tokens, request, replay_spent=True)
            if settled:
                return settled
            row = vfx_prep_package(db, package, 'checklist')
            if row is None:
                return Refused(rule='package', reason='No vfx_prep Package with that ID')
            gated = None if verb in RECOVERY else gate_refusal(json.loads(row[0]), 'pipeline')
            if gated:
                return gated
            host = values['host']
            plan_job = self.jobs.queue.get(values['plan_job'], queue=queue_of(host), kind=PLAN, db=db)
            planned = _done(plan_job)
            if plan_job is None or planned is None or plan_job.payload.get('resolve_project') != values['resolve_project']:
                return Refused(rule='plan_job', reason='plan_job is not a finished plan of this Resolve project on this host')
            try:
                operations = self._operations(db, verb, package, values, planned['state'])
            except PlanRefusal as error:
                return Refused(rule=error.rule, reason=error.reason)
            except (ValueError, TypeError, KeyError, SheetError) as error:
                return Refused(rule='input', reason=f'The inputs do not fit: {error}')
            if not operations:
                return Refused(rule='nothing_to_do', reason='Resolve already holds everything this would write')
            plan = {'verb': verb, 'host': host, 'resolve_project': values['resolve_project'], 'fingerprint': planned['fingerprint'], 'operations': operations}
            if request.nonce is None:
                return verbflow.issue(self.tokens, request, plan)[0]
            try:
                job = self.jobs.enqueue_apply(db, host=host, resolve_project=values['resolve_project'], plan_job=values['plan_job'],
                                              fingerprint=planned['fingerprint'], operations=operations, turnover=values['turnover'],
                                              key=_job_key(request.key), exact_key=True, verb='vfxprep_' + verb, package=package,
                                              started_by=actor)
            except ProjectOpenElsewhere as error:
                return Refused(rule=error.rule, reason=str(error))
            except FingerprintMismatch as error:
                return Refused(rule='fingerprint', reason=str(error))
            except Invalid as error:
                return Refused(rule='plan_job', reason=str(error))
            result = {**plan, 'apply_job': job}
            _audit(db, package, 'vfxprep_' + verb, actor, self.registry._clock(), None, {'host': host, 'apply_job': job, 'operations': len(operations)},
                   summary=f'vfxprep {verb}: {len(operations)} operations queued on {host}')
            return verbflow.finish(db, request, result)

    def turnover_of(self, package: object, apply_job: object = None) -> str | None:
        """The turnover folder for an AI agent's write, which sends no path (ADR 0005): the folder of the apply job `apply_job` (undo), else the one
        the Package's last `vfxprep read` copied its files into. None when there is none."""
        if isinstance(apply_job, int):
            job = self.jobs.job(apply_job)
            folder = job.payload.get('turnover') if job is not None and job.kind == APPLY else None
            return folder if isinstance(folder, str) else None
        if not isinstance(package, str):
            return None
        with self.registry._transaction() as db:
            row = vfx_prep_package(db, package, 'spec')
        copy = (((json.loads(row[0]).get('read') or {}).get('copies') or {}).get('project_file') or {}).get('path') if row else None
        return str(Path(copy).parents[2]) if copy else None  # `<turnover>/read/<time>/<file>`

    def plan(self, values: dict[str, Any], *, actor: str, idempotency_key: str | None = None) -> Outcome:
        """`vfxprep plan`: queue one `resolve.plan` job, the `plan_job` of the writes, with their grant, gate and host pick. It writes nothing in
        Resolve, so it applies at once (ADR 0005). `values`: `package`, `resolve_project`, `host` (None: picked). A retry with the same key
        returns the first job, whichever Mac would be picked now."""
        package, resolve_project, host = values.get('package'), values.get('resolve_project'), values.get('host')
        if not isinstance(package, str) or not isinstance(resolve_project, str) or not resolve_project.strip():
            return Refused(rule='input', reason='Package and resolve_project are required')
        if host is not None:
            try:
                agent_identity(host)
            except ValueError as error:
                return Refused(rule='input', reason=str(error))
        bad_key = verbflow.check_key(idempotency_key, None)
        if bad_key:
            return bad_key
        key = idempotency_key or secrets.token_hex(16)
        print_ = verbflow.fingerprint('vfxprep plan', actor, values)

        def settled(db: Any) -> Outcome | None:
            """A refused grant or a retry, asked in every transaction: the grant can end while the Mac is picked."""
            return self.people.vfxprep_write_refusal(actor, package, db) or verbflow.retry_of(db, key, print_)

        with self.registry._transaction() as db:
            answer = settled(db)
            if answer:
                return answer
            row = vfx_prep_package(db, package, 'checklist')
            if row is None:
                return Refused(rule='package', reason='No vfx_prep Package with that ID')
            gated = gate_refusal(json.loads(row[0]), 'pipeline')
            if gated:
                return gated
        if host is None:
            picked = self._pick_host('plan', package, actor)  # outside the transaction: the names are read from Notion
            if not isinstance(picked, str):
                return picked
            host = picked
        with self.registry._transaction() as db:
            answer = settled(db)
            if answer:
                return answer
            job = self.jobs.enqueue_plan(db, host=host, resolve_project=resolve_project, key=_job_key(key), exact_key=True,
                                         verb='vfxprep_plan', started_by=actor)
            result = {'plan_job': job, 'host': host, 'resolve_project': resolve_project}
            _audit(db, package, 'vfxprep_plan', actor, self.registry._clock(), None, {'host': host, 'plan_job': job},
                   summary=f'vfxprep plan: a read of Resolve queued on {host}')
            verbflow.keep(db, key, print_, result)
            return Done(result=result)

    def job(self, number: int, *, actor: str) -> Outcome:
        """`vfxprep job`: how one vfxprep plan or apply job stands. Read-only: an expired lease is reported failed, not buried here. Only the
        person who queued it and the owner see it; for anyone else it is the same as a job that does not exist."""
        found = self.jobs.job(number)
        if found is None or found.kind not in (PLAN, APPLY) or not str(found.payload.get('verb', '')).startswith('vfxprep_') \
                or (found.payload.get('started_by') != actor and self.people.vfxprep_owner_refusal(actor)):
            return Refused(rule='job', reason='No vfxprep job with that number')
        reason, changed = None, None
        if found.state == 'queued':
            state = 'queued'
        elif found.state == 'claimed':
            state = 'running' if (found.lease_until or 0) > self.registry._clock() else 'failed'
            reason = None if state == 'running' else LEASE_EXPIRED
        elif found.state == 'done':
            state = 'done'
            changed = _changed(found.payload) if found.kind == APPLY else None
        else:  # dead or dismissed: refused before anything was written, the agent or its validation failed, or the queue buried it
            outcome = found.result.get('value') if isinstance(found.result, dict) else None
            if isinstance(outcome, dict):
                state, reason = 'refused' if outcome.get('rule') in REFUSALS else 'failed', str(outcome.get('reason'))
            else:
                state, reason = 'failed', LEASE_EXPIRED
        return Done(result={'job': number, 'kind': found.kind.removeprefix('resolve.'), 'state': state, 'reason': reason, 'changed': changed})

    def _pick_host(self, verb: str, package: str, actor: str) -> str | Outcome:
        """The host for a write sent without one. The grant is asked first, so a person without it learns nothing of the Macs."""
        refusal = self.people.vfxprep_owner_refusal(actor) if verb == 'restore' else self.people.vfxprep_write_refusal(actor, package)
        if refusal:
            return refusal
        with self.registry._transaction() as db:
            row = db.execute('SELECT d.project_id FROM packages p JOIN deliverables d ON d.id = p.deliverable_id WHERE p.id = ?', (package,)).fetchone()
        if row is None:
            return Refused(rule='package', reason='No vfx_prep Package with that ID')
        picked = pick_host(self.registry, row[0], self.names)
        if isinstance(picked, str):
            return picked
        return NeedsPerson(reason='Not exactly one observed Mac has this Project open in Resolve; choose the Mac', choices=picked)

    def _recovery(self, db: Any, verb: str, values: dict[str, Any], state: dict[str, Any]) -> list[dict[str, Any]]:
        """undo or restore: from the finished (or validation-failed) apply job `apply_job`, of this host and turnover, and the state its plan read."""
        job = self.jobs.queue.get(values['apply_job'], queue=queue_of(values['host']), kind=APPLY, db=db)
        outcome = (job.result or {}).get('value') if job is not None and isinstance(job.result, dict) else None
        result = outcome.get('result') if isinstance(outcome, dict) else None
        if job is None or job.state not in ('done', 'dead') or not isinstance(result, dict) or job.payload.get('verb') not in UNDOABLE \
                or job.payload.get('turnover') != values['turnover'] or job.payload.get('resolve_project') != values['resolve_project']:
            raise PlanRefusal('apply_job', 'apply_job is not a finished vfxprep write of this Resolve project and turnover on this host')
        earlier = self.jobs.queue.get(int(str(job.payload['plan_job'])), kind=PLAN, db=db)
        before = (_done(earlier) or {}).get('state')
        if not isinstance(before, dict):
            raise PlanRefusal('apply_job', 'The plan the job was made from has no state')
        if verb == 'restore':
            point = result.get('restore_point')
            return restore_operations(state, before, point if isinstance(point, dict) else {}, job.job_id)
        applied = job.payload['operations']
        return undo_operations(state, [dict(o) for o in applied if isinstance(o, dict)] if isinstance(applied, list) else [], before)[0]

    def check(self, values: dict[str, Any], *, actor: str, idempotency_key: str | None = None, confirm: str | None = None) -> Outcome:
        """`vfxprep check`: a person ticks one checklist item (the picture check, for one) of a `vfx_prep` Package. The Package rules apply
        (preview, then confirm; a pipeline item waits for the mise items); no Resolve job, so no grant is needed."""
        with self.registry._transaction() as db:
            row = vfx_prep_package(db, values.get('package'), 'id')
        if row is None:
            return Refused(rule='package', reason='No vfx_prep Package with that ID')
        return PackageStore(self.registry, self.tokens).write('check', {'package': values['package'], 'item': values.get('item')}, actor=actor,
                                                              idempotency_key=idempotency_key, confirm=confirm)

    def _operations(self, db: Any, verb: str, package: str, values: dict[str, Any], state: dict[str, Any]) -> list[dict[str, Any]]:
        if verb in RECOVERY:
            operations = self._recovery(db, verb, values, state)
        elif verb == 'rename':
            names = decode_sheet(str(values.get('sheet', '')))
            plates = [{'stamp': stamp, 'stable_key': key} for stamp, key in db.execute(
                'SELECT p.timeline_id, p.stable_key FROM vfx_plates p JOIN vfx_shots s ON s.id = p.shot_id WHERE s.package_id = ?', (package,))]
            operations = rename_operations(state, plates, names)
        else:
            shots = stored_shots(db, package, state, plates=verb == 'nest')
            rules = package_profile(package_spec(db, package))['category_rules']
            operations = marker_operations(state, shots, rules) if verb == 'mark' else nest_operations(state, shots, rules)
        validate_operations(operations)
        return operations


def _job_key(key: str) -> str:
    """The queue key of an idempotency key, to queue with `exact_key`: two keys never share a job. Earlier releases queued the key stripped,
    so none of their queue keys starts with a newline and none can be taken for this one."""
    return '\nvfxprep:' + key


def _changed(payload: dict[str, Any]) -> int:
    """How many things an apply job changed: its operations, counting a two-phase rename once and a new plate with its stamp marker once."""
    operations = [op for op in payload['operations'] if isinstance(op, dict)]
    created = {op['name'] for op in operations if op['op'] == 'timeline.create_nested'}
    return sum(1 for op in operations
               if not (op['op'] == 'timeline.rename' and str(op['name']).startswith(TMP_PREFIX))
               and not (op['op'] == 'marker.add' and op['frame'] == STAMP_FRAME and op['timeline'] in created))
