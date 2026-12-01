"""`vfxprep prepare` and the reads list, get, activity, status and shots (#785, spec #771)."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_person import MemoryRegistry
from t6.ids import EntityKind, T6Id
from t6.mcp import MCPServer
from t6.notion.testing import FakeNotion, package_spec_properties
from t6.person import People
from t6.preview import PreviewTokens
from t6.verbs import (Done, Outcome, Preview, Refused, VERBS, VfxprepActivityOutput, VfxprepGetOutput, VfxprepListOutput,
                      VfxprepPrepareInput, VfxprepShotsOutput, VfxprepStatusOutput, catalogue, invoke)
from t6.verbs import VfxprepActivityInput, VfxprepGetInput, VfxprepListInput, VfxprepShotsInput, VfxprepStatusInput

T0 = 1_800_000_000.0
SHOT = str(T6Id.mint(EntityKind.VFX_SHOT))
STAMP = str(T6Id.mint(EntityKind.TIMELINE))


class VfxprepVerbTests(unittest.TestCase):
    def setUp(self) -> None:
        env = patch.dict('os.environ', {'T6_PREVIEW_SIGNING_KEY': 'secret'})
        env.start()
        self.addCleanup(env.stop)
        self.registry = MemoryRegistry()
        self.addCleanup(self.registry.db.close)
        self.registry._clock = lambda: T0
        with self.registry._transaction() as db:
            for person in ('owner', 'editor'):
                db.execute("INSERT INTO persons VALUES (?, 'staff', '[]', '[]', NULL, 0, 1)", (person,))
            db.execute("INSERT INTO person_permissions VALUES ('owner', 'admin')")
            db.execute("INSERT INTO projects VALUES ('proj', 1, 'SHOW', 'SHOW', 'in', 0)")
            db.execute("INSERT INTO deliverables VALUES ('cut', 'proj', 'FTR', NULL, NULL, NULL)")
            db.execute("INSERT INTO deliverables VALUES ('other', 'proj', 'EP2', NULL, NULL, NULL)")
        self.people = People(self.registry, PreviewTokens('secret'))
        self.fake = FakeNotion()
        self.fake.add_snapshot_data_source('specs', 'package_specs')
        self.fake.add_page('specs', package_spec_properties(
            package_kind='vfx_prep', version='3', advisory_items=('mise: Notes',),
            blocking_items=('mise: Project file copied', 'pipeline: Plates nested', 'handoff: Sheet sent')))
        notion = self.fake.client()
        self.addCleanup(notion.close)
        self.notion = notion
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.sources = Path(directory.name) / 'sources.json'
        self.sources.write_text(json.dumps({'package_specs': {'id': 'specs'}}), encoding='utf-8')

    def verb(self, name: str):  # type: ignore[no-untyped-def]
        return next(v for v in VERBS if (v.noun, v.verb) == ('vfxprep', name))

    def call(self, name: str, inputs, actor: str = 'owner') -> Outcome:  # type: ignore[no-untyped-def]
        return invoke(self.verb(name), inputs, actor=actor, people=self.people, open_notion=lambda _: None, notion_source=self.notion)

    def prepare(self, key: str = 'k', deliverable: str = 'cut') -> str:
        inputs = VfxprepPrepareInput(deliverable=deliverable, to='Vendor', recipient='editor', data_sources=self.sources, idempotency_key=key)
        preview = self.call('prepare', inputs)
        assert isinstance(preview, Preview)
        done = self.call('prepare', inputs.model_copy(update={'confirm': preview.token}))
        assert isinstance(done, Done)
        return str(done.result['package_id'])

    def test_prepare_is_preview_then_confirm_and_makes_a_vfx_prep_package(self) -> None:
        inputs = VfxprepPrepareInput(deliverable='cut', to='Vendor', recipient='editor', data_sources=self.sources, idempotency_key='k')
        preview = self.call('prepare', inputs)
        assert isinstance(preview, Preview)
        self.assertEqual((preview.plan['kind'], preview.plan['deliverable']), ('vfx_prep', 'cut'))
        self.assertEqual(self.registry.db.execute('SELECT COUNT(*) FROM packages').fetchone()[0], 0)
        done = self.call('prepare', inputs.model_copy(update={'confirm': preview.token}))
        assert isinstance(done, Done)
        row = self.registry.db.execute('SELECT kind, deliverable_id, spec, checklist FROM packages').fetchone()
        self.assertEqual(row[:2], ('vfx_prep', 'cut'))
        self.assertIn('profile', json.loads(row[2]))
        self.assertEqual([(i['text'], i['kind']) for i in json.loads(row[3])],
                         [('Notes', 'mise'), ('Project file copied', 'mise'), ('Plates nested', 'pipeline'), ('Sheet sent', 'handoff')])

    def test_prepare_is_the_owners(self) -> None:
        refused = self.call('prepare', VfxprepPrepareInput(deliverable='cut', to='Vendor', recipient='editor', data_sources=self.sources), actor='editor')
        assert isinstance(refused, Refused)
        self.assertEqual(refused.rule, 'permission')

    def test_the_reads_return_typed_models(self) -> None:
        package = self.prepare()
        self.prepare('k2', 'other')
        with self.registry._transaction() as db:
            db.execute("INSERT INTO packages VALUES ('del1', 'cut', 'delivery', 'owner', 'x', 'client', NULL, '{}', '[]', 'prepared', NULL, 1)")
            db.execute("INSERT INTO vfx_shots VALUES (?, ?, 'VFX010', 'CLEANUP', 'remove boom', '01:00:10:00', '01:00:14:00', 86400, 3, 'marked')", (SHOT, package))
        listing = self.call('list', VfxprepListInput(), actor='editor')
        assert isinstance(listing, Done)
        found = VfxprepListOutput.model_validate(listing.result)
        self.assertEqual(len(found.packages), 2)
        only = self.call('list', VfxprepListInput(deliverable='cut'), actor='editor')
        assert isinstance(only, Done)
        self.assertEqual([p.id for p in VfxprepListOutput.model_validate(only.result).packages], [package])
        got = self.call('get', VfxprepGetInput(package=package), actor='editor')
        assert isinstance(got, Done)
        record = VfxprepGetOutput.model_validate(got.result).package
        self.assertEqual((record.id, record.state, record.spec_version, record.kasado), (package, 'prepared', '3', False))
        self.assertTrue(record.profile)
        self.assertEqual([i.kind for i in record.checklist], ['mise', 'mise', 'pipeline', 'handoff'])
        refused = self.call('get', VfxprepGetInput(package='del1'), actor='editor')
        assert isinstance(refused, Refused)
        self.assertEqual(refused.rule, 'package')

    def test_activity_lists_the_package_entries_newest_first(self) -> None:
        package = self.prepare()
        with self.registry._transaction() as db:
            db.execute("INSERT INTO activity (project_id, subject_id, at, actor, action, summary) VALUES ('proj', ?, ?, 'owner', 'package_grant', 'Write grant for editor')", (package, T0 + 5))
            db.execute("INSERT INTO activity (project_id, subject_id, at, actor, action, summary) VALUES ('proj', 'elsewhere', ?, 'owner', 'x', 'not this one')", (T0 + 6,))
        outcome = self.call('activity', VfxprepActivityInput(package=package), actor='editor')
        assert isinstance(outcome, Done)
        entries = VfxprepActivityOutput.model_validate(outcome.result).entries
        self.assertEqual([e.action for e in entries], ['package_grant', 'package_prepare'])

    def test_status_shows_the_gates_shots_and_live_grants(self) -> None:
        package = self.prepare()
        with self.registry._transaction() as db:
            db.execute("INSERT INTO vfx_shots VALUES (?, ?, 'VFX010', 'CLEANUP', 'remove boom', '01:00:10:00', '01:00:14:00', 86400, 3, 'marked')", (SHOT, package))
            db.execute("INSERT INTO vfxprep_grants (person_id, package_id, granted_by, granted_at, expires_at) VALUES ('editor', ?, 'owner', ?, ?)", (package, T0 - 10, T0 + 3600))
        outcome = self.call('status', VfxprepStatusInput(package=package), actor='editor')
        assert isinstance(outcome, Done)
        status = VfxprepStatusOutput.model_validate(outcome.result)
        self.assertEqual(status.state, 'prepared')
        self.assertEqual(status.open_blocking, {'mise': ['Project file copied'], 'pipeline': ['Plates nested'], 'handoff': ['Sheet sent']})
        self.assertEqual((status.pipeline_stopped, status.handoff_stopped), (True, True))
        self.assertEqual(status.shots, {'marked': 1})
        self.assertEqual([g.person_id for g in status.grants], ['editor'])

    def test_status_after_the_mise_is_ticked_opens_the_pipeline(self) -> None:
        package = self.prepare()
        from t6.package import PackageStore
        store = PackageStore(self.registry, PreviewTokens('secret'))
        values = {'package': package, 'item': 'Project file copied'}
        preview = store.write('check', values, actor='owner', idempotency_key='c')
        assert isinstance(preview, Preview)
        store.write('check', values, actor='owner', idempotency_key='c', confirm=preview.token)
        outcome = self.call('status', VfxprepStatusInput(package=package))
        assert isinstance(outcome, Done)
        status = VfxprepStatusOutput.model_validate(outcome.result)
        self.assertEqual((status.pipeline_stopped, status.handoff_stopped), (False, True))

    def test_shots_come_with_their_plates(self) -> None:
        package = self.prepare()
        with self.registry._transaction() as db:
            db.execute("INSERT INTO vfx_shots VALUES (?, ?, 'VFX010', 'CLEANUP', 'remove boom', '01:00:10:00', '01:00:14:00', 86400, 3, 'marked')", (SHOT, package))
            db.execute("INSERT INTO media_locations VALUES ('media', 'proj', 'proj', 'resolve-project', 'x', 'resolve-project', 1, NULL)")
            db.execute("INSERT INTO timelines (id, project_id, resolve_media_id, label) VALUES (?, 'proj', 'media', 'VFX010_PL01')", (STAMP,))
            db.execute('INSERT INTO vfx_plates VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                       (STAMP, SHOT, 'PL01', 'VFX010_PL01', '[]', 'A001C002', '01:00:00:00', '01:00:04:00', '4096x2160', 'Venice 2', 'main | PL01 | 01:00:10:00'))
        outcome = self.call('shots', VfxprepShotsInput(package=package), actor='editor')
        assert isinstance(outcome, Done)
        shots = VfxprepShotsOutput.model_validate(outcome.result).shots
        self.assertEqual([(s.id, s.shot_code, s.state) for s in shots], [(SHOT, 'VFX010', 'marked')])
        plate, = shots[0].plates
        self.assertEqual((plate.timeline_id, plate.track_name, plate.stable_key, plate.resolution), (STAMP, 'PL01', 'main | PL01 | 01:00:10:00', '4096x2160'))

    def test_the_read_only_verbs_are_in_the_catalogue_and_the_mcp_tools(self) -> None:
        entries = {e['verb']: e for e in catalogue() if e['noun'] == 'vfxprep'}
        self.assertEqual({v for v, e in entries.items() if e['read_only']}, {'list', 'get', 'activity', 'status', 'shots'})
        self.assertFalse(entries['prepare']['read_only'])
        tools = {t['name'] for t in MCPServer(None).tools()}
        self.assertEqual({t for t in tools if t.startswith('vfxprep')}, {f'vfxprep__{v}' for v in ('list', 'get', 'activity', 'status', 'shots')})


if __name__ == '__main__':
    unittest.main()
