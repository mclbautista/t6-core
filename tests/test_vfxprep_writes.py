"""`vfxprep mark|nest|rename` writes (#788): grant and gate first, plan from the agent's reported state, preview then confirm, one apply job."""
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from typing import Any

from t6.ids import EntityKind, T6Id
from t6.persons.person import People
from t6.projects.registry import Registered
from t6.projects.registry.sqlite import AUDIT_AGENT, SqliteProjectRegistry
from t6.preview import PreviewTokens
from t6.integrations.resolve.agent_jobs import ResolveAgentJobs, agent_identity
from t6.verbs import Done, Preview, Refused
from t6.deliverables.vfxprep.plans import stamp_for
from t6.deliverables.vfxprep.writes import VfxprepWrites
from test_person import MemoryRegistry
from test_vfxprep_plans import START, state

PACKAGE = 't6k_' + 'a' * 32
SHOT = 't6f_' + '1' * 32
HOST = 'edit-a'
REF = 'Local/Show/Ep1'
SHOT2 = 't6f_' + '3' * 32
STAMP = stamp_for(PACKAGE, SHOT, 'PL01')


def clipped() -> dict[str, Any]:
    """The reported state with VFX_010's source clip (48 frames, from source frame 100) on V1 under its marker range."""
    reported = state()
    reported['timelines'][0]['tracks']['1'].append({'name': 'A001_C002', 'start': START + 240, 'end': START + 288, 'duration': 48, 'left_offset': 100, 'right_offset': 0})
    return reported


class WritesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.registry = MemoryRegistry()
        self.addCleanup(self.registry.db.close)
        with self.registry._transaction() as db:
            for person in ('owner', 'editor'):
                db.execute("INSERT INTO persons VALUES (?, 'staff', '[]', '[]', NULL, 0, 1)", (person,))
            db.execute("INSERT INTO person_permissions VALUES ('owner', 'admin')")
            self.checklist = [{'text': 'Premiere read checked', 'kind': 'mise', 'blocking': True, 'checked_at': 1.0, 'checked_by': 'owner'}]
            db.execute("INSERT INTO packages VALUES (?, 't6v_x', 'vfx_prep', 'owner', 'x', 'owner', NULL, ?, ?, 'prepared', NULL, 1)",
                       (PACKAGE, json.dumps({'read': {'sequence': 'Ep1_Locked'}}), json.dumps(self.checklist)))
            self.add_shot(db, SHOT, 'VFX_010', 'remove wire', 240, 3, 'read')
        self.tokens = PreviewTokens('signing')
        self.jobs = ResolveAgentJobs(self.registry)
        self.writes = VfxprepWrites(self.registry, self.tokens, People(self.registry, self.tokens), self.jobs)

    @staticmethod
    def add_shot(db: Any, shot: str, code: str, task: str, offset: int, index: int, state: str = 'read', package: str = PACKAGE) -> None:
        record_in = '01:00:%02d:00' % (offset // 24)
        db.execute('INSERT INTO vfx_shots (id, package_id, code, category, task, record_in, record_out, marker_frame, graphic_index, state) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                   (shot, package, code, 'Cleanup', task, record_in, '01:00:%02d:00' % (offset // 24 + 2), START + offset, index, state))

    def plan_job(self, reported: dict[str, Any] | None = None, key: str = 'plan-1') -> int:
        with self.registry._transaction() as db:
            job = self.jobs.enqueue_plan(db, host=HOST, resolve_project=REF, key=key)
        claim = self.jobs.claim(agent_identity(HOST))
        assert claim is not None
        self.jobs.report(job, claim.token, {'resolve_version': '20.2', 'state': reported or state()}, agent_identity(HOST))
        return job

    def values(self, verb: str, plan: int, **extra: Any) -> dict[str, Any]:
        base: dict[str, Any] = {'package': PACKAGE, 'host': HOST, 'resolve_project': REF, 'plan_job': plan, 'turnover': '/Turnover/Ep1'}
        return {**base, **extra}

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
        broken = clipped()
        broken['pool'].clear()
        refused = self.writes.write('nest', self.values('nest', self.plan_job(broken)), actor='owner')
        self.assertEqual(refused.rule if isinstance(refused, Refused) else None, 'source_not_in_pool')

    def test_nest_plan_carries_the_stamp_and_a_plan_job_must_be_finished(self) -> None:
        preview = self.writes.write('nest', self.values('nest', self.plan_job(clipped())), actor='owner')
        assert isinstance(preview, Preview)
        self.assertEqual(preview.plan['operations'][1]['custom_data'], STAMP)
        refused = self.writes.write('nest', self.values('nest', 999), actor='owner')
        self.assertEqual(refused.rule if isinstance(refused, Refused) else None, 'plan_job')

    def test_rename_reads_the_sheet_and_matches_by_stable_key(self) -> None:
        stamp = 't6t_' + '2' * 32
        with self.registry._transaction() as db:
            db.execute('PRAGMA foreign_keys = OFF')
            db.execute("UPDATE vfx_shots SET state = 'nested'")
            db.execute("INSERT INTO vfx_plates (timeline_id, shot_id, track_name, timeline_name, source_clips, stable_key) VALUES (?, ?, 'PL01', 'Old', '[]', ?)",
                       (stamp, SHOT, 'MAIN | PL01 | 01:00:10:00'))
        reported = state()
        reported['timelines'].append({'name': 'Old', 'start_frame': 0, 'start_timecode': '01:00:10:00', 'markers': {'0': {'customData': stamp}}, 'tracks': {}})
        sheet = 'name,stable_key\nVFX,010,New,PL01,MAIN | PL01 | 01:00:10:00\n'
        preview = self.writes.write('rename', self.values('rename', self.plan_job(reported), sheet=sheet), actor='owner')
        assert isinstance(preview, Preview)
        self.assertEqual([(o['timeline'], o['name'][:6] if i == 0 else o['name']) for i, o in enumerate(preview.plan['operations'])], [('Old', 't6tmp-'), (preview.plan['operations'][0]['name'], 'VFX_010_New_PL01')])


class StoredShotTests(WritesTests):
    """mark and nest read the shots `vfxprep read` stored (#788, spec #771): the caller names none."""

    def preview(self, verb: str, reported: dict[str, Any] | None = None, **extra: Any) -> Any:
        return self.writes.write(verb, self.values(verb, self.plan_job(reported, key='plan-' + verb), **extra), actor='owner')

    def test_mark_puts_one_marker_per_stored_shot_and_leaves_out_removed_and_other_packages(self) -> None:
        with self.registry._transaction() as db:
            self.add_shot(db, SHOT2, 'VFX_020', 'cg dove', 480, 4)
            self.add_shot(db, 't6f_' + '4' * 32, 'VFX_030', 'comp', 600, 5, state='removed')
            self.add_shot(db, 't6f_' + '5' * 32, 'VFX_040', 'comp', 720, 6, package='t6k_' + 'b' * 32)
        preview = self.preview('mark')
        assert isinstance(preview, Preview)
        operations = preview.plan['operations']
        self.assertEqual([(o['name'], o['frame'], o['custom_data']) for o in operations],
                         [('VFX_010', 240, '{"t6":"%s"}' % SHOT), ('VFX_020', 480, '{"t6":"%s"}' % SHOT2)])
        self.assertIn('Premiere Ep1_Locked V3 clip #3', operations[0]['note'])  # the sequence and graphics track the read stored

    def test_mark_and_nest_take_no_shots_input(self) -> None:
        from t6.deliverables.vfxprep.verbs import VfxPrepMarkInput, VfxPrepNestInput
        self.assertNotIn('shots', VfxPrepMarkInput.model_fields)
        self.assertNotIn('shots', VfxPrepNestInput.model_fields)

    def test_only_real_t6f_ids_of_this_package_are_marked(self) -> None:
        with self.registry._transaction() as db:
            db.execute("UPDATE vfx_shots SET id = 'not-a-shot-id'")
        refused = self.preview('mark')
        self.assertEqual(refused.rule if isinstance(refused, Refused) else None, 'bad_shot_id')

    def test_no_stored_shots_is_a_named_refusal(self) -> None:
        with self.registry._transaction() as db:
            db.execute("UPDATE vfx_shots SET state = 'removed'")
        for verb in ('mark', 'nest'):
            refused = self.preview(verb, clipped())
            self.assertEqual(refused.rule if isinstance(refused, Refused) else None, 'no_shots')

    def test_nest_builds_one_plate_per_profile_track_from_the_clips_under_the_marker_range(self) -> None:
        reported = clipped()
        reported['pool'].append({'name': 'B001_C001', 'type': 'Video', 'frames': '500', 'resolution': '1920x1080'})
        # the plate starts 6 frames into the clip on V2 (left offset 20), and is cut at the shot's end
        reported['timelines'][0]['tracks']['2'].append({'name': 'B001_C001', 'start': START + 230, 'end': START + 400, 'duration': 170, 'left_offset': 20, 'right_offset': 0})
        reported['timelines'][0]['tracks']['1'].append({'name': 'A001_C002', 'start': START + 900, 'end': START + 950, 'duration': 50, 'left_offset': 0, 'right_offset': 0})
        preview = self.preview('nest', reported)
        assert isinstance(preview, Preview)
        operations = preview.plan['operations']
        self.assertEqual([o['op'] for o in operations], ['timeline.create_nested', 'marker.add', 'timeline.create_nested', 'marker.add'])
        first, _, second, _ = operations
        self.assertEqual((first['name'], first['place'], first['clips'], first['resolution']),
                         ('VFX_010_Cleanup_remove-wire_PL01', {'track': 1, 'record_frame': START + 240}, [{'source': 'A001_C002', 'start_frame': 100, 'end_frame': 149}],
                          {'width': 4096, 'height': 2160}))
        self.assertEqual((second['name'], second['place'], second['clips'], second['resolution']),
                         ('VFX_010_Cleanup_remove-wire_EL01', {'track': 2, 'record_frame': START + 240}, [{'source': 'B001_C001', 'start_frame': 30, 'end_frame': 79}],
                          {'width': 1920, 'height': 1080}))
        self.assertEqual(operations[1]['custom_data'], stamp_for(PACKAGE, SHOT, 'PL01'))
        self.assertEqual(operations[3]['custom_data'], stamp_for(PACKAGE, SHOT, 'EL01'))

    def test_nest_follows_the_show_profiles_track_names(self) -> None:
        with self.registry._transaction() as db:
            db.execute('UPDATE packages SET spec = ?', (json.dumps({'read': {'sequence': 'Ep1_Locked'}, 'show_profile': {'graphics_track': 'V5', 'track_names': {'V4': 'EL02'}}}),))
        reported = clipped()
        reported['timelines'][0]['tracks']['4'] = [{'name': 'A001_C002', 'start': START + 240, 'end': START + 288, 'duration': 48, 'left_offset': 100, 'right_offset': 0}]
        preview = self.preview('nest', reported)
        assert isinstance(preview, Preview)
        self.assertEqual([(o['name'], o['place']['track']) for o in preview.plan['operations'] if o['op'] == 'timeline.create_nested'],
                         [('VFX_010_Cleanup_remove-wire_EL02', 4)])

    def test_mark_uses_the_show_profiles_category_rules_that_read_stored_the_category_with(self) -> None:
        with self.registry._transaction() as db:
            db.execute('UPDATE packages SET spec = ?', (json.dumps({'read': {'sequence': 'Ep1_Locked'}, 'show_profile': {'category_rules': [['Wirework', 'Orange', 'wire']]}}),))
        preview = self.preview('mark')
        assert isinstance(preview, Preview)
        self.assertEqual((preview.plan['operations'][0]['color'], 'Category: Wirework' in preview.plan['operations'][0]['note']), ('Orange', True))

    def test_a_shot_with_no_clip_on_a_profile_track_stops_the_plan(self) -> None:
        refused = self.preview('nest', state())
        self.assertEqual(refused.rule if isinstance(refused, Refused) else None, 'no_clips')


class RecordedPlateTests(WritesTests):
    """A finished apply is recorded: the plates a nest made, the shot states, the new names (#788, spec #771)."""

    def setUp(self) -> None:
        super().setUp()
        self.registry._new_id = lambda: str(T6Id.mint(EntityKind.PROJECT))
        project = self.registry.register(actor='setup', idempotency_key='setup', notion_page_id='project')
        assert isinstance(project, Registered)
        self.project = project.project.id
        with self.registry._transaction() as db:
            db.execute('INSERT INTO deliverables VALUES (?, ?, ?, NULL, NULL, NULL)', ('t6v_x', self.project, 'FTR'))
            db.execute("INSERT INTO media_locations VALUES ('t6m_r', ?, ?, 'resolve-project', ?, 'resolve-project', 1, NULL)", (self.project, self.project, REF))

    def run_apply(self, verb: str, reported: dict[str, Any], validation: dict[str, Any] | None = None, agent: str | None = None, **extra: Any) -> int:
        values = self.values(verb, self.plan_job(reported, key='plan-' + verb), **extra)
        preview = self.writes.write(verb, values, actor='owner', idempotency_key='k-' + verb)
        assert isinstance(preview, Preview)
        token = AUDIT_AGENT.set(agent)  # as the API does while it runs an AI agent's confirm
        try:
            done = self.writes.write(verb, values, actor='owner', idempotency_key='k-' + verb, confirm=preview.token)
        finally:
            AUDIT_AGENT.reset(token)
        assert isinstance(done, Done)
        claim = self.jobs.claim(agent_identity(HOST))
        assert claim is not None
        self.jobs.check(done.result['apply_job'], claim.token, reported, agent_identity(HOST))
        self.jobs.report(done.result['apply_job'], claim.token, {'resolve_version': '20.2', 'restore_point': RecoveryTests.POINT, 'validation': validation or {'ok': True}},
                         agent_identity(HOST))
        return int(done.result['apply_job'])

    def rows(self, sql: str, *args: Any) -> list[tuple[Any, ...]]:
        with self.registry._transaction() as db:
            return [tuple(row) for row in db.execute(sql, args)]

    def test_a_validated_nest_records_the_timeline_and_the_plate(self) -> None:
        self.run_apply('nest', clipped())
        self.assertEqual(self.rows('SELECT id, project_id, resolve_media_id, label, stamp_state FROM timelines'),
                         [(STAMP, self.project, 't6m_r', 'VFX_010_Cleanup_remove-wire_PL01', 'stamped')])
        self.assertEqual(self.rows('SELECT timeline_id, shot_id, track_name, timeline_name, source_clips, resolution, stable_key FROM vfx_plates'),
                         [(STAMP, SHOT, 'PL01', 'VFX_010_Cleanup_remove-wire_PL01', '["A001_C002"]', '4096x2160', 'MAIN | PL01 | 01:00:10:00')])
        self.assertEqual(self.rows('SELECT state FROM vfx_shots'), [('nested',)])

    def test_the_recorded_plates_are_what_rename_and_the_shots_read_see(self) -> None:
        from t6.deliverables.vfxprep.vfxprep import VfxPrepStore
        self.run_apply('nest', clipped())
        found = VfxPrepStore(self.registry, self.tokens).shots(PACKAGE)
        assert isinstance(found, dict)
        (shot,) = found['shots']
        self.assertEqual([p['timeline_name'] for p in shot['plates']], ['VFX_010_Cleanup_remove-wire_PL01'])
        renamed = state()
        renamed['timelines'].append({'name': 'VFX_010_Cleanup_remove-wire_PL01', 'start_frame': 0, 'start_timecode': '01:00:10:00',
                                     'markers': {'0': {'customData': STAMP}}, 'tracks': {}})
        sheet = 'name,stable_key\nVFX,010,Final,PL01,MAIN | PL01 | 01:00:10:00\n'
        self.assertIsInstance(self.writes.write('rename', self.values('rename', self.plan_job(renamed, key='plan-r'), sheet=sheet), actor='owner'), Preview)

    def test_a_validated_mark_moves_the_shot_to_marked(self) -> None:
        self.run_apply('mark', state())
        self.assertEqual(self.rows('SELECT state FROM vfx_shots'), [('marked',)])
        self.assertEqual(self.rows('SELECT COUNT(*) FROM vfx_plates'), [(0,)])

    def test_a_failed_validation_records_nothing(self) -> None:
        self.run_apply('nest', clipped(), validation={'ok': False})
        self.assertEqual(self.rows('SELECT COUNT(*) FROM vfx_plates'), [(0,)])
        self.assertEqual(self.rows('SELECT COUNT(*) FROM timelines'), [(0,)])
        self.assertEqual(self.rows('SELECT state FROM vfx_shots'), [('read',)])

    def test_without_a_resolve_project_location_the_plates_are_left_out_and_the_package_says_so(self) -> None:
        with self.registry._transaction() as db:
            db.execute('DELETE FROM media_locations')
        self.run_apply('nest', clipped())
        self.assertEqual(self.rows('SELECT COUNT(*) FROM vfx_plates'), [(0,)])
        self.assertEqual(self.rows('SELECT state FROM vfx_shots'), [('read',)])
        self.assertEqual([row[0] for row in self.rows("SELECT action FROM audit WHERE project_id = ? AND action LIKE 'vfxprep_plates%'", PACKAGE)], ['vfxprep_plates_unrecorded'])

    def test_a_validated_rename_updates_the_recorded_timeline_names(self) -> None:
        self.run_apply('nest', clipped())
        name = 'VFX_010_Cleanup_remove-wire_PL01'
        renamed = state()
        renamed['timelines'].append({'name': name, 'start_frame': 0, 'start_timecode': '01:00:10:00', 'markers': {'0': {'customData': STAMP}}, 'tracks': {}})
        self.run_apply('rename', renamed, sheet='name,stable_key\nVFX,010,Final,PL01,MAIN | PL01 | 01:00:10:00\n')
        self.assertEqual(self.rows('SELECT timeline_name FROM vfx_plates'), [('VFX_010_Final_PL01',)])

    def test_a_validated_undo_of_a_nest_removes_the_plate_and_returns_the_shot_to_marked(self) -> None:
        job = self.run_apply('nest', clipped())
        name = 'VFX_010_Cleanup_remove-wire_PL01'
        after = clipped()
        after['timelines'].append({'name': name, 'start_frame': 0, 'start_timecode': '01:00:10:00', 'markers': {'0': {'name': 'T6', 'note': 'T6 Timeline stamp', 'customData': STAMP}}, 'tracks': {}})
        after['timelines'][0]['tracks']['1'] = [{'name': name, 'start': START + 240, 'end': START + 288, 'duration': 48, 'left_offset': 0, 'right_offset': 0}]
        self.run_apply('undo', after, apply_job=job)
        self.assertEqual(self.rows('SELECT COUNT(*) FROM vfx_plates'), [(0,)])
        self.assertEqual(self.rows('SELECT COUNT(*) FROM timelines'), [(0,)])
        self.assertEqual(self.rows('SELECT state FROM vfx_shots'), [('marked',)])


class AgentApplyTests(unittest.TestCase):
    """The rows an agent's report writes name the AI agent that queued the apply (#873)."""

    def test_the_recorded_plates_name_the_ai_agent(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        registry: Any = SqliteProjectRegistry(Path(directory.name) / 't6.db')  # the real one: it names the agent
        registry.db = sqlite3.connect(':memory:')  # the fixture closes `db`
        case = RecordedPlateTests()
        with patch(f'{__name__}.MemoryRegistry', return_value=registry):
            case.setUp()
        self.addCleanup(case.doCleanups)
        case.run_apply('nest', clipped(), agent='helper')
        self.assertEqual(case.rows("SELECT actor, (SELECT agent FROM audit_agents g WHERE g.audit_id = audit.id) FROM audit WHERE action = 'vfxprep_plates'"),
                         [(agent_identity(HOST), 'helper')])
        self.assertEqual(case.rows("SELECT (SELECT agent FROM activity_agents g WHERE g.activity_id = activity.id) FROM activity "
                                   "WHERE action = 'vfxprep_plates'"), [('helper',)])


class RecoveryTests(WritesTests):
    """undo, restore and check (#790)."""
    POINT = {'drp': '/T/b/x.drp', 'drt': '/T/b/x.drt', 'otio': '/T/b/x.otio'}

    def applied(self, verb: str = 'mark') -> tuple[int, dict[str, Any]]:
        """Run a mark to the end: preview, confirm, claim, check, report. Returns the apply job and the state after it."""
        plan = self.plan_job()
        values = self.values(verb, plan)
        preview = self.writes.write(verb, values, actor='owner', idempotency_key='k-1')
        assert isinstance(preview, Preview)
        done = self.writes.write(verb, values, actor='owner', idempotency_key='k-1', confirm=preview.token)
        assert isinstance(done, Done)
        job = done.result['apply_job']
        claim = self.jobs.claim(agent_identity(HOST))
        assert claim is not None
        after = state()
        op = preview.plan['operations'][0]
        after['timelines'][0]['markers'][str(op['frame'])] = {'name': op['name'], 'note': op['note'], 'customData': op['custom_data']}
        self.jobs.check(job, claim.token, state(), agent_identity(HOST))
        self.jobs.report(job, claim.token, {'resolve_version': '20.2', 'restore_point': self.POINT, 'validation': {'ok': True}}, agent_identity(HOST))
        return job, after

    def test_undo_previews_the_scoped_reverse_and_queues_one_apply_with_a_restore_folder(self) -> None:
        job, after = self.applied()
        plan = self.plan_job(after, key='plan-2')
        values = {**self.values('undo', plan), 'apply_job': job}
        preview = self.writes.write('undo', values, actor='owner', idempotency_key='k-u')
        assert isinstance(preview, Preview)
        self.assertEqual([o['op'] for o in preview.plan['operations']], ['marker.delete'])
        done = self.writes.write('undo', values, actor='owner', idempotency_key='k-u', confirm=preview.token)
        assert isinstance(done, Done)
        queued = self.jobs.job(done.result['apply_job'])
        assert queued is not None
        self.assertEqual((queued.payload['verb'], queued.payload['turnover']), ('vfxprep_undo', '/Turnover/Ep1'))

    def test_undo_of_a_user_marker_is_nothing_to_do_and_needs_a_grant(self) -> None:
        job, after = self.applied()
        after['timelines'][0]['markers'][list(after['timelines'][0]['markers'])[0]]['customData'] = '{"user":1}'
        values = {**self.values('undo', self.plan_job(after, key='plan-2')), 'apply_job': job}
        refused = self.writes.write('undo', values, actor='owner')
        self.assertEqual(refused.rule if isinstance(refused, Refused) else None, 'nothing_to_do')
        refused = self.writes.write('undo', values, actor='editor')
        self.assertEqual(refused.rule if isinstance(refused, Refused) else None, 'no_grant')

    def test_undo_is_not_stopped_by_an_open_mise_item_and_needs_a_finished_apply_of_the_same_turnover(self) -> None:
        job, after = self.applied()
        with self.registry._transaction() as db:
            db.execute('UPDATE packages SET checklist = ?', (json.dumps([{**self.checklist[0], 'checked_at': None}]),))
        values = {**self.values('undo', self.plan_job(after, key='plan-2')), 'apply_job': job}
        self.assertIsInstance(self.writes.write('undo', values, actor='owner'), Preview)
        for bad in ({'apply_job': 999}, {'turnover': '/Other'}):
            refused = self.writes.write('undo', {**values, **bad}, actor='owner')
            self.assertEqual(refused.rule if isinstance(refused, Refused) else None, 'apply_job')

    def test_restore_is_the_owners_alone_and_uses_the_jobs_restore_point(self) -> None:
        job, after = self.applied()
        with self.registry._transaction() as db:
            db.execute("INSERT INTO vfxprep_grants VALUES ('editor', ?, 'owner', 0, 9e12, NULL, 0)", (PACKAGE,))
        values = {**self.values('restore', self.plan_job(after, key='plan-2')), 'apply_job': job}
        refused = self.writes.write('restore', values, actor='editor')
        self.assertEqual(refused.rule if isinstance(refused, Refused) else None, 'owner_only')
        preview = self.writes.write('restore', values, actor='owner', idempotency_key='k-r')
        assert isinstance(preview, Preview)
        self.assertEqual([o['op'] for o in preview.plan['operations']], ['timeline.rename', 'timeline.import'])
        self.assertEqual(preview.plan['operations'][1]['file'], self.POINT['drt'])
        done = self.writes.write('restore', values, actor='owner', idempotency_key='k-r', confirm=preview.token)
        assert isinstance(done, Done)
        queued = self.jobs.job(done.result['apply_job'])
        assert queued is not None
        self.assertEqual(queued.payload['verb'], 'vfxprep_restore')

    def test_check_ticks_an_item_of_a_vfx_prep_package(self) -> None:
        with self.registry._transaction() as db:
            db.execute('UPDATE packages SET checklist = ?', (json.dumps([{**self.checklist[0], 'text': 'Picture checked', 'kind': 'pipeline', 'blocking': True, 'checked_at': None}]),))
        self.registry._new_id = lambda: str(T6Id.mint(EntityKind.PROJECT))
        project = self.registry.register(actor='setup', idempotency_key='setup', notion_page_id='project')
        assert isinstance(project, Registered)
        with self.registry._transaction() as db:
            db.execute('INSERT INTO deliverables VALUES (?, ?, ?, NULL, NULL, NULL)', ('t6v_x', project.project.id, 'FTR'))
        values = {'package': PACKAGE, 'item': 'Picture checked'}
        preview = self.writes.check(values, actor='editor', idempotency_key='k-c')
        assert isinstance(preview, Preview)
        done = self.writes.check(values, actor='editor', idempotency_key='k-c', confirm=preview.token)
        self.assertIsInstance(done, Done)
        with self.registry._transaction() as db:
            self.assertEqual(json.loads(db.execute('SELECT checklist FROM packages').fetchone()[0])[0]['checked_by'], 'editor')
        with self.registry._transaction() as db:
            db.execute("UPDATE packages SET kind = 'other'")
        refused = self.writes.check({'package': PACKAGE, 'item': 'x'}, actor='editor')
        self.assertEqual(refused.rule if isinstance(refused, Refused) else None, 'package')


if __name__ == '__main__':
    unittest.main()
