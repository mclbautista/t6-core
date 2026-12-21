import json
import unittest
from typing import Any

from t6.ids import EntityKind, T6Id
from t6.integrations.notion.package_specs import PackageSpecReader
from t6.integrations.notion.testing import FakeNotion, package_spec_properties
from t6.deliverables.package import PackageStore
from t6.preview import PreviewTokens
from t6.projects.registry import Registered
from t6.verbs import Done, Preview, Refused, catalogue
from test_person import MemoryRegistry


class PackageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.registry = MemoryRegistry()
        self.addCleanup(self.registry.db.close)
        self.registry._new_id = lambda: str(T6Id.mint(EntityKind.PROJECT))
        project = self.registry.register(actor='setup', idempotency_key='setup', notion_page_id='project')
        assert isinstance(project, Registered)
        self.project = project.project.id
        with self.registry._transaction() as db:
            db.execute("INSERT INTO persons VALUES ('sender', 'staff', '[]', '[]', NULL, 0, 1)")
            db.execute("INSERT INTO persons VALUES ('recipient', 'staff', '[]', '[]', NULL, 0, 1)")
            db.execute('INSERT INTO deliverables VALUES (?, ?, ?, NULL, NULL, NULL)', ('delivery', self.project, 'FTR'))
        self.fake = FakeNotion()
        self.fake.add_snapshot_data_source('specs', 'package_specs')
        self.page = self.fake.add_page('specs', package_spec_properties(package_kind='Color', version='1', advisory_items=('Reference',), blocking_items=('EDL',)))
        notion = self.fake.client()
        self.addCleanup(notion.close)
        self.store = PackageStore(self.registry, PreviewTokens('secret'), PackageSpecReader(notion, 'specs'))

    def write(self, verb: str, values: dict[str, Any], key: str, actor: str = 'sender') -> Any:
        preview = self.store.write(verb, values, actor=actor, idempotency_key=key)
        assert isinstance(preview, Preview)
        result = self.store.write(verb, values, actor=actor, idempotency_key=key, confirm=preview.token)
        assert isinstance(result, Done)
        retry = self.store.write(verb, values, actor=actor, idempotency_key=key)
        assert isinstance(retry, Preview)
        self.assertEqual(result, self.store.write(verb, values, actor=actor, idempotency_key=key, confirm=retry.token))
        return result.result

    def _get(self, package: str) -> dict[str, Any]:
        record = self.store.get(package)
        assert record is not None
        return record

    def test_handoff_snapshot_checklist_and_recipient(self) -> None:
        values = {'deliverable': 'delivery', 'kind': 'Color', 'to': 'Color', 'recipient': 'recipient'}
        package = self.write('prepare', values, 'prepare')['package_id']
        record = self._get(package)
        self.assertFalse(record['kasado'])
        self.assertEqual(record['spec']['version'], '1')
        self.fake._pages[self.page['id']]['properties'] = package_spec_properties(package_kind='Color', version='2', advisory_items=('Changed',))
        self.assertEqual(self._get(package)['spec']['version'], '1')
        blocked = self.store.write('handoff', {'package': package}, actor='sender')
        assert isinstance(blocked, Refused)
        self.assertIn('EDL', blocked.reason)
        self.write('check', {'package': package, 'item': 'EDL'}, 'check')
        record = self._get(package)
        self.assertTrue(record['kasado'])
        tick = next(item for item in record['checklist'] if item['text'] == 'EDL')
        self.assertEqual(tick['checked_by'], 'sender')
        self.assertIsNotNone(tick['checked_at'])
        self.write('handoff', {'package': package}, 'handoff')
        self.assertTrue(any('Reference' in entry.summary for entry in self.registry.activity(self.project) if entry.action == 'package_handoff'))
        self.assertEqual([p['id'] for p in self.store.list(missing=True)], [package])
        self.assertIsInstance(self.store.write('accept', {'package': package}, actor='sender'), Refused)
        self.assertIsInstance(self.store.write('reject', {'package': package, 'reason': ''}, actor='recipient'), Refused)
        self.write('accept', {'package': package}, 'accept', actor='recipient')
        self.assertEqual(self.store.list(missing=True), [])

    def test_notion_spec_edit_changes_only_packages_created_after_it(self) -> None:
        values = {'deliverable': 'delivery', 'kind': 'Color', 'to': 'Color', 'recipient': 'recipient'}
        first = self.write('prepare', values, 'first')['package_id']
        before = self._get(first)
        self.fake._pages[self.page['id']]['properties'] = package_spec_properties(package_kind='Color', version='2', advisory_items=('Changed',), blocking_items=('LUT',))
        after = self._get(first)
        self.assertEqual(after['spec'], before['spec'])
        self.assertEqual(after['checklist'], before['checklist'])
        self.assertEqual([item['text'] for item in after['checklist']], ['Reference', 'EDL'])
        second = self._get(self.write('prepare', values, 'second')['package_id'])
        self.assertEqual(second['spec']['version'], '2')
        self.assertEqual([item['text'] for item in second['checklist']], ['Changed', 'LUT'])
        self.assertEqual(self._get(first)['spec']['version'], '1')

    def test_a_package_for_the_client_ends_at_handoff_and_accept_and_reject_say_so(self) -> None:
        self.fake.add_page('specs', package_spec_properties(package_kind='delivery', version='1', blocking_items=('EDL',)))
        values = {'deliverable': 'delivery', 'kind': 'delivery', 'to': 'Client', 'recipient': 'client'}
        package = self.write('prepare', values, 'prepare')['package_id']
        self.write('check', {'package': package, 'item': 'EDL'}, 'check')
        self.write('handoff', {'package': package}, 'handoff')
        for actor in ('sender', 'recipient'):
            for verb, extra in (('accept', {}), ('reject', {'reason': 'Wrong cut'})):
                with self.subTest(actor=actor, verb=verb):
                    refused = self.store.write(verb, {'package': package, **extra}, actor=actor, idempotency_key=f'{actor}-{verb}')
                    assert isinstance(refused, Refused)
                    self.assertEqual(refused.rule, 'recipient')
                    self.assertIn('not a Person', refused.reason)
                    self.assertIn('complete at handoff', refused.reason)
        self.assertEqual(self._get(package)['state'], 'handed_off')

    def test_registered_list_and_check_use_authenticated_person(self) -> None:
        from t6.persons.person import People
        from t6.verbs import PackageCheckInput, PackageListInput, VERBS, invoke
        values = {'deliverable': 'delivery', 'kind': 'Color', 'to': 'Color', 'recipient': 'recipient'}
        package = self.write('prepare', values, 'prepare')['package_id']
        people = People(self.registry, PreviewTokens('secret'))
        check = next(v for v in VERBS if (v.noun, v.verb) == ('package', 'check'))
        listing = next(v for v in VERBS if (v.noun, v.verb) == ('package', 'list'))
        import os
        from unittest.mock import patch
        with patch.dict(os.environ, {'T6_PREVIEW_SIGNING_KEY': 'secret'}):
            outcome = invoke(check, PackageCheckInput(package=package, item='EDL'), actor='sender', people=people, open_notion=lambda _: None)
            self.assertIsInstance(outcome, Preview)
            outcome = invoke(listing, PackageListInput(missing=True), actor='recipient', people=people, open_notion=lambda _: None)
            assert isinstance(outcome, Done)
            self.assertEqual(outcome.result['packages'][0]['id'], package)
            self.assertIsInstance(invoke(check, PackageCheckInput(package=package, item='EDL'), actor='unknown', people=people, open_notion=lambda _: None), Refused)

    def test_advisory_only_and_stale_preview(self) -> None:
        self.fake._pages[self.page['id']]['properties'] = package_spec_properties(package_kind='Color', version='2', advisory_items=('Reference',))
        values = {'deliverable': 'delivery', 'kind': 'Color', 'to': 'Color', 'recipient': 'recipient'}
        package = self.write('prepare', values, 'prepare')['package_id']
        self.assertTrue(self._get(package)['kasado'])
        stale = self.store.write('handoff', {'package': package}, actor='sender', idempotency_key='stale')
        assert isinstance(stale, Preview)
        self.write('check', {'package': package, 'item': 'Reference'}, 'check')
        self.assertIsInstance(self.store.write('handoff', {'package': package}, actor='sender', idempotency_key='stale', confirm=stale.token), Refused)
        self.write('handoff', {'package': package}, 'handoff')
        self.write('reject', {'package': package, 'reason': 'Incorrect'}, 'reject', actor='recipient')
        self.assertEqual(self._get(package)['reason'], 'Incorrect')
        self.assertTrue({'prepare', 'check', 'handoff', 'accept', 'reject', 'list'} <= {v['verb'] for v in catalogue() if v['noun'] == 'package'})

    def test_a_rejected_package_is_never_kasado(self) -> None:
        values = {'deliverable': 'delivery', 'kind': 'Color', 'to': 'Color', 'recipient': 'recipient'}
        package = self.write('prepare', values, 'prepare')['package_id']
        self.write('check', {'package': package, 'item': 'EDL'}, 'check')
        self.write('handoff', {'package': package}, 'handoff')
        self.assertTrue(self._get(package)['kasado'])
        self.write('reject', {'package': package, 'reason': 'Incorrect'}, 'reject', actor='recipient')
        self.assertFalse(self._get(package)['kasado'])

    def _prepare_with_kinds(self, items: list[tuple[str, str, bool]]) -> str:
        """Prepare a Package through the verb, then set its checklist kinds as a kinded spec snapshot would carry them."""
        values = {'deliverable': 'delivery', 'kind': 'Color', 'to': 'Color', 'recipient': 'recipient'}
        package = self.write('prepare', values, 'prepare')['package_id']
        checklist = [{'text': text, 'kind': kind, 'blocking': blocking, 'evidence': None, 'automated_by': None, 'checked_by': None, 'checked_at': None} for text, kind, blocking in items]
        with self.registry._transaction() as db:
            db.execute('UPDATE packages SET checklist = ? WHERE id = ?', (json.dumps(checklist), package))
        return str(package)

    def test_an_open_blocking_mise_item_stops_a_pipeline_item(self) -> None:
        package = self._prepare_with_kinds([('Media linked', 'mise', True), ('Nest plates', 'pipeline', True), ('Send', 'handoff', True)])
        refused = self.store.write('check', {'package': package, 'item': 'Nest plates'}, actor='sender')
        assert isinstance(refused, Refused)
        self.assertEqual(refused.rule, 'mise_open')
        self.assertIn('Media linked', refused.reason)
        self.write('check', {'package': package, 'item': 'Media linked'}, 'mise')
        self.write('check', {'package': package, 'item': 'Nest plates'}, 'pipeline')

    def test_an_open_advisory_mise_item_stops_nothing(self) -> None:
        package = self._prepare_with_kinds([('Nice to have', 'mise', False), ('Nest plates', 'pipeline', True)])
        self.write('check', {'package': package, 'item': 'Nest plates'}, 'pipeline')
        self.write('handoff', {'package': package}, 'handoff')

    def test_an_open_blocking_pipeline_item_stops_the_handoff(self) -> None:
        package = self._prepare_with_kinds([('Nest plates', 'pipeline', True), ('Send', 'handoff', True)])
        self.write('check', {'package': package, 'item': 'Send'}, 'send')
        refused = self.store.write('handoff', {'package': package}, actor='sender')
        assert isinstance(refused, Refused)
        self.assertEqual(refused.rule, 'pipeline_open')
        self.assertIn('Nest plates', refused.reason)
        self.write('check', {'package': package, 'item': 'Nest plates'}, 'nest')
        self.write('handoff', {'package': package}, 'handoff')

    def test_an_existing_package_without_kinds_reads_and_gates_as_before(self) -> None:
        package = self.write('prepare', {'deliverable': 'delivery', 'kind': 'Color', 'to': 'Color', 'recipient': 'recipient'}, 'prepare')['package_id']
        legacy = [{'text': 'EDL', 'blocking': True, 'checked_by': None, 'checked_at': None}]
        with self.registry._transaction() as db:
            db.execute('UPDATE packages SET checklist = ? WHERE id = ?', (json.dumps(legacy), package))
        self.assertEqual(self._get(package)['checklist'], legacy)
        refused = self.store.write('handoff', {'package': package}, actor='sender')
        assert isinstance(refused, Refused)
        self.assertEqual(refused.rule, 'checklist')
        self.write('check', {'package': package, 'item': 'EDL'}, 'check')
        self.write('handoff', {'package': package}, 'handoff')

    def test_a_prepared_package_carries_the_item_fields_and_migration_69_backfills_old_ones(self) -> None:
        package = self.write('prepare', {'deliverable': 'delivery', 'kind': 'Color', 'to': 'Color', 'recipient': 'recipient'}, 'prepare')['package_id']
        self.assertEqual({(i['kind'], i['evidence'], i['automated_by']) for i in self._get(package)['checklist']}, {('handoff', None, None)})
        import sqlite3
        from contextlib import closing
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import patch
        from t6.projects.registry import sqlite as migrations
        from t6.projects.registry.sqlite import SqliteProjectRegistry
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'db'
            with patch.object(migrations, '_MIGRATIONS', tuple(m for m in migrations._MIGRATIONS if m[0] < 69)):
                SqliteProjectRegistry(path)
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("PRAGMA foreign_keys = OFF")
                db.execute("INSERT INTO packages VALUES ('k', 'd', 'delivery', 'a', 'b', 'client', NULL, '{}', ?, 'prepared', NULL, 1)",
                           (json.dumps([{'text': 'EDL', 'blocking': True, 'checked_by': None, 'checked_at': None}]),))
            SqliteProjectRegistry(path)
            with closing(sqlite3.connect(path)) as db:
                item = json.loads(db.execute("SELECT checklist FROM packages WHERE id = 'k'").fetchone()[0])[0]
        self.assertEqual((item['text'], item['blocking'], item['kind'], item['evidence'], item['automated_by']), ('EDL', True, 'handoff', None, None))
