"""`vfxprep mark|nest|rename` writes (#788): grant and gate first, plan from the agent's reported state, preview then confirm, one apply job."""
import json
import unittest
from typing import Any

from t6.person import People
from t6.preview import PreviewTokens
from t6.resolve.agent_jobs import ResolveAgentJobs, agent_identity
from t6.verbs import Done, Preview, Refused
from t6.vfxprep_plans import stamp_for
from t6.vfxprep_writes import VfxprepWrites
from test_person import MemoryRegistry
from test_vfxprep_plans import START, state

PACKAGE = 't6k_' + 'a' * 32
SHOT = 't6f_' + '1' * 32
HOST = 'edit-a'
REF = 'Local/Show/Ep1'
SHOT_INPUT = {'id': SHOT, 'code': 'VFX_010', 'task': 'remove wire', 'record_in': '01:00:10:00', 'marker_frame': START + 240, 'sequence': 'Ep1_Locked',
              'graphic_index': 3, 'track': 'V1', 'plates': [{'track_name': 'PL01', 'resolution': '4096x2160', 'clips': [{'source': 'A001_C002', 'start_frame': 100, 'end_frame': 148}]}]}


class WritesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.registry = MemoryRegistry()
        self.addCleanup(self.registry.db.close)
        with self.registry._transaction() as db:
            for person in ('owner', 'editor'):
                db.execute("INSERT INTO persons VALUES (?, 'staff', '[]', '[]', NULL, 0, 1)", (person,))
            db.execute("INSERT INTO person_permissions VALUES ('owner', 'admin')")
            self.checklist = [{'text': 'Premiere read checked', 'kind': 'mise', 'blocking': True, 'checked_at': 1.0, 'checked_by': 'owner'}]
            db.execute("INSERT INTO packages VALUES (?, 't6v_x', 'vfx_prep', 'owner', 'x', 'owner', NULL, '{}', ?, 'prepared', NULL, 1)", (PACKAGE, json.dumps(self.checklist)))
        self.tokens = PreviewTokens('signing')
        self.jobs = ResolveAgentJobs(self.registry)
        self.writes = VfxprepWrites(self.registry, self.tokens, People(self.registry, self.tokens), self.jobs)

    def plan_job(self, reported: dict[str, Any] | None = None, key: str = 'plan-1') -> int:
        with self.registry._transaction() as db:
            job = self.jobs.enqueue_plan(db, host=HOST, resolve_project=REF, key=key)
        claim = self.jobs.claim(agent_identity(HOST))
        assert claim is not None
        self.jobs.report(job, claim.token, {'resolve_version': '20.2', 'state': reported or state()}, agent_identity(HOST))
        return job

    def values(self, verb: str, plan: int, **extra: Any) -> dict[str, Any]:
        base: dict[str, Any] = {'package': PACKAGE, 'host': HOST, 'resolve_project': REF, 'plan_job': plan, 'turnover': '/Turnover/Ep1'}
        return {**base, **({'shots': [SHOT_INPUT]} if verb != 'rename' else {}), **extra}

    def test_preview_then_confirm_queues_one_apply_with_the_fingerprint(self) -> None:
        plan = self.plan_job()
        values = {**self.values('mark', plan)}
        preview = self.writes.write('mark', values, actor='owner', idempotency_key='k-mark')
        self.assertIsInstance(preview, Preview)
        assert isinstance(preview, Preview)
        self.assertEqual(preview.plan['operations'][0]['op'], 'marker.add')
        self.assertIsNone(self.apply_jobs())
        done = self.writes.write('mark', values, actor='owner', idempotency_key='k-mark', confirm=preview.token)
        self.assertIsInstance(done, Done)
        assert isinstance(done, Done)
        job = self.jobs.job(done.result['apply_job'])
        assert job is not None
        self.assertEqual((job.payload['fingerprint'], job.payload['verb'], job.payload['operations']), (preview.plan['fingerprint'], 'vfxprep_mark', preview.plan['operations']))
        again = self.writes.write('mark', values, actor='owner', idempotency_key='k-mark', confirm=preview.token)
        assert isinstance(again, Done)
        self.assertEqual(again.result['apply_job'], done.result['apply_job'])

    def apply_jobs(self) -> int | None:
        with self.registry._transaction() as db:
            row = db.execute("SELECT id FROM internal_jobs WHERE kind = 'resolve.apply'").fetchone()
        return None if row is None else int(row[0])

    def test_no_grant_stops_preview_and_confirm(self) -> None:
        values = self.values('mark', self.plan_job())
        refused = self.writes.write('mark', values, actor='editor')
        self.assertEqual((refused.rule if isinstance(refused, Refused) else None), 'no_grant')
        self.assertIsNone(self.apply_jobs())

    def test_open_blocking_mise_item_stops_the_write(self) -> None:
        with self.registry._transaction() as db:
            db.execute('UPDATE packages SET checklist = ?', (json.dumps([{**self.checklist[0], 'checked_at': None}]),))
        refused = self.writes.write('mark', self.values('mark', self.plan_job()), actor='owner')
        self.assertEqual(refused.rule if isinstance(refused, Refused) else None, 'mise_open')

    def test_uncovered_case_is_a_named_refusal(self) -> None:
        broken = state()
        broken['pool'].clear()
        refused = self.writes.write('nest', self.values('nest', self.plan_job(broken)), actor='owner')
        self.assertEqual(refused.rule if isinstance(refused, Refused) else None, 'source_not_in_pool')

    def test_nest_plan_carries_the_stamp_and_a_plan_job_must_be_finished(self) -> None:
        preview = self.writes.write('nest', self.values('nest', self.plan_job()), actor='owner')
        assert isinstance(preview, Preview)
        self.assertEqual(preview.plan['operations'][1]['custom_data'], stamp_for(PACKAGE, SHOT, 'PL01'))
        refused = self.writes.write('nest', self.values('nest', 999), actor='owner')
        self.assertEqual(refused.rule if isinstance(refused, Refused) else None, 'plan_job')

    def test_rename_reads_the_sheet_and_matches_by_stable_key(self) -> None:
        stamp = 't6t_' + '2' * 32
        with self.registry._transaction() as db:
            db.execute('PRAGMA foreign_keys = OFF')
            db.execute("INSERT INTO vfx_shots (id, package_id, code, state) VALUES (?, ?, 'VFX_010', 'nested')", (SHOT, PACKAGE))
            db.execute("INSERT INTO vfx_plates (timeline_id, shot_id, track_name, timeline_name, source_clips, stable_key) VALUES (?, ?, 'PL01', 'Old', '[]', ?)",
                       (stamp, SHOT, 'MAIN | PL01 | 01:00:10:00'))
        reported = state()
        reported['timelines'].append({'name': 'Old', 'start_frame': 0, 'start_timecode': '01:00:10:00', 'markers': {'0': {'customData': stamp}}, 'tracks': {}})
        sheet = 'name,stable_key\nVFX,010,New,PL01,MAIN | PL01 | 01:00:10:00\n'
        preview = self.writes.write('rename', self.values('rename', self.plan_job(reported), sheet=sheet), actor='owner')
        assert isinstance(preview, Preview)
        self.assertEqual([(o['timeline'], o['name'][:6] if i == 0 else o['name']) for i, o in enumerate(preview.plan['operations'])], [('Old', 't6tmp-'), (preview.plan['operations'][0]['name'], 'VFX_010_New_PL01')])


if __name__ == '__main__':
    unittest.main()
