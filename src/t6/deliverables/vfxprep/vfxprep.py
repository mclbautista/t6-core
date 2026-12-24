"""vfxprep store: prepare a `vfx_prep` Package and read it back (#785, spec #771).

`prepare` is the owner's: it makes a Package of kind `vfx_prep` through `PackageStore` with the checklist from the Package Spec and the
show profile snapshot. It has no Package yet, so the `vfxprep_write` grant (#781) cannot apply to it. The reads show one Package, its
checklist and gates, and its shots and plates. A read also logs a grant expiry that is due (`vfxprep_grant.expire_due`).
"""
from __future__ import annotations

import json
from typing import Any

from t6.deliverables.vfxprep import grant as vfxprep_grant
from t6.deliverables.package import PackageStore, gate_refusal, open_blocking
from t6.persons.person import People
from t6.preview import PreviewTokens
from t6.projects.registry.sqlite import SqliteProjectRegistry
from t6.verbs import Outcome, Refused

KIND = 'vfx_prep'
ITEM_KINDS = ('mise', 'pipeline', 'handoff')
OPEN_STATES = ('prepared', 'handed_off', 'accepted')
"""States in which a Package holds its Deliverable: a rejected Package may be prepared again."""


class VfxPrepStore:
    def __init__(self, registry: SqliteProjectRegistry, tokens: PreviewTokens, specs: Any = None, profiles: Any = None) -> None:
        self.registry, self.tokens = registry, tokens
        self.packages = PackageStore(registry, tokens, specs, profiles)

    # -- prepare -------------------------------------------------------------------------------------------------------

    def prepare(self, values: dict[str, Any], *, actor: str, idempotency_key: str | None = None, confirm: str | None = None) -> Outcome:
        """Preview, then confirm, a new `vfx_prep` Package on a Deliverable. Owner only (`admin`)."""
        if refusal := People(self.registry, self.tokens).authorize(actor, 'admin'):
            return refusal
        show = values.get('show')
        if not isinstance(show, str) or not show.strip():
            return Refused(rule='input', reason='A show is required: its profile is snapshotted into the Package')
        if not confirm:
            with self.registry._transaction() as db:
                held = db.execute(f"SELECT id FROM packages WHERE deliverable_id = ? AND kind = ? AND state IN ({','.join('?' * len(OPEN_STATES))})",
                                  (values.get('deliverable'), KIND, *OPEN_STATES)).fetchone()
                # A retry of a finished request (same key) gets its first result back, not this refusal.
                retried = idempotency_key is not None and db.execute('SELECT 1 FROM verb_requests WHERE idempotency_key = ?', (idempotency_key,)).fetchone()
            if held and not retried:
                return Refused(rule='exists', reason=f'{held[0]} is already the vfx_prep Package of this Deliverable (one per cut)')
        package = {'deliverable': values.get('deliverable'), 'kind': KIND, 'show': show.strip(), 'client_spec': values.get('client_spec'),
                   'note': values.get('note'), 'to': values.get('to') or 'VFX', 'recipient': values.get('recipient') or actor}
        return self.packages.write('prepare', package, actor=actor, idempotency_key=idempotency_key, confirm=confirm)

    # -- reads ---------------------------------------------------------------------------------------------------------

    def _load(self, db: Any, package: str) -> dict[str, Any] | Refused:
        vfxprep_grant.expire_due(db, self.registry._clock(), package)
        row = db.execute('SELECT * FROM packages WHERE id = ?', (package,)).fetchone()
        if not row or row[2] != KIND:
            return Refused(rule='package', reason='vfx_prep Package not found')
        record = PackageStore._record(row)
        record['project_id'] = db.execute('SELECT project_id FROM deliverables WHERE id = ?', (record['deliverable_id'],)).fetchone()[0]
        return record

    def _grants(self, db: Any, package: str) -> list[dict[str, Any]]:
        now = self.registry._clock()
        return [{'person_id': person, 'expires_at': expires} for person, expires in db.execute(
            'SELECT person_id, expires_at FROM vfxprep_grants WHERE package_id = ? AND revoked_at IS NULL AND expires_at > ? ORDER BY person_id', (package, now))]

    def _shots(self, db: Any, package: str) -> list[dict[str, Any]]:
        shots = [dict(zip(('id', 'code', 'category', 'task', 'record_in', 'record_out', 'marker_frame', 'graphic_index', 'state'), row)) for row in db.execute(
            'SELECT id, code, category, task, record_in, record_out, marker_frame, graphic_index, state FROM vfx_shots WHERE package_id = ? '
            'ORDER BY record_in IS NULL, record_in, code', (package,))]
        for shot in shots:
            shot['plates'] = [{**dict(zip(('timeline_id', 'track_name', 'timeline_name', 'source_clips', 'ocf', 'source_in', 'source_out', 'resolution', 'camera', 'stable_key'), row[:10]))}
                              for row in db.execute('SELECT timeline_id, track_name, timeline_name, source_clips, ocf, source_in, source_out, resolution, camera, stable_key '
                                                    'FROM vfx_plates WHERE shot_id = ? ORDER BY track_name, timeline_id', (shot['id'],))]
            for plate in shot['plates']:
                plate['source_clips'] = json.loads(plate['source_clips'])
        return shots

    @staticmethod
    def _summary(record: dict[str, Any], shots: int) -> dict[str, Any]:
        spec = record['spec']
        return {'id': record['id'], 'deliverable_id': record['deliverable_id'], 'project_id': record['project_id'], 'state': record['state'],
                'revision': record['revision'], 'show': (spec.get('show_profile') or {}).get('show'),
                'profile_version': (spec.get('show_profile') or {}).get('version'), 'spec_version': spec.get('version'),
                'kasado': record['kasado'], 'open_items': len(record['missing']), 'shots': shots}

    def list(self, deliverable: str | None = None, state: str | None = None) -> list[dict[str, Any]]:
        with self.registry._transaction() as db:
            ids = [row[0] for row in db.execute('SELECT id FROM packages WHERE kind = ? AND (? IS NULL OR deliverable_id = ?) AND (? IS NULL OR state = ?) ORDER BY rowid',
                                                (KIND, deliverable, deliverable, state, state))]
            found = [self._load(db, package) for package in ids]
            return [self._summary(record, db.execute('SELECT COUNT(*) FROM vfx_shots WHERE package_id = ?', (record['id'],)).fetchone()[0])
                    for record in found if not isinstance(record, Refused)]

    def get(self, package: str) -> dict[str, Any] | Refused:
        with self.registry._transaction() as db:
            record = self._load(db, package)
            if isinstance(record, Refused):
                return record
            record['show_profile'] = record['spec'].get('show_profile')
            record['grants'] = self._grants(db, package)
            return record

    def shots(self, package: str) -> dict[str, Any] | Refused:
        with self.registry._transaction() as db:
            record = self._load(db, package)
            if isinstance(record, Refused):
                return record
            return {'package_id': package, 'shots': self._shots(db, package)}

    def status(self, package: str) -> dict[str, Any] | Refused:
        with self.registry._transaction() as db:
            record = self._load(db, package)
            if isinstance(record, Refused):
                return record
            checklist = record['checklist']
            counts = [{'kind': kind, 'done': sum(1 for i in checklist if i.get('kind', 'handoff') == kind and i['checked_at'] is not None),
                       'open_blocking': len(open_blocking(checklist, kind)),
                       'open_advisory': sum(1 for i in checklist if i.get('kind', 'handoff') == kind and i['checked_at'] is None and not i['blocking'])} for kind in ITEM_KINDS]
            gates = []
            for step in ('pipeline', 'handoff'):
                refusal = gate_refusal(checklist, step)
                gates.append({'step': step, 'open': refusal is not None, 'rule': refusal.rule if refusal else None,
                              'items': open_blocking(checklist, 'mise' if step == 'pipeline' else 'pipeline')})
            by_state = {state: count for state, count in db.execute('SELECT state, COUNT(*) FROM vfx_shots WHERE package_id = ? GROUP BY state ORDER BY state', (package,))}
            plates = db.execute('SELECT COUNT(*) FROM vfx_plates WHERE shot_id IN (SELECT id FROM vfx_shots WHERE package_id = ?)', (package,)).fetchone()[0]
            return {'package_id': package, 'state': record['state'], 'revision': record['revision'], 'kasado': record['kasado'], 'checklist': counts, 'gates': gates,
                    'shots': by_state, 'shot_count': sum(by_state.values()), 'plates': plates, 'grants': self._grants(db, package)}

    def activity(self, package: str, limit: int | None = None) -> dict[str, Any] | Refused:
        if limit is not None and limit < 1:
            return Refused(rule='input', reason='limit must be positive')
        with self.registry._transaction() as db:
            record = self._load(db, package)
            if isinstance(record, Refused):
                return record
            rows = db.execute('SELECT at, actor, action, summary, (SELECT agent FROM activity_agents g WHERE g.activity_id = activity.id) FROM activity WHERE subject_id = ? OR project_id = ? ORDER BY at DESC, id DESC LIMIT ?',
                              (package, package, -1 if limit is None else limit)).fetchall()
            return {'package_id': package, 'entries': [dict(zip(('at', 'actor', 'action', 'summary', 'agent'), row)) for row in rows]}
