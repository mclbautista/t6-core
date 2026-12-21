"""Deliverable identity at the registry boundary."""
import unittest
from collections.abc import Callable
from typing import Any
from datetime import datetime, timedelta
from t6.domain.studio_time import MANILA
from t6.ids import EntityKind, T6Id
from t6.preview import PreviewTokens
from t6.projects.registry import Registered
from t6.verbs import Done, Outcome, Preview, Refused
from test_person import MemoryRegistry


class DeliverableTests(unittest.TestCase):
    def setUp(self) -> None:
        from t6.deliverables.deliverable import DeliverableStore
        self.registry = MemoryRegistry()
        self.addCleanup(self.registry.db.close)
        self.registry._new_id = lambda: str(T6Id.mint(EntityKind.PROJECT))
        project = self.registry.register(actor='setup', idempotency_key='setup', notion_page_id='project-page')
        assert isinstance(project, Registered)
        self.project = project.project.id
        self.store = DeliverableStore(self.registry, PreviewTokens('secret'))

    def test_define_replay_creates_one_record_and_intent(self) -> None:
        values = {'template': 'film', 'project': self.project, 'code': 'Ep01', 'episode': 'Episode 1', 'due': '2026-12-01', 'air': None}
        preview = self.store.define(values, actor='alice', idempotency_key='key')
        assert isinstance(preview, Preview)
        done = self.store.define(values, actor='alice', idempotency_key='key', confirm=preview.token)
        assert isinstance(done, Done)
        identifier = done.result['deliverable_id']
        self.assertTrue(identifier.startswith('t6v_'))
        record = self.store.get(identifier)
        assert record is not None
        self.assertEqual(record['project_id'], self.project)
        self.assertEqual(self.store.list(self.project)[0]['id'], identifier)
        replay = self.store.define(values, actor='alice', idempotency_key='key')
        assert isinstance(replay, Preview)
        self.assertEqual(done, self.store.define(values, actor='alice', idempotency_key='key', confirm=replay.token))
        self.assertEqual(len([i for i in self.registry.pending_sync() if i.project_id == identifier]), 1)
        self.assertEqual(self.registry.activity(self.project)[0].subject_id, identifier)

    def test_archived_project_refuses_new_deliverable(self) -> None:
        from t6.verbs import Refused
        with self.registry._transaction() as db:
            db.execute('INSERT INTO project_archives VALUES (?)', (self.project,))
        result = self.store.define({'project': self.project, 'code': 'Ep02'}, actor='alice', idempotency_key='archived')
        assert isinstance(result, Refused)
        self.assertEqual(result.rule, 'project_archived')

    def _defined(self, code: str = 'Ep01', episode: str | None = 'Episode 1') -> str:
        done = self._confirmed(self.store.define, {'template': 'film', 'project': self.project, 'code': code, 'episode': episode}, actor='alice', idempotency_key='define-' + code)
        return str(done.result['deliverable_id'])

    def test_edit_changes_only_the_named_fields_and_records_it(self) -> None:
        identifier = self._defined()
        other = self._defined('Ep02')
        values = {'deliverable': identifier, 'code': 'Ep02', 'episode': None}
        preview = self.store.edit(values, actor='alice', idempotency_key='edit')
        assert isinstance(preview, Preview)
        self.assertEqual(preview.plan['before'], {'code': 'Ep01', 'episode': 'Episode 1'})
        self.assertEqual(preview.plan['after'], {'code': 'Ep02', 'episode': 'Episode 1'})
        done = self.store.edit(values, actor='alice', idempotency_key='edit', confirm=preview.token)
        assert isinstance(done, Done)
        record, untouched = self.store.get(identifier), self.store.get(other)
        assert record is not None and untouched is not None
        self.assertEqual((record['code'], record['episode']), ('Ep02', 'Episode 1'))
        self.assertEqual(untouched['code'], 'Ep02')
        self.assertEqual([r['code'] for r in self.store.list(self.project)], ['Ep02', 'Ep02'])
        with self.registry._transaction() as db:
            audit = db.execute("SELECT before, after FROM audit WHERE project_id=? AND action='deliverable_edit'", (identifier,)).fetchall()
        self.assertEqual(len(audit), 1)
        self.assertIn('Ep01', audit[0][0])
        self.assertIn('Ep02', audit[0][1])
        self.assertEqual(self.registry.activity(self.project)[0].subject_id, identifier)
        self.assertEqual(len([i for i in self.registry.pending_sync() if i.project_id == identifier]), 2)

    def test_edit_episode_alone_and_same_key_returns_the_first_result(self) -> None:
        identifier = self._defined()
        values = {'deliverable': identifier, 'code': None, 'episode': 'Episode 9'}
        done = self._confirmed(self.store.edit, values, actor='alice', idempotency_key='edit')
        record = self.store.get(identifier)
        assert record is not None
        self.assertEqual((record['code'], record['episode']), ('Ep01', 'Episode 9'))
        replay = self.store.edit(values, actor='alice', idempotency_key='edit')
        assert isinstance(replay, Preview)
        self.assertEqual(done, self.store.edit(values, actor='alice', idempotency_key='edit', confirm=replay.token))
        with self.registry._transaction() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM audit WHERE action='deliverable_edit'").fetchone()[0], 1)

    def test_edit_naming_the_current_values_is_done_and_writes_nothing(self) -> None:
        identifier = self._defined()
        with self.registry._transaction() as db:
            counts = [db.execute(f'SELECT COUNT(*) FROM {t}').fetchone()[0] for t in ('audit', 'activity', 'sync_intents')]
        done = self.store.edit({'deliverable': identifier, 'code': 'Ep01', 'episode': 'Episode 1'}, actor='alice', idempotency_key='same')
        assert isinstance(done, Done)
        self.assertEqual(done.result['before'], done.result['after'])
        with self.registry._transaction() as db:
            self.assertEqual(counts, [db.execute(f'SELECT COUNT(*) FROM {t}').fetchone()[0] for t in ('audit', 'activity', 'sync_intents')])

    def test_edit_refusals(self) -> None:
        identifier = self._defined()
        for values, rule in (({'deliverable': identifier, 'code': None, 'episode': None}, 'input'),
                             ({'deliverable': identifier, 'code': '  ', 'episode': None}, 'input'),
                             ({'deliverable': 't6v_missing', 'code': 'X', 'episode': None}, 'deliverable')):
            refused = self.store.edit(values, actor='alice', idempotency_key='refuse')
            assert isinstance(refused, Refused)
            self.assertEqual(refused.rule, rule)
        with self.registry._transaction() as db:
            db.execute('INSERT INTO project_archives VALUES (?)', (self.project,))
        refused = self.store.edit({'deliverable': identifier, 'code': 'Ep09', 'episode': None}, actor='alice', idempotency_key='archived')
        assert isinstance(refused, Refused)
        self.assertEqual(refused.rule, 'project_archived')

    def test_edit_gives_a_deliverable_with_no_date_its_first_due_and_air_date(self) -> None:
        identifier = self._defined()
        before = self.store.get(identifier)
        assert before is not None
        self.assertEqual((before['due'], before['air']), (None, None))
        values = {'deliverable': identifier, 'due': '2027-01-10', 'air': '2027-02-01'}
        preview = self.store.edit(values, actor='alice', idempotency_key='first-dates')
        assert isinstance(preview, Preview)
        self.assertEqual(preview.plan['after'], {'code': 'Ep01', 'episode': 'Episode 1', 'due': '2027-01-10', 'air': '2027-02-01'})
        done = self.store.edit(values, actor='alice', idempotency_key='first-dates', confirm=preview.token)
        assert isinstance(done, Done)
        record = self.store.get(identifier)
        assert record is not None
        self.assertEqual((record['code'], record['due'], record['air']), ('Ep01', '2027-01-10', '2027-02-01'))
        self.assertEqual(len([i for i in self.registry.pending_sync() if i.project_id == identifier]), 2)
        with self.registry._transaction() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM audit WHERE action='deliverable_edit'").fetchone()[0], 1)

    def test_edit_sets_only_the_date_that_is_missing_and_names_delay_for_one_that_exists(self) -> None:
        identifier = self._defined()
        self._confirmed(self.store.edit, {'deliverable': identifier, 'due': '2027-01-10'}, actor='alice', idempotency_key='due')
        for date_values in ({'due': '2027-03-01'}, {'due': '2027-01-10'}, {'due': '2027-03-01', 'air': '2027-02-01'}):
            refused = self.store.edit({'deliverable': identifier, **date_values}, actor='alice', idempotency_key='again')
            assert isinstance(refused, Refused)
            self.assertEqual(refused.rule, 'date')
            self.assertIn('deliverable delay', refused.reason)
        self._confirmed(self.store.edit, {'deliverable': identifier, 'air': '2027-02-01'}, actor='alice', idempotency_key='air')
        record = self.store.get(identifier)
        assert record is not None
        self.assertEqual((record['due'], record['air']), ('2027-01-10', '2027-02-01'))

    def test_edit_refuses_a_date_that_is_not_an_iso_date(self) -> None:
        identifier = self._defined()
        refused = self.store.edit({'deliverable': identifier, 'air': 'soon'}, actor='alice', idempotency_key='bad-date')
        assert isinstance(refused, Refused)
        self.assertEqual(refused.rule, 'date')

    def test_edit_refuses_when_the_deliverable_changed_since_preview(self) -> None:
        identifier = self._defined()
        values = {'deliverable': identifier, 'code': 'Ep05', 'episode': None}
        preview = self.store.edit(values, actor='alice', idempotency_key='stale')
        assert isinstance(preview, Preview)
        self._confirmed(self.store.edit, {'deliverable': identifier, 'code': None, 'episode': 'Other'}, actor='alice', idempotency_key='first')
        refused = self.store.edit(values, actor='alice', idempotency_key='stale', confirm=preview.token)
        assert isinstance(refused, Refused)
        self.assertEqual(refused.rule, 'deliverable_changed')
        record = self.store.get(identifier)
        assert record is not None
        self.assertEqual(record['code'], 'Ep01')

    def test_migration_never_matches_names_and_rebinds_explicit_identity(self) -> None:
        rows = [{'page_id': 'one', 'project_page': 'project-page', 'code': 'Ep01'},
                {'page_id': 'two', 'project_page': 'project-page', 'code': 'Ep01'},
                {'page_id': 'unknown', 'project_page': 'missing', 'code': 'Ep02'}]
        preview = self.store.migrate(rows, actor='alice')
        applied = self.store.migrate(rows, actor='alice', apply=True, digest=preview['digest'])
        ids = {e['page_id']: e['t6_id'] for e in applied['entries']}
        self.assertNotEqual(ids['one'], ids['two'])
        self.assertIsNone(ids['unknown'])
        self.assertEqual(len(applied['review']), 1)
        again = self.store.migrate(rows, actor='alice', apply=True, digest=preview['digest'])
        self.assertEqual([e['action'] for e in again['entries']], ['keep', 'keep', 'review'])
        replacement = [{'page_id': 'new', 'project_page': 'project-page', 'code': 'Ep01', 't6_id': ids['one']}]
        self.assertEqual(self.store.migrate(replacement, actor='alice')['entries'][0]['action'], 'review')
        self.registry.bind_entity('notion', 'new', T6Id.parse(ids['one'], EntityKind.DELIVERABLE), actor='alice')
        plan = self.store.migrate(replacement, actor='alice')
        self.store.migrate(replacement, actor='alice', apply=True, digest=plan['digest'])
        new, old = self.store.get('new'), self.store.get('one')
        assert new is not None and old is not None
        self.assertEqual(new['id'], old['id'])
        self.assertEqual({b['page_id']: b['active'] for b in old['bindings']}, {'one': False, 'new': True})

    def test_rebind_requires_confirmation_preserves_legacy_and_replays(self) -> None:
        rows = [{'page_id': 'old', 'project_page': 'project-page', 'code': 'Ep01'}]
        plan = self.store.migrate(rows, actor='alice')
        result = self.store.migrate(rows, actor='alice', apply=True, digest=plan['digest'])
        identifier = result['entries'][0]['t6_id']
        values = {'deliverable_id': identifier, 'page_id': 'replacement'}
        preview = self.store.rebind(values, actor='alice', idempotency_key='rebind')
        assert isinstance(preview, Preview)
        self.assertIsNone(self.store.get('replacement'))
        done = self.store.rebind(values, actor='alice', idempotency_key='rebind', confirm=preview.token)
        assert isinstance(done, Done)
        found = self.store.get('old')
        assert found is not None
        self.assertEqual(self.store.get('replacement'), found)
        self.assertEqual({b['page_id']: b['active'] for b in found['bindings']}, {'old': False, 'replacement': True})
        replay = self.store.rebind(values, actor='alice', idempotency_key='rebind')
        assert isinstance(replay, Preview)
        self.assertEqual(done, self.store.rebind(values, actor='alice', idempotency_key='rebind', confirm=replay.token))
        self.assertEqual(self.registry.activity(self.project)[0].subject_id, identifier)

    def test_rebind_refuses_conflicts_and_changed_preview(self) -> None:
        from t6.verbs import Refused
        rows = [{'page_id': 'a', 'project_page': 'project-page', 'code': 'Ep01'},
                {'page_id': 'b', 'project_page': 'project-page', 'code': 'Ep02'}]
        preview = self.store.migrate(rows, actor='alice')
        result = self.store.migrate(rows, actor='alice', apply=True, digest=preview['digest'])
        identifier = result['entries'][0]['t6_id']
        refused = self.store.rebind({'deliverable_id': identifier, 'page_id': 'b'}, actor='alice')
        self.assertIsInstance(refused, Refused)
        values = {'deliverable_id': identifier, 'page_id': 'c'}
        preview_write = self.store.rebind(values, actor='alice', idempotency_key='stale')
        assert isinstance(preview_write, Preview)
        self.registry.bind_entity('notion', 'd', T6Id.parse(identifier, EntityKind.DELIVERABLE), actor='alice')
        outcome = self.store.rebind(values, actor='alice', idempotency_key='stale', confirm=preview_write.token)
        assert isinstance(outcome, Refused)
        self.assertEqual(outcome.rule, 'binding_changed')

    def _confirmed(self, call: Callable[..., Outcome], *args: Any, **kwargs: Any) -> Done:
        preview = call(*args, **kwargs)
        assert isinstance(preview, Preview)
        done = call(*args, **kwargs, confirm=preview.token)
        assert isinstance(done, Done)
        return done

    def test_delay_and_miss_are_distinct_audited_facts(self) -> None:
        today = datetime.fromtimestamp(self.registry._clock(), MANILA).date()
        old = (today + timedelta(days=1)).isoformat()
        new = (today + timedelta(days=3)).isoformat()
        define = {'template': 'film', 'project': self.project, 'code': 'EP', 'due': old}
        identifier = self._confirmed(self.store.define, define, actor='alice', idempotency_key='define').result['deliverable_id']
        values = {'deliverable': identifier, 'field': 'due', 'date': new, 'reason': 'client request'}
        result = self._confirmed(self.store.schedule_write, 'delay', values, actor='alice', idempotency_key='delay')
        record = self.store.get(identifier)
        assert record is not None
        self.assertEqual(record['due'], new)
        self.assertIsInstance(self.store.schedule_write('miss', {'deliverable': identifier, 'reason': 'late'}, actor='alice'), Refused)
        self.assertEqual(result, self._confirmed(self.store.schedule_write, 'delay', values, actor='alice', idempotency_key='delay'))
        with self.registry._transaction() as db:
            self.assertEqual(db.execute('SELECT old_date, new_date, reason FROM deliverable_date_moves').fetchall(), [(old, new, 'client request')])
            self.assertEqual(db.execute('SELECT count(*) FROM deliverable_misses').fetchone()[0], 0)
        self.assertEqual(self.registry.activity(self.project)[0].action, 'deliverable_delay')

    def test_miss_and_delivery_between_preview_and_confirm(self) -> None:
        values = {'template': 'film', 'project': self.project, 'code': 'EP', 'due': '2000-01-01'}
        identifier = self._confirmed(self.store.define, values, actor='alice', idempotency_key='define').result['deliverable_id']
        miss = {'deliverable': identifier, 'reason': 'late'}
        self._confirmed(self.store.schedule_write, 'miss', miss, actor='alice', idempotency_key='miss')
        self.assertEqual(self.registry.activity(self.project)[0].action, 'deliverable_miss')
        stale = self.store.schedule_write('miss', miss, actor='alice', idempotency_key='another')
        assert isinstance(stale, Preview)
        milestone = {'deliverable': identifier, 'milestone': 'delivered'}
        self._confirmed(self.store.record_milestone, milestone, actor='alice', idempotency_key='milestone')
        self.assertIsInstance(self.store.schedule_write('miss', miss, actor='alice', idempotency_key='another', confirm=stale.token), Refused)
        self.assertIsInstance(self.store.schedule_write('miss', miss, actor='alice'), Refused)
