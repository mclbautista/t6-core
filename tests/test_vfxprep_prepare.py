"""vfxprep prepare and the reads (t6-core#785): preview then confirm, typed reads, MCP tools."""
from __future__ import annotations

import io
import json
import os
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import patch

from cli_api_fake import client_patch
from t6.apps.cli import main
from t6.ids import EntityKind, T6Id
from t6.apps.mcp import MCPServer
from t6.integrations.notion.package_specs import ChecklistItem, PackageSpecReader
from t6.integrations.notion.testing import FakeNotion, package_spec_properties, show_profile_properties
from t6.deliverables.package import PackageStore
from t6.persons.person import People
from t6.preview import PreviewTokens
from t6.projects.registry import Registered
from t6.verbs import VERBS, catalogue
from t6.deliverables.vfxprep.verbs import (VfxPrepActivityOutput, VfxPrepGetOutput, VfxPrepListOutput, VfxPrepShotsOutput, VfxPrepStatusOutput)
from test_person import MemoryRegistry

NOW = 1_800_000_000.0
TIMELINE = 't6t_' + '2' * 32


class VfxPrepPrepareTests(unittest.TestCase):
    def setUp(self) -> None:
        self.registry = MemoryRegistry()
        self.registry._clock = lambda: NOW
        self.addCleanup(self.registry.db.close)
        self.registry._new_id = lambda: str(T6Id.mint(EntityKind.PROJECT))
        project = self.registry.register(actor='setup', idempotency_key='setup', notion_page_id='project')
        assert isinstance(project, Registered)
        self.project = project.project.id
        with self.registry._transaction() as db:
            for person in ('owner', 'editor', 'outsider'):
                db.execute("INSERT INTO persons VALUES (?, 'staff', '[]', '[]', NULL, 0, 1)", (person,))
            db.execute("INSERT INTO person_permissions VALUES ('owner', 'admin')")
            db.execute('INSERT INTO deliverables VALUES (?, ?, ?, NULL, NULL, NULL)', ('t6v_cut1', self.project, 'FTR'))
            db.execute('INSERT INTO deliverables VALUES (?, ?, ?, NULL, NULL, NULL)', ('t6v_cut2', self.project, 'FTR2'))
        self.fake = FakeNotion()
        self.fake.add_snapshot_data_source('specs', 'package_specs')
        self.fake.add_snapshot_data_source('profiles', 'show_profiles')
        self.fake.add_page('specs', package_spec_properties(
            package_kind='vfx_prep', version='4', advisory_items=('mise: Notes read', 'pipeline: Shots nested'),
            blocking_items=('mise: Premiere copy saved', 'mise: Media linked', 'pipeline: Plates renamed', 'Vendor sheet sent')))
        self.fake.add_page('profiles', show_profile_properties(show='SHW', version='7', frame_rate=25))
        self.notion = self.fake.client()
        self.addCleanup(self.notion.close)
        self.people = People(self.registry, PreviewTokens('test'))
        self.store = None
        self.sources = Path(self._dir()) / 'sources.json'
        self.sources.write_text(json.dumps({'package_specs': {'id': 'specs'}, 'show_profiles': {'id': 'profiles'}}))

    def _dir(self) -> str:
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        return directory.name

    def command(self, actor: str, *args: str) -> dict[str, Any]:
        out = io.StringIO()
        env = {'T6_PREVIEW_SIGNING_KEY': 'test', 'T6_PERSON_ID': actor, 'T6_NOTION_TOKEN': 'x'}
        with patch.dict(os.environ, env, clear=True), patch('t6.projects.registry.SqliteProjectRegistry', return_value=self.registry), \
             patch('t6.apps.cli._open_registry', return_value=self.registry), client_patch(lambda _token: self.fake.client()), \
             redirect_stdout(out), redirect_stderr(io.StringIO()):
            main(list(args))
        return json.loads(out.getvalue())  # type: ignore[no-any-return]

    def prepare(self, deliverable: str = 't6v_cut1', actor: str = 'owner', key: str = 'k1', show: str = 'SHW') -> dict[str, Any]:
        base = ('vfxprep', 'prepare', '--deliverable', deliverable, '--show', show, '--data-sources', str(self.sources))
        preview = self.command(actor, *base, '--idempotency-key', key)
        if preview['outcome'] != 'preview':
            return preview
        return self.command(actor, *base, '--idempotency-key', key, '--confirm', preview['token'])

    def package(self) -> str:
        done = self.prepare()
        self.assertEqual(done['outcome'], 'done', done)
        return str(done['result']['package_id'])

    # -- prepare -------------------------------------------------------------------------------------------------------------

    def test_prepare_previews_then_makes_a_vfx_prep_package_with_the_mise_checklist_and_profile(self) -> None:
        base = ('vfxprep', 'prepare', '--deliverable', 't6v_cut1', '--show', 'SHW', '--data-sources', str(self.sources))
        preview = self.command('owner', *base, '--idempotency-key', 'a')
        self.assertEqual(preview['outcome'], 'preview')
        self.assertEqual(preview['plan']['spec']['show_profile']['version'], '7')
        with self.registry._transaction() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM packages').fetchone()[0], 0)
        done = self.command('owner', *base, '--idempotency-key', 'a', '--confirm', preview['token'])
        self.assertEqual(done['outcome'], 'done')
        package = done['result']['package_id']
        self.assertTrue(package.startswith('t6k_'))
        record = PackageStore(self.registry, PreviewTokens('test')).get(package)
        assert record is not None
        self.assertEqual((record['kind'], record['state'], record['spec']['version']), ('vfx_prep', 'prepared', '4'))
        self.assertEqual([(i['text'], i['kind'], i['blocking']) for i in record['checklist']],
                         [('Notes read', 'mise', False), ('Shots nested', 'pipeline', False), ('Premiere copy saved', 'mise', True),
                          ('Media linked', 'mise', True), ('Plates renamed', 'pipeline', True), ('Vendor sheet sent', 'handoff', True)])
        self.assertEqual(record['spec']['show_profile']['frame_rate'], 25.0)

    def test_a_confirm_retry_with_the_same_key_returns_the_first_result(self) -> None:
        first = self.prepare(key='same')
        again = self.command('owner', 'vfxprep', 'prepare', '--deliverable', 't6v_cut1', '--show', 'SHW', '--data-sources', str(self.sources),
                             '--idempotency-key', 'same')
        self.assertEqual(again['outcome'], 'preview')
        redo = self.command('owner', 'vfxprep', 'prepare', '--deliverable', 't6v_cut1', '--show', 'SHW', '--data-sources', str(self.sources),
                            '--idempotency-key', 'same', '--confirm', again['token'])
        self.assertEqual(redo, first)
        self.assertEqual(len(self.command('owner', 'vfxprep', 'list')['result']['packages']), 1)

    def test_only_the_owner_prepares_and_a_grant_does_not_help(self) -> None:
        refused = self.prepare(actor='editor')
        self.assertEqual((refused['outcome'], refused['rule']), ('refused', 'permission'))
        with self.registry._transaction() as db:
            db.execute("INSERT INTO person_permissions VALUES ('editor', 'operator')")
        self.assertEqual(self.prepare(actor='editor')['rule'], 'permission')

    def test_one_package_per_deliverable_and_a_second_cut_is_its_own(self) -> None:
        self.package()
        again = self.prepare(key='k2')
        self.assertEqual((again['outcome'], again['rule']), ('refused', 'exists'))
        self.assertEqual(self.prepare('t6v_cut2', key='k3')['outcome'], 'done')

    def test_a_missing_deliverable_or_spec_or_show_is_refused(self) -> None:
        self.assertEqual(self.prepare('t6v_none')['rule'], 'deliverable')
        for page in list(self.fake._pages.values()):
            if 'Package kind' in page['properties']:
                page['archived'] = True
        self.assertEqual(self.prepare()['rule'], 'spec')
        out = self.command('owner', 'vfxprep', 'prepare', '--deliverable', 't6v_cut1', '--show', ' ', '--data-sources', str(self.sources))
        self.assertEqual(out['rule'], 'input')

    def test_prepare_needs_data_sources(self) -> None:
        out = self.command('owner', 'vfxprep', 'prepare', '--deliverable', 't6v_cut1', '--show', 'SHW')
        self.assertEqual((out['outcome'], out['rule']), ('refused', 'config'))

    # -- reads ---------------------------------------------------------------------------------------------------------------

    def add_shot(self, package: str, code: str, record_in: str, plates: tuple[str, ...] = ('PL01',)) -> str:
        shot = str(T6Id.mint(EntityKind.VFX_SHOT))
        with self.registry._transaction() as db:
            db.execute("INSERT INTO vfx_shots (id, package_id, code, category, task, record_in, record_out, marker_frame, graphic_index, state) "
                       "VALUES (?, ?, ?, 'cleanup', 'remove wire', ?, '01:00:12:00', 86640, 3, 'marked')", (shot, package, code, record_in))
            for track in plates:
                timeline = str(T6Id.mint(EntityKind.TIMELINE))
                db.execute("INSERT INTO vfx_plates (timeline_id, shot_id, track_name, timeline_name, source_clips, ocf, source_in, source_out, resolution, camera, stable_key) "
                           "VALUES (?, ?, ?, ?, '[\"A001\"]', 'A001_C002', '01:00:00:00', '01:00:03:00', '4096x2160', 'A', ?)",
                           (timeline, shot, track, f'{code}_{track}', f'MAIN|{track}|{record_in}'))
        return shot

    def test_reads_return_typed_models(self) -> None:
        package = self.package()
        self.add_shot(package, 'VFX_020', '01:00:20:00', ('PL01', 'EL01'))
        self.add_shot(package, 'VFX_010', '01:00:10:00')
        listed = VfxPrepListOutput.model_validate(self.command('owner', 'vfxprep', 'list')['result'])
        self.assertEqual([(p.id, p.show, p.profile_version, p.spec_version, p.shots, p.state) for p in listed.packages], [(package, 'SHW', '7', '4', 2, 'prepared')])
        self.assertEqual(self.command('owner', 'vfxprep', 'list', '--deliverable', 't6v_cut2')['result']['packages'], [])
        got = VfxPrepGetOutput.model_validate(self.command('owner', 'vfxprep', 'get', '--package', package)['result']).package
        self.assertEqual((got.kind, got.state, got.kasado, got.deliverable_id, got.project_id), ('vfx_prep', 'prepared', False, 't6v_cut1', self.project))
        self.assertEqual([i.kind for i in got.checklist][:3], ['mise', 'pipeline', 'mise'])
        assert got.show_profile is not None
        self.assertEqual(got.show_profile['version'], '7')
        shots = VfxPrepShotsOutput.model_validate(self.command('owner', 'vfxprep', 'shots', '--package', package)['result'])
        self.assertEqual([s.code for s in shots.shots], ['VFX_010', 'VFX_020'])
        self.assertEqual([(p.track_name, p.source_clips, p.stable_key) for p in shots.shots[1].plates],
                         [('EL01', ['A001'], 'MAIN|EL01|01:00:20:00'), ('PL01', ['A001'], 'MAIN|PL01|01:00:20:00')])
        activity = VfxPrepActivityOutput.model_validate(self.command('owner', 'vfxprep', 'activity', '--package', package)['result'])
        self.assertEqual([e.action for e in activity.entries], ['package_prepare'])
        self.assertEqual(self.command('owner', 'vfxprep', 'activity', '--package', package, '--limit', '0')['rule'], 'input')

    def test_status_shows_the_gates_by_kind(self) -> None:
        package = self.package()
        self.add_shot(package, 'VFX_010', '01:00:10:00', ('PL01', 'EL01'))
        status = VfxPrepStatusOutput.model_validate(self.command('owner', 'vfxprep', 'status', '--package', package)['result'])
        counts = {c.kind: (c.done, c.open_blocking, c.open_advisory) for c in status.checklist}
        self.assertEqual(counts, {'mise': (0, 2, 1), 'pipeline': (0, 1, 1), 'handoff': (0, 1, 0)})
        gates = {g.step: g for g in status.gates}
        self.assertEqual((gates['pipeline'].open, gates['pipeline'].rule, gates['pipeline'].items), (True, 'mise_open', ['Premiere copy saved', 'Media linked']))
        self.assertEqual((gates['handoff'].open, gates['handoff'].rule), (True, 'pipeline_open'))
        self.assertEqual((status.shots, status.shot_count, status.plates, status.kasado), ({'marked': 1}, 1, 2, False))
        for item in ('Premiere copy saved', 'Media linked'):
            self.command('owner', 'package', 'check', package, item, '--idempotency-key', 'c')  # preview only: still open
        store = PackageStore(self.registry, PreviewTokens('test'))
        for item in ('Premiere copy saved', 'Media linked'):
            preview = store.write('check', {'package': package, 'item': item}, actor='owner', idempotency_key=item)
            store.write('check', {'package': package, 'item': item}, actor='owner', idempotency_key=item, confirm=preview.token)  # type: ignore[union-attr]
        status = VfxPrepStatusOutput.model_validate(self.command('owner', 'vfxprep', 'status', '--package', package)['result'])
        self.assertFalse({g.step: g for g in status.gates}['pipeline'].open)
        self.assertTrue({g.step: g for g in status.gates}['handoff'].open)

    def test_a_read_logs_a_due_grant_expiry_and_shows_live_grants(self) -> None:
        package = self.package()
        from t6.deliverables.vfxprep import grant as vfxprep_grant
        with self.registry._transaction() as db:
            vfxprep_grant.grant(db, 'editor', package, NOW + 100, 'owner', NOW)
            vfxprep_grant.grant(db, 'outsider', package, NOW + 5000, 'owner', NOW)
        got = VfxPrepGetOutput.model_validate(self.command('owner', 'vfxprep', 'get', '--package', package)['result']).package
        self.assertEqual([g.person_id for g in got.grants], ['editor', 'outsider'])
        self.registry._clock = lambda: NOW + 1000
        got = VfxPrepGetOutput.model_validate(self.command('owner', 'vfxprep', 'get', '--package', package)['result']).package
        self.assertEqual([g.person_id for g in got.grants], ['outsider'])
        actions = [e['action'] for e in self.command('owner', 'vfxprep', 'activity', '--package', package)['result']['entries']]
        self.assertEqual(actions.count('vfxprep_grant_expired'), 1)

    def test_reads_refuse_an_unknown_package_and_other_kinds(self) -> None:
        with self.registry._transaction() as db:
            db.execute("INSERT INTO packages VALUES ('t6k_other', 't6v_cut1', 'delivery', 'owner', 'x', 'client', NULL, '{}', '[]', 'prepared', NULL, 1)")
        for verb in ('get', 'status', 'shots', 'activity'):
            for package in ('t6k_none', 't6k_other'):
                out = self.command('owner', 'vfxprep', verb, '--package', package)
                self.assertEqual((out['outcome'], out['rule']), ('refused', 'package'), (verb, package))
        self.assertEqual(self.command('owner', 'vfxprep', 'list')['result']['packages'], [])

    # -- catalogue and MCP ---------------------------------------------------------------------------------------------------

    def test_read_only_verbs_are_listed_and_exposed_as_tools_and_writes_are_not(self) -> None:
        group = {(v['verb']): v for v in catalogue() if v['noun'] == 'vfxprep'}
        self.assertEqual({v for v, e in group.items() if e['read_only']}, {'list', 'get', 'status', 'shots', 'activity', 'sheet'})
        self.assertFalse(group['prepare']['read_only'])
        self.assertEqual(group['prepare']['role'], 'admin')
        tools = {t['name'] for t in MCPServer(None).tools()}
        self.assertEqual({t for t in tools if t.startswith('vfxprep')},
                         {'vfxprep__list', 'vfxprep__get', 'vfxprep__status', 'vfxprep__shots', 'vfxprep__activity', 'vfxprep__sheet'})
        self.assertTrue(all(e.output_model for e in VERBS if e.noun == 'vfxprep'))

    def test_the_spec_reader_reads_item_kinds_and_untagged_lines_stay_handoff(self) -> None:
        spec, = PackageSpecReader(self.notion, 'specs').find('vfx_prep')
        self.assertEqual(spec.items[0], ChecklistItem('Notes read', False, 'mise'))
        self.assertEqual(spec.items[-1], ChecklistItem('Vendor sheet sent', True, 'handoff'))
        self.fake.add_page('specs', package_spec_properties(package_kind='X', version='1', advisory_items=('Note: keep', 'mise:  ', 'MISE: Upper')))
        x, = PackageSpecReader(self.notion, 'specs').find('X')
        self.assertEqual(x.items, (ChecklistItem('Note: keep'), ChecklistItem('mise:'), ChecklistItem('Upper', False, 'mise')))


if __name__ == '__main__':
    unittest.main()
