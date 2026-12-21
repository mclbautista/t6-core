"""JO outbox reaches fake Notion through the main worker."""
import json

from test_registry_sync import SyncTestCase
from test_registry_service import WORKER_SECRET
from test_server_app import InProcess

from t6.job_orders.job_order import JobOrderStore
from t6.integrations.notion import codec
from t6.preview import PreviewTokens
from t6.verbs import Done, Preview
from t6.apps.worker import QueueClient, Worker
from t6.apps.worker.registry import RegistryClient


class JoSyncTests(SyncTestCase):
    def test_projection_refuses_when_snapshot_lacks_property_ids(self) -> None:
        from t6.integrations.notion.jo_projection import JobOrderProjection
        from t6.apps.worker.runner import Refused
        from t6.apps.worker.client import WorkerJob
        projection = JobOrderProjection(self.client, RegistryClient(InProcess(self.app), WORKER_SECRET), 'job-orders')
        job = WorkerJob(job_id=1, queue='main', token='token', kind='jo.sync', dedupe_key='test', payload={'intent_id': 1}, attempt=1)
        # The bundled snapshot now has the live IDs; simulate one captured before the properties existed.
        from unittest.mock import patch
        from t6.integrations.notion.generated import JobOrdersRow
        with patch.object(JobOrdersRow, 'notion_id', return_value=None):
            with self.assertRaisesRegex(Refused, 'admin snapshot'):
                projection.sync(job)

    def test_the_bundled_snapshot_has_the_job_order_projection_ids(self) -> None:
        from t6.integrations.notion.jo_projection import projection_ids
        t6_id, notes = projection_ids()
        self.assertTrue(t6_id and notes and t6_id != notes)

    def test_conflicting_notion_status_keeps_intent_pending(self) -> None:
        from unittest.mock import MagicMock, patch
        from t6.integrations.notion.jo_projection import JobOrderProjection
        from t6.apps.worker.client import WorkerJob
        notion = MagicMock()
        registry = MagicMock()
        registry.jo_sync_state.return_value = {'done': False, 'jo_id': 'jo', 'page_id': 'page', 'operation': 'update', 'fields': {}, 'payload': {'status': 'Done'}, 'current_status': 'Done', 'assignee_id': None, 'notes': []}
        registry.projection.return_value = {'allowed': {'jo_status': False}}
        notion.retrieve_page.return_value = {'id': 'page', 'properties': {}}
        job = WorkerJob(job_id=1, queue='main', token='token', kind='jo.sync', dedupe_key='test', payload={'intent_id': 1}, attempt=1)
        with patch('t6.integrations.notion.jo_projection.projection_ids', return_value=('id', 'notes')):
            with self.assertRaisesRegex(ValueError, 'reconcile'):
                JobOrderProjection(notion, registry, 'source').sync(job)
        registry.report_jo_sync.assert_not_called()

    def test_projection_survives_property_renames(self) -> None:
        from unittest.mock import patch
        from t6.integrations.notion.jo_projection import JobOrderProjection
        project_page = self.page()
        self.new('SHOW', page=project_page)
        self.drain()
        self.notion.add_snapshot_data_source('job-orders', 'job_orders')
        self.notion.add_property('job-orders', 'T6 ID', 'rich_text')
        self.notion.add_property('job-orders', 'T6 Notes', 'rich_text')
        props = self.notion._data_sources['job-orders']['properties']
        ids = (props['T6 ID']['id'], props['T6 Notes']['id'])
        self.notion.rename_property('job-orders', 'T6 ID', 'Identity renamed')
        self.notion.rename_property('job-orders', 'T6 Notes', 'Notes renamed')
        self.notion.rename_property('job-orders', 'Status', 'State renamed')
        store = JobOrderStore(self.registry, PreviewTokens('secret'))
        values = {'fields': {'project_id': project_page, 'name': 'JO'}}
        preview = store.write('raise', values, actor='alice', idempotency_key='rename')
        assert isinstance(preview, Preview)
        result = store.write('raise', values, actor='alice', idempotency_key='rename', confirm=preview.token)
        assert isinstance(result, Done)
        transport = InProcess(self.app)
        with patch('t6.integrations.notion.jo_projection.projection_ids', return_value=ids):
            worker = Worker(QueueClient(transport, WORKER_SECRET), 'main', JobOrderProjection(self.client, RegistryClient(transport, WORKER_SECRET), 'job-orders').handlers())
            self.assertTrue(worker.run_once())
        record = store.get(result.result['jo_id'])
        assert record is not None
        page = self.notion.page(record['bindings'][0]['page_id'])
        self.assertEqual(codec.rich_text(page['properties']['Identity renamed']), record['id'])

    def test_state_changes_project_status_once_per_intent(self) -> None:
        from t6.integrations.notion.jo_projection import JobOrderProjection
        from t6.integrations.notion.generated import JobOrdersRow
        project_page = self.page()
        self.new('SHOW', page=project_page)
        self.drain()
        self.notion.add_snapshot_data_source('job-orders', 'job_orders')
        self.notion.add_property('job-orders', 'T6 ID', 'rich_text')
        self.notion.add_property('job-orders', 'T6 Notes', 'rich_text')
        store = JobOrderStore(self.registry, PreviewTokens('secret'))
        values = {'fields': {'project_id': project_page, 'name': 'JO'}}
        preview = store.write('raise', values, actor='alice', idempotency_key='raise')
        assert isinstance(preview, Preview)
        made = store.write('raise', values, actor='alice', idempotency_key='raise', confirm=preview.token)
        assert isinstance(made, Done)
        jo = made.result['jo_id']
        transport = InProcess(self.app)
        worker = Worker(QueueClient(transport, WORKER_SECRET), 'main', JobOrderProjection(self.client, RegistryClient(transport, WORKER_SECRET), 'job-orders').handlers())
        self.assertTrue(worker.run_once())
        self.notion.rename_property('job-orders', 'Status', 'State renamed')
        for verb, extra, expected in [('submit', {}, 'In progress'), ('block', {'reason': 'waiting'}, 'In progress'), ('unblock', {}, 'In progress'), ('close', {}, 'Done')]:
            data = {'jo': jo, **extra}
            preview = store.write(verb, data, actor='alice', idempotency_key=verb)
            assert isinstance(preview, Preview)
            self.assertIsInstance(store.write(verb, data, actor='alice', idempotency_key=verb, confirm=preview.token), Done)
            self.start()
            self.assertTrue(worker.run_once())
            record = store.get(jo)
            assert record is not None
            page = self.notion.page(record['bindings'][0]['page_id'])
            self.assertEqual(JobOrdersRow.from_page(page).status, expected)
        status_writes = [r for r in self.notion.requests if r.method == 'PATCH' and 'v%3Fln' in json.loads(r.content).get('properties', {})]
        self.assertEqual(len(status_writes), 4)

    def test_raise_outbox_creates_one_page_and_worker_retry_does_not_duplicate(self) -> None:
        from t6.integrations.notion.jo_projection import JobOrderProjection
        project_page = self.page()
        project = self.new('SHOW', page=project_page)
        self.drain()
        source = 'job-orders'
        self.notion.add_snapshot_data_source(source, 'job_orders')
        self.notion.add_property(source, 'T6 ID', 'rich_text')
        self.notion.add_property(source, 'T6 Notes', 'rich_text')
        store = JobOrderStore(self.registry, PreviewTokens('secret'))
        values = {'fields': {'project_id': project_page, 'name': 'SHOW - AE - JO #1', 'number': '1', 'department': 'TOC', 'date': '2026-11-14', 'deadline': '2026-11-14T17:00:00+08:00', 'deliverable_ids': ['episode-page'], 'watermark': 'none'}}
        preview = store.write('raise', values, actor='alice', idempotency_key='raise')
        assert isinstance(preview, Preview)
        result = store.write('raise', values, actor='alice', idempotency_key='raise', confirm=preview.token)
        assert isinstance(result, Done)
        identifier = result.result['jo_id']
        self.assertIsInstance(result.result['sync_intent_id'], int)
        transport = InProcess(self.app)
        projection = JobOrderProjection(self.client, RegistryClient(transport, WORKER_SECRET), source)
        worker = Worker(QueueClient(transport, WORKER_SECRET), 'main', projection.handlers())
        self.assertTrue(worker.run_once())
        record = store.get(identifier)
        assert record is not None
        page = record['bindings'][0]['page_id']
        replay = store.write('raise', values, actor='alice', idempotency_key='raise')
        assert isinstance(replay, Preview)
        recovered = store.write('raise', values, actor='alice', idempotency_key='raise', confirm=replay.token)
        assert isinstance(recovered, Done)
        self.assertEqual(recovered.result['page_id'], page)
        self.assertEqual(codec.rich_text(self.notion.page(page)['properties']['T6 ID']), identifier)
        from t6.integrations.notion.job_orders import JobOrders
        saved = JobOrders(self.client, source).get(page)
        self.assertEqual((saved.department, saved.number, saved.deliverable_ids, saved.watermark), ('TOC', '1', ('episode-page',), 'none'))
        assert saved.deadline is not None
        self.assertEqual(saved.deadline.isoformat(), '2026-11-14T17:00:00+08:00')
        self.assertEqual(len([r for r in self.notion.requests if r.method == 'POST' and r.url.path == '/v1/pages']), 1)
        self.start()
        self.assertFalse(worker.run_once())
        found = store.get(page)
        assert found is not None
        self.assertEqual(found['id'], identifier)
        self.assertEqual(project['id'], found['project_id'])

    def test_a_fresh_create_makes_at_most_six_notion_calls(self) -> None:
        from t6.integrations.notion.jo_projection import JobOrderProjection
        project_page = self.page()
        self.new('SHOW', page=project_page)
        self.drain()
        source = 'job-orders'
        self.notion.add_snapshot_data_source(source, 'job_orders')
        self.notion.add_property(source, 'T6 ID', 'rich_text')
        self.notion.add_property(source, 'T6 Notes', 'rich_text')
        store = JobOrderStore(self.registry, PreviewTokens('secret'))
        values = {'fields': {'project_id': project_page, 'name': 'SHOW - AE - JO #3', 'source_text': 'please export'}}
        preview = store.write('raise', values, actor='alice', idempotency_key='calls')
        assert isinstance(preview, Preview)
        result = store.write('raise', values, actor='alice', idempotency_key='calls', confirm=preview.token)
        assert isinstance(result, Done)
        transport = InProcess(self.app)
        worker = Worker(QueueClient(transport, WORKER_SECRET), 'main', JobOrderProjection(self.client, RegistryClient(transport, WORKER_SECRET), source).handlers())
        before = len(self.notion.requests)
        self.assertTrue(worker.run_once())
        made = [(r.method, r.url.path) for r in self.notion.requests[before:]]
        self.assertLessEqual(len(made), 6, made)
        record = store.get(result.result['jo_id'])
        assert record is not None
        from t6.integrations.notion.job_orders import JobOrders
        page = record['bindings'][0]['page_id']
        self.assertEqual(JobOrders(self.client, source).get(page, freshness='live').source_text, 'please export')
        self.assertEqual(codec.rich_text(self.notion.page(page)['properties']['T6 ID']), record['id'])

    def test_job_order_with_no_project_gets_a_page_without_projects_and_jo_get_returns_its_id(self) -> None:
        import os
        from contextlib import nullcontext
        from unittest.mock import patch
        from t6.integrations.notion.generated import JobOrdersRow
        from t6.integrations.notion.jo_projection import JobOrderProjection
        from t6.persons.person import People
        from t6.apps.server.verbs import VerbAPI
        from t6.verbs import JoGetInput
        source = 'job-orders'
        self.notion.add_snapshot_data_source(source, 'job_orders')
        self.notion.add_property(source, 'T6 ID', 'rich_text')
        self.notion.add_property(source, 'T6 Notes', 'rich_text')
        store = JobOrderStore(self.registry, PreviewTokens('secret'))
        values = {'fields': {'name': 'SHOW - AE - JO #2', 'status': 'Needs Intake Review'}, 'no_project': True}
        preview = store.write('raise', values, actor='alice', idempotency_key='raise')
        assert isinstance(preview, Preview)
        result = store.write('raise', values, actor='alice', idempotency_key='raise', confirm=preview.token)
        assert isinstance(result, Done)
        jo_id = result.result['jo_id']
        api = object.__new__(VerbAPI)
        api.people = People(self.registry, PreviewTokens('secret'))
        api.open_notion = lambda _: nullcontext(self.client)
        api.data_sources = {'job_orders': source}

        def polled() -> dict[str, object]:
            with patch.dict(os.environ, {'T6_NOTION_TOKEN': 'fake'}):
                found = api._typed_read('jo', 'get', JoGetInput(ref=jo_id))
            assert isinstance(found, Done)
            return found.result['job_order']  # type: ignore[no-any-return]

        self.assertIsNone(polled().get('page_id'))
        transport = InProcess(self.app)
        projection = JobOrderProjection(self.client, RegistryClient(transport, WORKER_SECRET), source)
        worker = Worker(QueueClient(transport, WORKER_SECRET), 'main', projection.handlers())
        self.start()
        self.assertTrue(worker.run_once())
        order = polled()
        page = order['page_id']
        self.assertIsInstance(page, str)
        self.assertEqual(order['id'], jo_id)
        self.assertEqual(JobOrdersRow.from_page(self.notion.page(str(page))).projects, ())
        self.assertEqual(codec.rich_text(self.notion.page(str(page))['properties']['T6 ID']), jo_id)

    def test_assignment_and_notes_are_projected_to_the_existing_page(self) -> None:
        from t6.integrations.notion.jo_projection import JobOrderProjection
        from t6.persons.person import People
        from t6.integrations.notion.generated import JobOrdersRow
        project_page = self.page()
        project = self.new('SHOW', page=project_page)
        self.drain()
        self.notion.add_snapshot_data_source('job-orders', 'job_orders')
        self.notion.add_property('job-orders', 'T6 ID', 'rich_text')
        self.notion.add_property('job-orders', 'T6 Notes', 'rich_text')
        store = JobOrderStore(self.registry, PreviewTokens('secret'))
        people = People(self.registry, PreviewTokens('secret'))
        person_values = {'page_id': 'contact-page', 'kind': 'staff'}
        p = people.write('add', person_values, actor='alice', idempotency_key='person')
        assert isinstance(p, Preview)
        person = people.write('add', person_values, actor='alice', idempotency_key='person', confirm=p.token)
        assert isinstance(person, Done)
        values = {'fields': {'project_id': project_page, 'name': 'SHOW - AE - JO #1', 'notes': 'original'}}
        p = store.write('raise', values, actor='alice', idempotency_key='raise')
        assert isinstance(p, Preview)
        made = store.write('raise', values, actor='alice', idempotency_key='raise', confirm=p.token)
        assert isinstance(made, Done)
        jo_id = made.result['jo_id']
        for verb, data in [('assign', {'jo': jo_id, 'person': person.result['person_id']}), ('note', {'jo': jo_id, 'text': 'New note'})]:
            p = store.write(verb, data, actor='alice', idempotency_key=verb)
            assert isinstance(p, Preview)
            self.assertIsInstance(store.write(verb, data, actor='alice', idempotency_key=verb, confirm=p.token), Done)
        transport = InProcess(self.app)
        worker = Worker(QueueClient(transport, WORKER_SECRET), 'main', JobOrderProjection(self.client, RegistryClient(transport, WORKER_SECRET), 'job-orders').handlers())
        while worker.run_once():
            pass
        record = store.get(jo_id)
        assert record is not None
        page = self.notion.page(record['bindings'][0]['page_id'])
        row = JobOrdersRow.from_page(page)
        self.assertEqual(row.assigned, ('contact-page',))
        self.assertEqual(row.jo_notes, 'original')
        self.assertEqual(codec.rich_text(page['properties']['T6 Notes']), 'New note')
        self.assertEqual([e.action for e in self.registry.activity(project['id'])[:3]], ['jo_note', 'jo_assign', 'jo_raise'])

    def test_migration_projects_identity_and_preserves_existing_notes(self) -> None:
        from t6.integrations.notion.jo_projection import JobOrderProjection
        from t6.integrations.notion.job_orders import JobOrders
        from t6.integrations.notion.generated import JobOrdersRow
        from t6.integrations.notion.testing import rich_text, title
        project_page = self.page()
        self.new('SHOW', page=project_page)
        self.drain()
        self.notion.add_snapshot_data_source('job-orders', 'job_orders')
        self.notion.add_property('job-orders', 'T6 ID', 'rich_text')
        self.notion.add_property('job-orders', 'T6 Notes', 'rich_text')
        raw = self.notion.add_page('job-orders', {
            JobOrdersRow.notion_name('name'): title('SHOW - AE - JO #1'),
            JobOrdersRow.notion_name('jo_notes'): rich_text('Original note'),
            JobOrdersRow.notion_name('projects'): {'type': 'relation', 'relation': [{'id': project_page}]},
        })
        orders = JobOrders(self.client, 'job-orders').list()
        store = JobOrderStore(self.registry, PreviewTokens('secret'))
        preview = store.migrate(orders, actor='alice')
        applied = store.migrate(orders, actor='alice', apply=True, digest=preview['digest'])
        jo_id = applied['entries'][0]['t6_id']
        note = {'jo': jo_id, 'text': 'Added'}
        token = store.write('note', note, actor='alice', idempotency_key='note')
        assert isinstance(token, Preview)
        self.assertIsInstance(store.write('note', note, actor='alice', idempotency_key='note', confirm=token.token), Done)
        transport = InProcess(self.app)
        worker = Worker(QueueClient(transport, WORKER_SECRET), 'main', JobOrderProjection(self.client, RegistryClient(transport, WORKER_SECRET), 'job-orders').handlers())
        while worker.run_once():
            pass
        row = JobOrdersRow.from_page(self.notion.page(raw['id']))
        self.assertEqual(row.jo_notes, 'Original note')
        self.assertEqual(codec.rich_text(self.notion.page(raw['id'])['properties']['T6 Notes']), 'Added')
        self.assertEqual(codec.rich_text(self.notion.page(raw['id'])['properties']['T6 ID']), jo_id)

    def test_create_response_lost_recovers_by_t6_id_without_another_create(self) -> None:
        from unittest.mock import patch
        import httpx
        from t6.integrations.notion.jo_projection import JobOrderProjection
        project_page = self.page()
        self.new('SHOW', page=project_page)
        self.drain()
        self.notion.add_snapshot_data_source('job-orders', 'job_orders')
        self.notion.add_property('job-orders', 'T6 ID', 'rich_text')
        self.notion.add_property('job-orders', 'T6 Notes', 'rich_text')
        store = JobOrderStore(self.registry, PreviewTokens('secret'))
        values = {'fields': {'project_id': project_page, 'name': 'SHOW - AE - JO #1', 'source_text': 'The body'}}
        p = store.write('raise', values, actor='alice', idempotency_key='raise')
        assert isinstance(p, Preview)
        result = store.write('raise', values, actor='alice', idempotency_key='raise', confirm=p.token)
        assert isinstance(result, Done)
        original = self.notion._create_page
        def lost(body: dict) -> httpx.Response:  # type: ignore[type-arg]
            original(body)
            raise httpx.ReadTimeout('response lost')
        transport = InProcess(self.app)
        worker = Worker(QueueClient(transport, WORKER_SECRET), 'main', JobOrderProjection(self.client, RegistryClient(transport, WORKER_SECRET), 'job-orders').handlers())
        with patch.object(self.notion, '_create_page', side_effect=lost):
            self.assertTrue(worker.run_once())
        record = store.get(result.result['jo_id'])
        assert record is not None
        self.assertEqual(len(record['bindings']), 1)
        self.assertEqual(self.client.list_block_children(record['bindings'][0]['page_id'])[0]['paragraph']['rich_text'][0]['plain_text'], 'The body')
        self.assertEqual(len([r for r in self.notion.requests if r.method == 'POST' and r.url.path == '/v1/pages']), 1)

    def test_worker_registration_and_sync_access_are_scoped(self) -> None:
        from test_registry_service import READER_SECRET
        from t6.apps.worker.__main__ import WorkerSettings, configured_handlers
        transport = InProcess(self.app)
        settings = WorkerSettings('http://server.invalid', WORKER_SECRET, 'main')
        handlers = configured_handlers({'T6_NOTION_TOKEN': 'fake', 'T6_NOTION_JOB_ORDERS_DATA_SOURCE': 'job-orders'}, settings, transport)
        self.assertIn('jo.sync', handlers['main'])
        self.assertEqual(self.send('GET', '/registry/jo-sync/1', secret=READER_SECRET).status, 403)
        self.assertEqual(self.send('POST', '/registry/jo-sync/1', {'begin': True}, secret=READER_SECRET).status, 403)
