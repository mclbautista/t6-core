"""vfxprep reads over `vfx_prep` Packages, their shots and plates (spec #771, #785). Read-only."""
from __future__ import annotations

from typing import Any

from t6.package import PackageStore, gate_refusal, open_blocking
from t6.registry.sqlite import SqliteProjectRegistry, record_expired_grants

KINDS = ('mise', 'pipeline', 'handoff')


class VfxprepReads:
    def __init__(self, registry: SqliteProjectRegistry) -> None:
        self.registry = registry

    @staticmethod
    def _package(db: Any, package: str) -> dict[str, Any] | None:
        row = db.execute("SELECT p.*, d.project_id FROM packages p JOIN deliverables d ON d.id = p.deliverable_id WHERE p.id = ? AND p.kind = 'vfx_prep'", (package,)).fetchone()
        if not row:
            return None
        record = PackageStore._record(row[:12])
        record['project_id'] = row[12]
        return record

    def packages(self, deliverable: str | None = None) -> list[dict[str, Any]]:
        with self.registry._transaction() as db:
            rows = db.execute("SELECT id FROM packages WHERE kind = 'vfx_prep' AND (? IS NULL OR deliverable_id = ?) ORDER BY rowid", (deliverable, deliverable)).fetchall()
            return [record for (package,) in rows if (record := self._package(db, package))]

    def get(self, package: str) -> dict[str, Any] | None:
        with self.registry._transaction() as db:
            return self._package(db, package)

    def activity(self, package: str) -> list[dict[str, Any]] | None:
        with self.registry._transaction() as db:
            if not self._package(db, package):
                return None
            record_expired_grants(db, self.registry._clock())
            rows = db.execute('SELECT at, actor, action, summary FROM activity WHERE subject_id = ? ORDER BY at DESC, id DESC', (package,)).fetchall()
        return [dict(zip(('at', 'actor', 'action', 'summary'), row)) for row in rows]

    def status(self, package: str) -> dict[str, Any] | None:
        with self.registry._transaction() as db:
            record = self._package(db, package)
            if not record:
                return None
            now = self.registry._clock()
            record_expired_grants(db, now)
            shots = dict(db.execute('SELECT state, COUNT(*) FROM vfx_shots WHERE package_id = ? GROUP BY state', (package,)).fetchall())
            plates = db.execute('SELECT COUNT(*) FROM vfx_plates p JOIN vfx_shots s ON s.id = p.shot_id WHERE s.package_id = ?', (package,)).fetchone()[0]
            grants = db.execute('SELECT person_id, expires_at FROM vfxprep_grants WHERE package_id = ? AND ended_at IS NULL AND expires_at > ? ORDER BY id', (package, now)).fetchall()
        checklist = record['checklist']
        return {'package': package, 'state': record['state'], 'kasado': record['kasado'],
                'open_blocking': {kind: open_blocking(checklist, kind) for kind in KINDS},
                'pipeline_stopped': gate_refusal(checklist, 'pipeline') is not None,
                'handoff_stopped': gate_refusal(checklist, 'handoff') is not None,
                'shots': shots, 'plates': plates, 'grants': [{'person_id': p, 'expires_at': at} for p, at in grants]}

    def shots(self, package: str) -> list[dict[str, Any]] | None:
        with self.registry._transaction() as db:
            if not self._package(db, package):
                return None
            shots = db.execute('SELECT id, shot_code, category, task, record_in, record_out, marker_frame, graphic_index, state FROM vfx_shots WHERE package_id = ? ORDER BY record_in, shot_code', (package,)).fetchall()
            result = []
            for shot in shots:
                plates = db.execute('SELECT timeline_id, track_name, timeline_name, ocf, source_in, source_out, resolution, camera, stable_key FROM vfx_plates WHERE shot_id = ? ORDER BY track_name', (shot[0],)).fetchall()
                result.append({**dict(zip(('id', 'shot_code', 'category', 'task', 'record_in', 'record_out', 'marker_frame', 'graphic_index', 'state'), shot)),
                               'plates': [dict(zip(('timeline_id', 'track_name', 'timeline_name', 'ocf', 'source_in', 'source_out', 'resolution', 'camera', 'stable_key'), plate)) for plate in plates]})
            return result
