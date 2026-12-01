"""`vfxprep mark`, `nest` and `rename` writes (spec #771, #788): preview, then confirm, behind the grant and the gates.

Every call, preview or confirm, first asks `People.vfxprep_write_refusal` (rule `no_grant`) and `gate_refusal` (ADR 0011: open blocking
`mise` items stop pipeline verbs). The plan is built from the state a finished `resolve.plan` job reported (`plan_job`), never from names
alone; the confirm queues one `resolve.apply` job with the plan's fingerprint, so the agent refuses if Resolve changed in between. The
token covers the inputs, and the plan is a pure function of them, so the preview and the confirm are the same plan.
A case no rule covers is `Refused(rule=<named rule>)`: the caller asks the person, then calls again.
"""
from __future__ import annotations

import json
from typing import Any

from t6 import verbflow
from t6.package import PackageStore, gate_refusal
from t6.person import People
from t6.preview import PreviewTokens
from t6.registry.sqlite import SqliteProjectRegistry
from t6.resolve.agent_jobs import APPLY, PLAN, FingerprintMismatch, Invalid, ProjectOpenElsewhere, ResolveAgentJobs, _done, queue_of
from t6.verbs import Outcome, Refused
from t6.vfxprep_plans import Clip, Plate, PlanRefusal, Shot, marker_operations, nest_operations, rename_operations, stamp_for, validate_operations
from t6.vfxprep_rules import SheetError, decode_sheet
from t6.vfxprep_undo import restore_operations, undo_operations

VERBS = ('mark', 'nest', 'rename', 'undo', 'restore')
RECOVERY = ('undo', 'restore')
"""Recovery verbs: not stopped by the ADR 0011 gates (a blocked pipeline must still be undoable); `restore` is the owner's alone."""
UNDOABLE = ('vfxprep_mark', 'vfxprep_nest', 'vfxprep_rename')


def _shots(raw: Any, package: str, *, plates: bool) -> list[Shot]:
    """Shots from plain JSON: Shot fields, and for `nest` each shot's `plates` as `{track_name, resolution?, clips: [{source, start_frame, end_frame}]}`.
    The plate stamp is fixed by package, shot and track."""
    if not isinstance(raw, list) or not raw:
        raise ValueError('shots must be a non-empty list')
    shots = []
    for item in raw:
        built = tuple(Plate(p['track_name'], stamp_for(package, item['id'], p['track_name']), tuple(Clip(**c) for c in p['clips']), p.get('resolution'))
                      for p in item.get('plates', ())) if plates else ()
        shots.append(Shot(**{**{k: v for k, v in item.items() if k != 'plates'}, 'plates': built}))
    return shots


class VfxprepWrites:
    def __init__(self, registry: SqliteProjectRegistry, tokens: PreviewTokens, people: People, jobs: ResolveAgentJobs | None = None) -> None:
        self.registry, self.tokens, self.people = registry, tokens, people
        self.jobs = jobs or ResolveAgentJobs(registry)

    def write(self, verb: str, values: dict[str, Any], *, actor: str, idempotency_key: str | None = None, confirm: str | None = None) -> Outcome:
        """`values`: `package`, `host`, `resolve_project`, `plan_job`, `turnover`, and by verb `shots` (mark, nest), `sheet` (rename, the CSV text)
        or `apply_job` (undo: the job to reverse; restore: the job whose restore point to import). `plan_job` is a fresh plan of the current state."""
        if verb not in VERBS:
            return Refused(rule='verb', reason='Unknown vfxprep write verb')
        package = values.get('package')
        if not isinstance(package, str) or any(not isinstance(values.get(k), str) or not values[k].strip() for k in ('host', 'resolve_project', 'turnover')) \
                or not isinstance(values.get('plan_job'), int):
            return Refused(rule='input', reason='Package, host, resolve_project, plan_job and turnover are required')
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
            row = db.execute('SELECT kind, checklist FROM packages WHERE id = ?', (package,)).fetchone()
            if row is None or row[0] != 'vfx_prep':
                return Refused(rule='package', reason='No vfx_prep Package with that ID')
            gated = None if verb in RECOVERY else gate_refusal(json.loads(row[1]), 'pipeline')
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
                                              key=request.key, verb='vfxprep_' + verb)
            except ProjectOpenElsewhere as error:
                return Refused(rule='project_open_elsewhere', reason=str(error))
            except FingerprintMismatch as error:
                return Refused(rule='fingerprint', reason=str(error))
            except Invalid as error:
                return Refused(rule='plan_job', reason=str(error))
            from t6.registry.sqlite import _audit
            result = {**plan, 'apply_job': job}
            _audit(db, package, 'vfxprep_' + verb, actor, self.registry._clock(), None, {'host': host, 'apply_job': job, 'operations': len(operations)},
                   summary=f'vfxprep {verb}: {len(operations)} operations queued on {host}')
            return verbflow.finish(db, request, result)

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
            row = db.execute('SELECT kind FROM packages WHERE id = ?', (values.get('package'),)).fetchone()
        if row is None or row[0] != 'vfx_prep':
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
            shots = _shots(values.get('shots'), package, plates=verb == 'nest')
            operations = marker_operations(state, shots) if verb == 'mark' else nest_operations(state, shots)
        validate_operations(operations)
        return operations
