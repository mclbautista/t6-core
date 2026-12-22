import json
import os
import tempfile
import threading
import unittest
from typing import Any
from urllib.request import Request as HttpRequest, urlopen
from unittest.mock import patch

from t6.persons.person import People
from t6.preview import PreviewTokens
from t6.projects.registry.sqlite import SqliteProjectRegistry
from t6.projects.registry import Registered
from t6.apps.server.http import make_server
from t6.apps.server.queue import JobQueue
from t6.apps.server.verbs import VerbAPI, service_permissions_from_env
from t6.apps.server.app import Request, ServerConfig, WebhookApp
from t6.apps.ops.operator import ActionStore, OperatorService
from t6.verbs import catalogue
from http_helper import start_test_server


class VerbAPITests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.registry = SqliteProjectRegistry(self.tmp.name + '/registry')
        self.queue = JobQueue(self.tmp.name + '/queue')
        self.actor = 't6n_' + '1' * 32
        self.staff = 't6n_' + '2' * 32
        with self.registry._transaction() as db:
            for person, telegram in ((self.actor, 42), (self.staff, 43)):
                db.execute("INSERT INTO persons VALUES (?, 'staff', '[]', '[]', ?, 0, 1)", (person, telegram))
            db.execute("INSERT INTO person_permissions VALUES (?, 'operator')", (self.actor,))
        self.env = patch.dict(os.environ, {'T6_PREVIEW_SIGNING_KEY': 'signing-key'})
        self.env.start()
        self.addCleanup(self.env.stop)
        api = VerbAPI(People(self.registry, PreviewTokens('signing-key'),
                             service_permissions_from_env({'T6_API_SERVICE_PERMISSIONS': '{"worker": ["operator"]}'})), self.queue,
                      {'operator-secret': self.actor, 'staff-secret': self.staff, 'gateway-secret': 'gateway', 'reports-secret': 'reports', 'worker-secret': 'worker'}, lambda _: None)
        self.api = api
        self.server = make_server(('127.0.0.1', 0), api)
        self.thread = start_test_server(self.server)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.thread.join)
        self.addCleanup(self.server.shutdown)

    def request(self, path: str, body: dict[str, Any] | None = None, secret: str | None = 'operator-secret',
                headers: dict[str, str] | None = None) -> tuple[int, Any]:
        from urllib.error import HTTPError
        headers = dict(headers or {})
        if secret:
            headers['Authorization'] = 'Bearer ' + secret
        request = HttpRequest('http://127.0.0.1:%s%s' % (self.server.server_port, path),
                              data=json.dumps(body).encode() if body is not None else None, headers=headers)
        try:
            response = urlopen(request)
        except HTTPError as error:
            response = error
        with response:
            return response.status, json.load(response)

    def test_auth_validation_and_catalogue(self) -> None:
        self.assertEqual(self.request('/v1/commands', secret=None)[0], 401)
        self.assertEqual(self.request('/v1/commands', secret='unknown')[0], 401)
        self.assertEqual(self.request('/v1/commands')[1], catalogue())
        status, errors = self.request('/v1/project/hold', {'project': 'x'})
        self.assertEqual(status, 422)
        self.assertEqual(errors['errors'][0]['loc'], ['reason'])
        self.assertEqual(self.request('/v1/project/hold', {'project': 'x', 'reason': 'r'}, secret='staff-secret')[1]['outcome'], 'refused')
        self.assertEqual(self.request('/v1/commands', headers={'X-Telegram-User-Id': '42'})[1]['outcome'], 'refused')
        self.assertEqual(self.request('/v1/commands', secret='gateway-secret', headers={'X-Telegram-User-Id': '42'})[1], catalogue())
        self.assertIn('schema_version', self.request('/health', secret=None)[1])

    def test_media_migration_names_the_missing_external_links_source(self) -> None:
        with self.registry._transaction() as db:
            db.execute("INSERT INTO person_permissions VALUES (?, 'admin')", (self.actor,))
        with patch.dict(os.environ, {'T6_NOTION_TOKEN': 'fake'}):
            refusal = self.request('/v1/admin/media/migrate', {'idempotency_key': 'migrate'})[1]
        self.assertEqual((refusal['outcome'], refusal['rule']), ('refused', 'config'))
        self.assertEqual(refusal['reason'], 'There is no External Links source to migrate from')

    def test_media_migration_api_uses_authenticated_actor_and_fake_notion(self) -> None:
        from t6.integrations.notion.testing import FakeNotion, external_link_properties
        fake = FakeNotion()
        fake.add_data_source('links')
        project = self.registry.register(actor='setup', idempotency_key='media-migration-project', notion_page_id='project-page')
        assert isinstance(project, Registered)
        fake.add_page('links', external_link_properties(system='resolve', kind='project', external_id='db/show', projects=['project-page'], active=True))
        fake.add_page('links', external_link_properties(system='frameio', kind='project', external_id='f', projects=['project-page']))
        fake.add_page('links', external_link_properties(system='telegram', kind='chat', external_id='c', projects=['project-page']))
        self.api.open_notion = lambda _: fake.client()
        self.api.data_sources['external_links'] = 'links'
        with self.registry._transaction() as db:
            db.execute("INSERT INTO person_permissions VALUES (?, 'admin')", (self.actor,))
        with patch.dict(os.environ, {'T6_NOTION_TOKEN': 'fake'}):
            self.assertEqual(self.request('/v1/admin/media/migrate', {}, secret='staff-secret')[1]['outcome'], 'refused')
            preview = self.request('/v1/admin/media/migrate', {'idempotency_key': 'migrate'})[1]
            self.assertEqual(preview['outcome'], 'preview')
            self.assertEqual(len(preview['plan']['review']), 2)
            result = self.request('/v1/admin/media/migrate', {'idempotency_key': 'migrate', 'confirm': preview['token']})[1]
            self.assertEqual(result['outcome'], 'done')
            replay = self.request('/v1/admin/media/migrate', {'idempotency_key': 'migrate'})[1]
            self.assertEqual(self.request('/v1/admin/media/migrate', {'idempotency_key': 'migrate', 'confirm': replay['token']})[1], result)
        self.assertEqual(self.registry.activity(project.project.id)[0].actor, self.actor)
        import io
        from contextlib import redirect_stdout
        from t6.apps.cli import main
        env = {'T6_API_URL': 'http://127.0.0.1:%s' % self.server.server_port, 'T6_API_SECRET': 'operator-secret', 'T6_NOTION_TOKEN': 'fake'}
        with patch.dict(os.environ, env), redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main(['admin', 'media', 'migrate', '--idempotency-key', 'cli-migrate']), 0)
        self.assertEqual(json.loads(out.getvalue())['outcome'], 'preview')

    def test_media_cli_api_and_catalogue(self) -> None:
        from t6.client import Client
        from t6.verbs import MediaLinkInput, MediaListInput, MediaUnlinkInput, Done, Preview
        project = self.registry.register(actor='setup', idempotency_key='media-project')
        assert isinstance(project, Registered)
        client = Client('http://127.0.0.1:%s' % self.server.server_port, 'operator-secret')
        values = MediaLinkInput(owner=project.project.id, kind='nas-path', ref='/media', role='master', idempotency_key='media-link')
        self.assertEqual(self.request('/v1/media/link', values.model_dump(), secret='worker-secret')[1]['rule'], 'person')
        preview = client.media_link(values)
        assert isinstance(preview, Preview)
        values.confirm = preview.token
        done = client.media_link(values)
        assert isinstance(done, Done)
        listed = client.media_list(MediaListInput(owner=project.project.id))
        assert isinstance(listed, Done)
        self.assertEqual(listed.result['locations'][0]['id'], done.result['media_id'])
        unlink = MediaUnlinkInput(media=done.result['media_id'], idempotency_key='media-unlink')
        preview = client.media_unlink(unlink)
        assert isinstance(preview, Preview)
        unlink.confirm = preview.token
        self.assertIsInstance(client.media_unlink(unlink), Done)
        self.assertEqual({v['verb'] for v in catalogue() if v['noun'] == 'media'}, {'link', 'unlink', 'list'})
        self.assertTrue(any(v['noun'] == 'admin media' and v['verb'] == 'migrate' for v in catalogue()))
        self.assertEqual(self.registry.activity(project.project.id)[0].actor, self.actor)
        import io
        from contextlib import redirect_stdout
        from t6.apps.cli import main
        env = {'T6_API_URL': 'http://127.0.0.1:%s' % self.server.server_port, 'T6_API_SECRET': 'operator-secret'}
        with patch.dict(os.environ, env), redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main(['media', 'link', project.project.id, 'nas-path', '/other', '--role', 'backup']), 0)
        self.assertEqual(json.loads(out.getvalue())['outcome'], 'preview')

    def test_timeline_list_refuses_an_unknown_project_over_the_api(self) -> None:
        from t6.client import Client
        from t6.verbs import Refused, TimelineListInput
        client = Client('http://127.0.0.1:%s' % self.server.server_port, 'operator-secret')
        refused = client.timeline_list(TimelineListInput(project='t6p_' + 'e' * 24))
        assert isinstance(refused, Refused)
        self.assertEqual(refused.rule, 'project')

    def test_timeline_verbs_over_the_api_and_cli(self) -> None:
        import io
        from contextlib import redirect_stdout
        from t6.apps.cli import main
        from t6.client import Client
        from t6.verbs import Done, MediaLinkInput, Preview, TimelineLinkInput, TimelineListInput
        project = self.registry.register(actor='setup', idempotency_key='timeline-project')
        assert isinstance(project, Registered)
        client = Client('http://127.0.0.1:%s' % self.server.server_port, 'operator-secret')
        resolve = MediaLinkInput(owner=project.project.id, kind='resolve-project', ref='db/show', role='working', idempotency_key='timeline-resolve')
        preview = client.media_link(resolve)
        assert isinstance(preview, Preview)
        resolve.confirm = preview.token
        self.assertIsInstance(client.media_link(resolve), Done)
        from t6.integrations.resolve.agent_heartbeats import AgentHeartbeats
        from t6.integrations.resolve.agent_jobs import agent_identity
        from test_resolve_agent import HEARTBEAT
        AgentHeartbeats(self.registry).record(agent_identity('edit-a'), {**HEARTBEAT, 'projects': {'resolve': ['db/show'], 'premiere': []}})  # the Mac that stamps (#863)
        stamp = 't6t_' + 'c' * 32
        values = TimelineLinkInput(project=project.project.id, timeline='Ep1', stamp=stamp, idempotency_key='timeline-link')
        self.assertEqual(self.request('/v1/timeline/link', values.model_dump(), secret='worker-secret')[1]['rule'], 'permission')
        preview = client.timeline_link(values)
        assert isinstance(preview, Preview)
        values.confirm = preview.token
        done = client.timeline_link(values)
        assert isinstance(done, Done)
        self.assertEqual(done.result['timeline_id'], stamp)
        listed = client.timeline_list(TimelineListInput(project=project.project.id))
        assert isinstance(listed, Done)
        self.assertEqual(listed.result['timelines'][0]['canonical']['resolve_project'], 'db/show')
        env = {'T6_API_URL': 'http://127.0.0.1:%s' % self.server.server_port, 'T6_API_SECRET': 'operator-secret'}
        with patch.dict(os.environ, env), redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main(['timeline', 'link', project.project.id, 'Ep2', '--stamp', 't6t_' + 'd' * 32]), 0)
        self.assertEqual(json.loads(out.getvalue())['outcome'], 'preview')
        with patch.dict(os.environ, env), redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main(['timeline', 'list', project.project.id]), 0)
        self.assertEqual(json.loads(out.getvalue())['result']['timelines'][0]['id'], stamp)

    def test_drive_verbs_over_the_api_need_the_drives_permission(self) -> None:
        from t6.client import Client
        from t6.drives import Drive, DriveStatus
        from t6.drives.sqlite import SqliteDriveStore
        from t6.verbs import DriveReceiveInput, DriveRetireInput, Done, Preview, Refused
        project = self.registry.register(actor='setup', idempotency_key='drive-project')
        assert isinstance(project, Registered)
        drive = SqliteDriveStore(self.registry).add_drive(Drive(serial='SYNTH-API')).id
        client = Client('http://127.0.0.1:%s' % self.server.server_port, 'operator-secret')
        values = DriveReceiveInput(drive=drive, project=project.project.id, idempotency_key='drive-receive')
        refused = client.drive_receive(values)
        assert isinstance(refused, Refused)
        self.assertIn('drives', refused.reason)
        with self.registry._transaction() as db:
            db.execute("INSERT INTO person_permissions VALUES (?, 'drives')", (self.actor,))
        preview = client.drive_receive(values)
        assert isinstance(preview, Preview)
        values.confirm = preview.token
        self.assertIsInstance(client.drive_receive(values), Done)
        retire = DriveRetireInput(drive=drive, project=project.project.id, reason='dead', idempotency_key='drive-retire')
        preview = client.drive_retire(retire)
        assert isinstance(preview, Preview)
        retire.confirm = preview.token
        self.assertIsInstance(client.drive_retire(retire), Done)
        self.assertIs(SqliteDriveStore(self.registry).status(drive), DriveStatus.RETIRED)
        self.assertEqual(self.registry.activity(project.project.id)[0].actor, self.actor)

    def test_delivery_api_uses_configured_spec_and_authenticated_actor(self) -> None:
        from t6.integrations.notion.testing import FakeNotion, package_spec_properties
        fake = FakeNotion()
        fake.add_snapshot_data_source('specs', 'package_specs')
        fake.add_page('specs', package_spec_properties(package_kind='delivery', version='1', advisory_items=('Reference',)))
        self.api.open_notion = lambda _: fake.client()
        self.api.data_sources['package_specs'] = 'specs'
        project = self.registry.register(actor='setup', idempotency_key='delivery-setup')
        assert isinstance(project, Registered)
        with self.registry._transaction() as db:
            db.execute('INSERT INTO deliverables VALUES (?, ?, ?, NULL, NULL, NULL)', ('delivery', project.project.id, 'FTR'))
        body = {'deliverable': 'delivery', 'carrier': 'frameio-share', 'ref': 'share-1', 'idempotency_key': 'deliver'}
        with patch.dict(os.environ, {'T6_NOTION_TOKEN': 'fake'}):
            self.assertEqual(self.request('/v1/deliverable/deliver', body, secret='staff-secret')[1]['outcome'], 'refused')
            preview = self.request('/v1/deliverable/deliver', body)[1]
            self.assertEqual(preview['outcome'], 'preview')
            done = self.request('/v1/deliverable/deliver', {**body, 'confirm': preview['token']})[1]
            self.assertEqual(done['outcome'], 'done')
        from t6.deliverables.package import PackageStore
        package = PackageStore(self.registry, PreviewTokens('signing-key')).get(done['result']['package_id'])
        assert package is not None
        self.assertEqual((package['from_person'], package['recipient'], package['ref']), (self.actor, 'client', 'share-1'))

    def test_permission_writes_require_configured_signing_key(self) -> None:
        with patch.dict(os.environ, {'T6_PREVIEW_SIGNING_KEY': ''}):
            result = self.request('/v1/person/grant', {'person_id': self.staff, 'permission': 'admin'})[1]
        self.assertEqual((result['outcome'], result['rule']), ('refused', 'config'))

    def test_brief_reply_uses_gateway_replier_identity(self) -> None:
        from t6.concerns.concern import ConcernStore
        from t6.verbs import Preview, Done
        project = self.registry.register(actor='setup', idempotency_key='project')
        assert isinstance(project, Registered)
        store = ConcernStore(self.registry, PreviewTokens('signing-key'))
        values = {'project': project.project.id, 'owner': self.actor, 'waiting_on': 'client', 'anchor': 'Waiting on client', 'as_of': '2026-11-01'}
        preview = store.write('raise', values, actor=self.actor, idempotency_key='raise')
        assert isinstance(preview, Preview)
        raised = store.write('raise', values, actor=self.actor, idempotency_key='raise', confirm=preview.token)
        assert isinstance(raised, Done)
        concern = raised.result['concern_id']
        mapping = {'concern': concern, 'chat': '-100', 'message_id': '12', 'idempotency_key': 'map'}
        preview_body = self.request('/v1/concern/record-message', mapping)[1]
        self.assertEqual(preview_body['outcome'], 'preview')
        self.assertEqual(self.request('/v1/concern/record-message', {**mapping, 'confirm': preview_body['token']})[1]['outcome'], 'done')
        self.assertEqual(self.request('/v1/concern/for-message', {'chat': '-100', 'message_id': '12'}, secret='gateway-secret')[1]['result']['concern_ids'], [concern])
        reply = {'concern': concern, 'text': 'Update', 'from_reply': '-100:12', 'message_id': '13', 'idempotency_key': 'reply'}
        self.assertEqual(self.request('/v1/concern/note', reply, secret='gateway-secret')[1]['rule'], 'person')
        headers = {'X-Telegram-User-Id': '43'}
        preview_body = self.request('/v1/concern/note', reply, secret='gateway-secret', headers=headers)[1]
        self.assertEqual(preview_body['outcome'], 'preview')
        self.assertEqual(self.request('/v1/concern/note', {**reply, 'confirm': preview_body['token']}, secret='gateway-secret', headers=headers)[1]['outcome'], 'done')
        record = store.get(concern)
        assert record is not None
        self.assertEqual((record['notes'][0]['actor'], record['notes'][0]['message_id']), (self.staff, '13'))

    def test_offline_write_generates_retry_key(self) -> None:
        from t6.client import Client, Unavailable
        from t6.verbs import ProjectHoldInput
        result = Client(base_url='http://127.0.0.1:1', secret='x', timeout=0.1).project_hold(
            ProjectHoldInput(project='show', reason='pause'))
        assert isinstance(result, Unavailable)
        self.assertTrue(result.idempotency_key)

    def test_project_hold_preview_confirm(self) -> None:
        project = self.registry.register(code='ABC', actor='setup', idempotency_key='setup')
        assert isinstance(project, Registered)
        project_id = project.project.id
        data = {'project': project_id, 'reason': 'pause'}
        preview = self.request('/v1/project/hold', data)[1]
        self.assertEqual(preview['outcome'], 'preview')
        result = self.request('/v1/project/hold', {**data, 'confirm': preview['token'], 'idempotency_key': preview['plan']['idempotency_key']})[1]
        self.assertEqual(result['outcome'], 'done')
        self.assertEqual(result['result']['project_id'], project_id)

    def test_queue_failed_and_dismiss_are_operator_only_over_the_api(self) -> None:
        from t6.apps.worker.internal_queue import InternalJobQueue
        inside = InternalJobQueue(self.registry, max_attempts=1)
        job = inside.submit('main', 'sample.kind', 'k1').job_id
        claim = inside.claim('main', 60)
        assert claim is not None
        inside.fail(job, claim.token, 'boom', retry_in=1)
        self.assertEqual(self.request('/v1/queue/failed', {}, secret='staff-secret')[1]['outcome'], 'refused')
        listed = self.request('/v1/queue/failed', {})[1]
        self.assertEqual([item['job'] for item in listed['result']['jobs']], [job])
        data = {'job': job, 'reason': 'data fixed by hand'}
        self.assertEqual(self.request('/v1/queue/dismiss', data, secret='staff-secret')[1]['outcome'], 'refused')
        preview = self.request('/v1/queue/dismiss', data)[1]
        self.assertEqual(preview['outcome'], 'preview')
        done = self.request('/v1/queue/dismiss', {**data, 'confirm': preview['token'], 'idempotency_key': preview['plan']['idempotency_key']})[1]
        self.assertEqual((done['outcome'], done['result']['state']), ('done', 'dismissed'))
        self.assertEqual(self.request('/v1/queue/failed', {})[1]['result']['jobs'], [])

    def test_service_permissions_and_gateway_delegation(self) -> None:
        project = self.registry.register(code='SERVICE', actor='setup', idempotency_key='service-setup')
        assert isinstance(project, Registered)
        project_id = project.project.id
        data = {'project': project_id, 'reason': 'pause'}
        read = self.request('/v1/project/activity', {'project': project_id}, secret='reports-secret')[1]
        self.assertEqual(read['outcome'], 'done')
        denied = self.request('/v1/project/hold', data, secret='reports-secret')[1]
        self.assertEqual((denied['outcome'], denied['rule']), ('refused', 'permission'))
        preview = self.request('/v1/project/hold', data, secret='worker-secret')[1]
        self.assertEqual(preview['outcome'], 'preview')
        confirmed = self.request('/v1/project/hold', {**data, 'confirm': preview['token'],
                                 'idempotency_key': preview['plan']['idempotency_key']}, secret='worker-secret')[1]
        self.assertEqual(confirmed['outcome'], 'done')
        self.assertEqual(self.registry.activity(project_id)[0].actor, 'worker')
        headers = {'X-Telegram-User-Id': '42'}
        resume = self.request('/v1/project/resume', {'project': project_id}, secret='gateway-secret', headers=headers)[1]
        self.assertEqual(resume['outcome'], 'preview')
        result = self.request('/v1/project/resume', {'project': project_id, 'confirm': resume['token'],
                              'idempotency_key': resume['plan']['idempotency_key']},
                              secret='gateway-secret', headers=headers)[1]
        self.assertEqual(result['outcome'], 'done')
        self.assertEqual(self.registry.activity(project_id)[0].actor, self.actor)
        denied = self.request('/v1/project/hold', data, secret='gateway-secret',
                              headers={'X-Telegram-User-Id': '43'})[1]
        self.assertEqual((denied['outcome'], denied['rule']), ('refused', 'permission'))

    def test_job_order_raise_preview_confirm_and_permissions(self) -> None:
        from contextlib import nullcontext

        project = self.registry.register(actor='setup', idempotency_key='jo-setup')
        assert isinstance(project, Registered)
        with self.registry._transaction() as db:
            db.execute("INSERT INTO person_permissions VALUES (?, 'coordinator')", (self.actor,))
        self.api.open_notion = lambda _: nullcontext(None)
        data = {'file_contents': '{}', 'data_sources_contents': '{}'}
        for verb, inputs in (
            ('raise', data), ('assign', {'jo': 'x', 'person': 'x'}),
            ('reassign', {'jo': 'x', 'person': 'x', 'reason': 'r'}),
            ('note', {'jo': 'x', 'text': 'note'}),
        ):
            denied = self.request('/v1/jo/' + verb, inputs, secret='staff-secret')[1]
            self.assertEqual((denied['outcome'], denied['rule']), ('refused', 'permission'))
        with patch.dict(os.environ, {'T6_NOTION_TOKEN': 'secret'}), \
             patch('t6.apps.cli._read_data_sources', return_value={'job_orders': 'jo'}), \
             patch('t6.apps.cli_jo.prepare_fields', return_value={'project_id': project.project.id}):
            preview = self.request('/v1/jo/raise', data)[1]
            self.assertEqual(preview['outcome'], 'preview')
            self.assertRegex(preview['plan']['idempotency_key'], r'^[0-9a-f]+$')
            result = self.request('/v1/jo/raise', {**data, 'confirm': preview['token'],
                                  'idempotency_key': preview['plan']['idempotency_key']})[1]
        self.assertEqual(result['outcome'], 'done')
        self.assertEqual(self.registry.audit(result['result']['jo_id'])[0].actor, self.actor)

    def test_job_order_raise_with_fields_needs_no_uploads_and_uses_the_server_data_source(self) -> None:
        from contextlib import nullcontext

        project = self.registry.register(actor='setup', idempotency_key='jo-fields-setup')
        assert isinstance(project, Registered)
        with self.registry._transaction() as db:
            db.execute("INSERT INTO person_permissions VALUES (?, 'coordinator')", (self.actor,))
        self.api.open_notion = lambda _: nullcontext(None)
        self.api.data_sources['job_orders'] = 'jo'
        fields = {'project_id': project.project.id, 'name': 'SHOW - AE - JO #1', 'telegram_key': '-100:1'}
        with patch.dict(os.environ, {'T6_NOTION_TOKEN': 'secret'}):
            preview = self.request('/v1/jo/raise', {'fields': fields})[1]
            self.assertEqual(preview['outcome'], 'preview')
            self.assertNotIn('watermark', preview['plan']['fields'])
            result = self.request('/v1/jo/raise', {'fields': fields, 'confirm': preview['token'],
                                  'idempotency_key': preview['plan']['idempotency_key']})[1]
            self.assertEqual((result['outcome'], result['result']['page_id']), ('done', None))
            self.assertEqual(result['result']['project_id'], project.project.id)
            self.assertIsInstance(result['result']['sync_intent_id'], int)
            for body in ({}, {'fields': fields, 'file_contents': '{}'}, {'fields': {**fields, 'bogus': 1}}):
                refused = self.request('/v1/jo/raise', body)[1]
                self.assertEqual((refused['outcome'], refused['rule']), ('refused', 'input'))
            # A path sent with no uploaded contents is dropped, never opened.
            for paths in ({'file': '/etc/hosts'}, {'file': '/etc/hosts', 'data_sources': '/etc/hosts'}):
                refused = self.request('/v1/jo/raise', paths)[1]
                self.assertEqual((refused['outcome'], refused['rule']), ('refused', 'input'))
            nobody = self.request('/v1/jo/raise', {'fields': {'name': 'No Project'}, 'idempotency_key': 'np'})[1]
            self.assertEqual((nobody['outcome'], nobody['rule']), ('refused', 'project'))
            flagged = {'fields': {'name': 'No Project', 'status': 'Needs Intake Review'}, 'no_project': True}
            preview = self.request('/v1/jo/raise', flagged)[1]
            done = self.request('/v1/jo/raise', {**flagged, 'confirm': preview['token'],
                                'idempotency_key': preview['plan']['idempotency_key']})[1]
        self.assertEqual((done['outcome'], done['result']['project_id']), ('done', None))

    def message_setup(self) -> tuple[Any, str, str, str]:
        """A fake Notion with Job Orders and Contacts, a Project, and a Person whose Contact ends the shift at 10 PM."""
        from t6.integrations.notion.generated import ContactsRow
        from t6.integrations.notion.testing import FakeNotion, select, title

        fake = FakeNotion()
        fake.add_snapshot_data_source('jo', 'job_orders')
        fake.add_snapshot_data_source('contacts', 'contacts')
        contact = fake.add_page('contacts', {ContactsRow.notion_name('name'): title('Ana Example'), ContactsRow.notion_name('end_of_shift'): select('10:00 PM')})
        project = self.registry.register(actor='setup', idempotency_key='jo-message-setup', notion_page_id='aaaa' * 8)
        assert isinstance(project, Registered)
        person = 't6n_' + '7' * 32
        with self.registry._transaction() as db:
            db.execute("INSERT INTO person_permissions VALUES (?, 'coordinator')", (self.actor,))
            db.execute("INSERT INTO persons VALUES (?, 'staff', '[]', '[]', NULL, 0, 1)", (person,))
            db.execute("INSERT INTO bindings (system, page_id, project_id, bound_at, active) VALUES ('notion', ?, ?, 'now', 1)", (str(contact['id']).replace('-', ''), person))
        self.api.open_notion = lambda _: fake.client()
        self.api.data_sources['job_orders'] = 'jo'
        return fake, project.project.id, person, 'aaaa' * 8

    def raise_from_message(self, message: dict[str, Any], fields: dict[str, Any] | None = None, **more: Any) -> tuple[Any, Any]:
        body = {'message': message, 'fields': fields or {}, **more}
        preview = self.request('/v1/jo/raise', body)[1]
        if preview['outcome'] != 'preview':
            return preview, None
        done = self.request('/v1/jo/raise', {**body, 'confirm': preview['token'], 'idempotency_key': preview['plan']['idempotency_key']})[1]
        return preview, done

    def test_job_order_raise_from_a_message_builds_every_rule_value(self) -> None:
        _, project, person, page = self.message_setup()
        message = {'header_text': 'ORC - TO - JO #062', 'deadline_text': 'end of shift if kaya', 'posted_at': '2026-11-12T09:00:00+08:00',
                   'chat_id': -100123, 'message_id': 456, 'assignees': [person], 'project': project}
        with patch.dict(os.environ, {'T6_NOTION_TOKEN': 'secret'}):
            preview, done = self.raise_from_message(message, {'status': 'Needs Intake Review', 'watchdog_notes': 'Deadline as posted: end of shift'})
        plan = preview['plan']
        expected: dict[str, Any] = {'name': 'ORC - TOC - JO #062', 'jo_number': '#062', 'department': 'TOC', 'deadline': '2026-11-12T22:00:00+08:00',
                    'deadline_source': 'shift', 'deadline_findings': [], 'telegram_key': '-100123:456', 'duplicate_key': page + '|62', 'jo_id': None}
        self.assertEqual({key: plan[key] for key in expected}, expected)
        self.assertEqual(plan['fields']['name'], 'ORC - TOC - JO #062')
        self.assertEqual(plan['fields']['watchdog_notes'], 'Deadline as posted: end of shift')
        self.assertEqual(done['outcome'], 'done')
        self.assertEqual({key: done['result'][key] for key in expected if key != 'jo_id'}, {key: value for key, value in expected.items() if key != 'jo_id'})
        self.assertTrue(done['result']['jo_id'].startswith('t6j_'))
        with self.registry._transaction() as db:
            stored = json.loads(db.execute('SELECT fields FROM job_orders WHERE id = ?', (done['result']['jo_id'],)).fetchone()[0])
        self.assertEqual((stored['number'], stored['department'], stored['telegram_key']), ('#062', 'TOC', '-100123:456'))

    def test_job_order_raise_resolves_tomorrow_like_the_deadline_rule(self) -> None:
        _, project, person, _ = self.message_setup()
        base = {'posted_at': '2026-11-12T09:00:00+08:00', 'chat_id': '-100123', 'message_id': '20', 'project': project,
                'header_text': 'ORC - TO - JO #8', 'deadline_text': 'tomorrow'}
        with patch.dict(os.environ, {'T6_NOTION_TOKEN': 'secret'}):
            preview, _ = self.raise_from_message({**base, 'assignees': [person]})
            self.assertEqual((preview['plan']['deadline'], preview['plan']['deadline_source']), ('2026-11-13T22:00:00+08:00', 'shift'))
            preview, _ = self.raise_from_message({**base, 'message_id': '21', 'assignees': []})
            self.assertEqual((preview['plan']['deadline'], preview['plan']['deadline_source']), ('2026-11-13T23:59:00+08:00', 'fallback'))
            self.assertEqual([f['code'] for f in preview['plan']['deadline_findings']], ['shift_fallback'])

    def test_job_order_raise_from_a_message_findings_fallbacks_and_refusals(self) -> None:
        _, project, person, _ = self.message_setup()
        base = {'posted_at': '2026-11-12T09:00:00+08:00', 'chat_id': '-100123', 'message_id': '9', 'project': project}
        with patch.dict(os.environ, {'T6_NOTION_TOKEN': 'secret'}):
            # No assignee: end of shift falls back to 23:59 and says so, with the Person ID and never a name.
            preview, _ = self.raise_from_message({**base, 'header_text': 'ORC - AE - JO #7', 'deadline_text': 'end of shift', 'assignees': []})
            self.assertEqual((preview['plan']['deadline'], preview['plan']['deadline_source']), ('2026-11-12T23:59:00+08:00', 'fallback'))
            self.assertEqual([f['code'] for f in preview['plan']['deadline_findings']], ['shift_fallback'])
            # A header that does not parse: the Name is the text, the number and Department come from the model's reading.
            preview, _ = self.raise_from_message({**base, 'message_id': '10', 'header_text': 'Orchid rush job', 'number_text': 'No. 12',
                                                   'department_text': 'to', 'deadline_text': ''})
            plan = preview['plan']
            self.assertEqual((plan['name'], plan['jo_number'], plan['department'], plan['deadline'], plan['deadline_source']),
                             ('Orchid rush job', '#12', 'TOC', None, 'blank'))
            # An unknown Department is a finding, not a refusal, and the Name falls back to the text.
            preview, _ = self.raise_from_message({**base, 'message_id': '11', 'header_text': 'ORC - ZZZ - JO #3'})
            self.assertEqual((preview['plan']['department'], preview['plan']['name'], preview['plan']['department_findings']),
                             (None, 'ORC - ZZZ - JO #3', [{'code': 'unknown_department', 'params': {'token': 'ZZZ'}}]))
            for rule_field in ('name', 'number', 'department', 'deadline', 'telegram_key'):
                refused = self.raise_from_message({**base, 'header_text': 'ORC - AE - JO #7'}, {rule_field: 'x'})[0]
                self.assertEqual((refused['outcome'], refused['rule']), ('refused', 'input'))
            for gap in ({'chat_id': None}, {'message_id': ''}):
                refused = self.raise_from_message({**base, 'header_text': 'ORC - AE - JO #7', **gap})[0]
                self.assertEqual((refused['outcome'], refused['rule']), ('refused', 'input'))
            refused = self.raise_from_message({**base, 'header_text': 'ORC - AE - JO #7', 'assignees': ['t6n_' + '8' * 32]})[0]
            self.assertEqual((refused['outcome'], refused['rule']), ('refused', 'person'))
            status, _ = self.request('/v1/jo/raise', {'message': {**base, 'posted_at': '2026-11-12T09:00:00'}, 'fields': {}})
            self.assertEqual(status, 422)

    def test_job_order_raise_preview_returns_cc_ids_with_standing_cc(self) -> None:
        _, project, person, _ = self.message_setup()
        standing = '11111111-1111-1111-1111-111111111111'
        extra = '22222222-2222-2222-2222-222222222222'
        message = {'header_text': 'ORC - TO - JO #063', 'deadline_text': '', 'posted_at': '2026-11-12T09:00:00+08:00',
                   'chat_id': -100123, 'message_id': 457, 'assignees': [person], 'cc': [extra], 'project': project}
        with patch.dict(os.environ, {'T6_NOTION_TOKEN': 'secret', 'T6_STANDING_CC': standing}):
            preview, done = self.raise_from_message(message)
        self.assertEqual(preview['plan']['cc_ids'], [extra, standing])
        self.assertEqual(preview['plan']['fields']['cc_ids'], [extra, standing])
        self.assertEqual(done['result']['cc_ids'], [extra, standing])

    def test_job_order_raise_accepts_unbound_contact_page_id_for_end_of_shift(self) -> None:
        from t6.integrations.notion.generated import ContactsRow
        from t6.integrations.notion.testing import select, title

        fake, project, _, _ = self.message_setup()
        unbound = fake.add_page('contacts', {ContactsRow.notion_name('name'): title('Secret Freelancer'), ContactsRow.notion_name('end_of_shift'): select('6:00 PM')})
        no_shift = fake.add_page('contacts', {ContactsRow.notion_name('name'): title('No Shift Freelancer')})
        base = {'header_text': 'ORC - TO - JO #064', 'deadline_text': 'end of shift', 'posted_at': '2026-11-12T09:00:00+08:00',
                'chat_id': -100123, 'project': project}
        with patch.dict(os.environ, {'T6_NOTION_TOKEN': 'secret'}):
            preview, _ = self.raise_from_message({**base, 'message_id': 458, 'assignees': [unbound['id']]})
            self.assertEqual((preview['plan']['deadline'], preview['plan']['deadline_source']), ('2026-11-12T18:00:00+08:00', 'shift'))
            fallback, _ = self.raise_from_message({**base, 'message_id': 459, 'assignees': [no_shift['id']]})
            self.assertEqual((fallback['plan']['deadline'], fallback['plan']['deadline_source']), ('2026-11-12T23:59:00+08:00', 'fallback'))
            self.assertNotIn('No Shift Freelancer', json.dumps(fallback['plan']['deadline_findings']))
            missing = self.raise_from_message({**base, 'message_id': 460, 'assignees': ['99999999-9999-9999-9999-999999999999']})[0]
            self.assertEqual((missing['outcome'], missing['rule']), ('refused', 'person'))

    def test_department_aliases_setting_adds_an_alias(self) -> None:
        _, project, _, _ = self.message_setup()
        message = {'header_text': 'ORC - ED - JO #7', 'posted_at': '2026-11-12T09:00:00+08:00', 'chat_id': 1, 'message_id': 2, 'project': project}
        with patch.dict(os.environ, {'T6_NOTION_TOKEN': 'secret'}):
            self.assertIsNone(self.raise_from_message(message)[0]['plan']['department'])
            with patch.dict(os.environ, {'T6_DEPARTMENT_ALIASES': '{"ed": "AE"}'}):
                plan = self.raise_from_message({**message, 'message_id': 3})[0]['plan']
                self.assertEqual((plan['department'], plan['name']), ('AE', 'ORC - AE - JO #7'))
            with patch.dict(os.environ, {'T6_DEPARTMENT_ALIASES': '[1]'}):
                self.assertEqual(self.raise_from_message(message)[0]['rule'], 'config')

    def test_jo_find_by_chat_and_message_and_by_duplicate_key(self) -> None:
        from t6.integrations.notion.generated import JobOrdersRow
        from t6.integrations.notion.testing import relation, rich_text, title

        fake, project, _, page = self.message_setup()
        jo = JobOrdersRow
        fake.add_page('jo', {jo.notion_name('name'): title('Raised'), jo.notion_name('telegram_key'): rich_text('-100123:456'),
                             jo.notion_name('jo_number'): rich_text('#062'), jo.notion_name('projects'): relation(page)})
        fake.add_page('jo', {jo.notion_name('name'): title('Other'), jo.notion_name('jo_number'): rich_text('#63'), jo.notion_name('projects'): relation(page)})
        with patch.dict(os.environ, {'T6_NOTION_TOKEN': 'secret'}):
            for body in ({'chat_id': -100123, 'message_id': 456}, {'telegram_key': '-100123:456'}, {'project': project, 'number': 62},
                         {'project': page, 'number': '#62'}):
                found = self.request('/v1/jo/find', body)[1]
                self.assertEqual([o['name'] for o in found['result']['job_orders']], ['Raised'], body)
            self.assertEqual(self.request('/v1/jo/find', {'chat_id': 1, 'message_id': 2})[1]['result']['job_orders'], [])
            for body in ({}, {'chat_id': 1}, {'telegram_key': 'a:1', 'chat_id': 1, 'message_id': 2}, {'project': project}, {'project': project, 'number': 'x'}):
                refused = self.request('/v1/jo/find', body)[1]
                self.assertEqual((refused['outcome'], refused['rule']), ('refused', 'input'), body)

    def test_service_grant_configuration_validation(self) -> None:
        self.assertEqual(service_permissions_from_env({'T6_API_SERVICE_PERMISSIONS': '{"worker": ["operator"]}'}),
                         {'worker': frozenset({'operator'})})
        self.assertEqual(service_permissions_from_env({'T6_API_SERVICE_PERMISSIONS': '{"reports": ["unmasked"]}'}),
                         {'reports': frozenset({'unmasked'})})
        self.assertEqual(service_permissions_from_env({'T6_API_SERVICE_PERMISSIONS': '{"reports": ["agent_usage"]}'}),
                         {'reports': frozenset({'agent_usage'})})
        self.assertEqual(service_permissions_from_env({'T6_API_SERVICE_PERMISSIONS': '{"fleet-page": ["agent_usage"]}'}),
                         {'fleet-page': frozenset({'agent_usage'})})
        for value in ('{"unknown": ["operator"]}', '{"worker": ["bogus"]}', '{"worker": "operator"}', '{"reports": ["pipeline"]}'):  # pipeline: Persons only
            with self.assertRaises(ValueError):
                service_permissions_from_env({'T6_API_SERVICE_PERMISSIONS': value})
        with self.assertRaises(ValueError):
            People(self.registry, PreviewTokens('test'), service_permissions={'reports': frozenset({'pipeline'})})

    def test_gateway_taps_identity_rules_and_audit(self) -> None:
        people = self.api.people
        store = ActionStore(self.tmp.name + '/actions')
        operator = OperatorService(self.registry, store, [42], people=people)
        app = WebhookApp(self.queue, ServerConfig(operator_ids=(42,)), registry=self.registry, operator=operator)
        api = VerbAPI(people, self.queue, {'gateway-secret': 'gateway', 'other-secret': 'worker'}, lambda _: None, app)
        action, _ = operator.offer_unbound_page('page', 'Show')
        operator.delivered(action.token, 1, 123)

        def tap(who: int, secret: str = 'gateway-secret', key: str = 'tap-1', header: str | None = None) -> Any:
            body = {'data': f'op:{action.token}:skip', 'from': {'id': who}, 'chat': 42, 'message_id': 123}
            headers = {'Authorization': 'Bearer ' + secret, 'X-Telegram-User-Id': header or str(who), 'Idempotency-Key': key}
            return api(Request('POST', '/tap', headers, json.dumps(body).encode()))

        self.assertEqual(tap(42, 'other-secret').status, 403)
        self.assertEqual(tap(42, header='43').status, 400)
        self.assertEqual(tap(99).body['outcome'], 'rejected')
        self.assertEqual(store.rejections()[-1][0], 'no_person')
        self.assertEqual(tap(43).body['outcome'], 'rejected')
        self.assertEqual(tap(42).body['outcome'], 'skipped')
        self.assertEqual(tap(42).body['outcome'], 'already_handled')
        with self.registry._transaction() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM audit WHERE action = 'tap_accepted' AND actor = ?", (self.actor,)).fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM activity WHERE action = 'tap_accepted' AND actor = ?", (self.actor,)).fetchone()[0], 1)

        headers = {'Authorization': 'Bearer gateway-secret', 'X-Telegram-User-Id': '42', 'Idempotency-Key': 'generic'}
        generic = Request('POST', '/tap', headers, json.dumps({'data': 'approve:page', 'from': {'id': 42}}).encode())
        self.assertTrue(api(generic).body['created'])
        self.assertFalse(api(generic).body['created'])
        with self.registry._transaction() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM audit WHERE action='tap_accepted' AND json_extract(after, '$.key')='generic'").fetchone()[0], 0)
        denied = Request('POST', '/tap', {**headers, 'X-Telegram-User-Id': '43', 'Idempotency-Key': 'denied'}, json.dumps({'data': 'approve:page', 'from': {'id': 43}}).encode())
        self.assertEqual(api(denied).body['outcome'], 'rejected')
        headers['Idempotency-Key'] = 'command'
        command = Request('POST', '/tap', headers, json.dumps({'kind': 'command', 'command': 'project',
                          'from': {'id': 42}, 'chat': 42}).encode())
        self.assertEqual(api(command).body['outcome'], 'opened')
        self.assertEqual(api(command).body['outcome'], 'already_handled')

class ClientTests(VerbAPITests):
    def test_client_registry_and_retry(self) -> None:
        from t6.client import Client, Unavailable
        from t6.verbs import ProjectHoldInput, ActivityInput, Preview, Done, VERBS
        client = Client('http://127.0.0.1:%s' % self.server.server_port, 'operator-secret')
        for entry in VERBS:
            self.assertTrue(callable(getattr(client, (entry.noun + ('_' + entry.verb if entry.verb else '')).replace('-', '_').replace(' ', '_'))))
        project = self.registry.register(code='RETRY', actor='setup', idempotency_key='setup-retry')
        assert isinstance(project, Registered)
        inputs = ProjectHoldInput(project=project.project.id, reason='pause', idempotency_key='retry-key')
        offline = Client('http://127.0.0.1:1', 'operator-secret', timeout=1)
        self.assertIsInstance(offline.project_activity(ActivityInput(project=project.project.id)), Unavailable)
        failed = offline.project_hold(inputs)
        assert isinstance(failed, Unavailable)
        self.assertEqual(failed.idempotency_key, 'retry-key')
        preview = client.project_hold(inputs)
        assert isinstance(preview, Preview)
        inputs.confirm = preview.token
        self.assertIsInstance(client.project_hold(inputs), Done)
        inputs.confirm = None
        replay = client.project_hold(inputs)
        assert isinstance(replay, Preview)
        inputs.confirm = replay.token
        self.assertIsInstance(client.project_hold(inputs), Done)
        self.assertEqual(len([a for a in self.registry.activity(project.project.id) if a.action == 'project_hold']), 1)

    def test_api_error_carries_the_http_status(self) -> None:
        from t6.client import APIError, Client
        from t6.verbs import DriveListInput
        client = Client('http://127.0.0.1:%s' % self.server.server_port, 'wrong-secret')
        with self.assertRaises(APIError) as refused:
            client.drive_list(DriveListInput())
        self.assertEqual(refused.exception.status, 401)
        self.assertIn('401', str(refused.exception))

    def test_client_job_order_raise_preview_confirm(self) -> None:
        from contextlib import nullcontext
        from pathlib import Path
        from t6.client import Client
        from t6.verbs import Done, JoRaiseInput, Preview

        project = self.registry.register(actor='setup', idempotency_key='client-jo')
        assert isinstance(project, Registered)
        with self.registry._transaction() as db:
            db.execute("INSERT INTO person_permissions VALUES (?, 'coordinator')", (self.actor,))
        self.api.open_notion = lambda _: nullcontext(None)
        draft = Path(self.tmp.name) / 'jo.json'
        sources = Path(self.tmp.name) / 'sources.json'
        draft.write_text('{}')
        sources.write_text('{}')
        inputs = JoRaiseInput(file=draft, data_sources=sources)
        client = Client('http://127.0.0.1:%s' % self.server.server_port, 'operator-secret')
        with patch.dict(os.environ, {'T6_NOTION_TOKEN': 'secret'}), \
             patch('t6.apps.cli._read_data_sources', return_value={'job_orders': 'jo'}), \
             patch('t6.apps.cli_jo.prepare_fields', return_value={'project_id': project.project.id}):
            preview = client.jo_raise(inputs)
            assert isinstance(preview, Preview)
            inputs.idempotency_key = preview.plan['idempotency_key']
            inputs.confirm = preview.token
            self.assertIsInstance(client.jo_raise(inputs), Done)

    def test_client_tap(self) -> None:
        from t6.client import Client
        self.api.tap_app = WebhookApp(self.queue, ServerConfig(), registry=self.registry)
        client = Client('http://127.0.0.1:%s' % self.server.server_port,
                        'gateway-secret', telegram_user_id=42)
        payload = {'data': 'approve:page', 'from': {'id': 42}}
        first = client.tap(payload, idempotency_key='client-tap')
        second = client.tap(payload, idempotency_key='client-tap')
        assert isinstance(first, dict) and isinstance(second, dict)
        self.assertTrue(first['created'])
        self.assertFalse(second['created'])

    def test_file_contents_and_missing_configuration(self) -> None:
        from pathlib import Path
        from t6.client import Client, Unavailable
        from t6.verbs import ActivityInput, JoFormatInput, Done
        with patch.dict(os.environ, {}, clear=True):
            result = Client().project_activity(ActivityInput(project='x'))
            assert isinstance(result, Unavailable)
            self.assertIn('T6_API_URL', result.reason)
            self.assertIn('T6_API_SECRET', result.reason)
        path = Path(self.tmp.name) / 'draft.txt'
        path.write_text('SHOW - TOC - JO #1\nTitle: Test', encoding='utf-8')
        client = Client('http://127.0.0.1:%s' % self.server.server_port, 'operator-secret')
        result = client.jo_format(JoFormatInput(file=path))
        self.assertIsInstance(result, Done)
        status, _ = self.request('/v1/jo/format', {'file': str(path)})
        self.assertEqual(status, 422)

    def test_mapping_apply_previews_and_confirms_through_the_client_with_a_local_file(self) -> None:
        import json as jsonlib
        from pathlib import Path
        from t6.client import Client
        from t6.verbs import Done, DriveMappingApplyInput, Preview
        with self.registry._transaction() as db:
            db.execute("INSERT INTO person_permissions VALUES (?, 'drives')", (self.actor,))
        project = self.registry.register(actor='setup', idempotency_key='synthetic-mapping-api')
        assert isinstance(project, Registered)
        path = Path(self.tmp.name) / 'mapping.json'
        path.write_text(jsonlib.dumps([{'name': 'SYNTHETIC SHOW', 'project': project.project.id, 'certain': True},
                                       {'name': 'SYNTHETIC OTHER', 'project': None, 'certain': False}]))
        client = Client('http://127.0.0.1:%s' % self.server.server_port, 'operator-secret')
        inputs = DriveMappingApplyInput(file=path, idempotency_key='map-api-1')
        preview = client.drive_mapping_apply(inputs)
        self.assertIsInstance(preview, Preview)
        assert isinstance(preview, Preview)
        # The API stores the upload under a new temporary path on every call: the token must not depend on it.
        done = client.drive_mapping_apply(DriveMappingApplyInput(file=path, idempotency_key='map-api-1', confirm=preview.token))
        self.assertIsInstance(done, Done)
        with self.registry._transaction() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM drive_project_mapping').fetchone()[0], 1)

    def test_mapping_apply_names_a_blank_entry_and_propose_needs_no_output_file(self) -> None:
        import json as jsonlib
        from pathlib import Path
        from t6.client import Client
        from t6.verbs import DriveMappingApplyInput, DriveMappingProposeInput, Refused
        with self.registry._transaction() as db:
            db.execute("INSERT INTO person_permissions VALUES (?, 'drives')", (self.actor,))
        path = Path(self.tmp.name) / 'blank.json'
        path.write_text(jsonlib.dumps([{'name': ' - ', 'project': None, 'certain': False}]))
        client = Client('http://127.0.0.1:%s' % self.server.server_port, 'operator-secret')
        refused = client.drive_mapping_apply(DriveMappingApplyInput(file=path, idempotency_key='map-blank'))
        assert isinstance(refused, Refused)
        self.assertEqual(refused.rule, 'mapping')
        self.assertIn("' - '", refused.reason)
        self.assertNotIn('output', DriveMappingProposeInput.model_json_schema().get('required', []))
        self.assertFalse({'file', 'data_sources', 'workbook'} & set(DriveMappingProposeInput.model_json_schema().get('required', [])))

    def test_cli_and_health_use_http(self) -> None:
        import io
        from contextlib import redirect_stdout
        from t6.apps.cli import main
        project = self.registry.register(code='CLI', actor='setup', idempotency_key='setup-cli')
        assert isinstance(project, Registered)
        env = {'T6_API_URL': 'http://127.0.0.1:%s' % self.server.server_port, 'T6_API_SECRET': 'operator-secret'}
        with patch.dict(os.environ, env), redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main(['project', 'hold', project.project.id, '--reason', 'pause']), 0)
        preview = json.loads(out.getvalue())
        self.assertEqual(preview['outcome'], 'preview')
        with patch.dict(os.environ, env), redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main(['project', 'hold', project.project.id, '--reason', 'pause',
                                   '--idempotency-key', preview['plan']['idempotency_key'],
                                   '--confirm', preview['token']]), 0)
        self.assertEqual(json.loads(out.getvalue())['outcome'], 'done')
        with patch.dict(os.environ, env), redirect_stdout(io.StringIO()) as out:
            main(['health'])
        self.assertIsInstance(json.loads(out.getvalue())['api']['schema_version'], int)

    def test_frameio_project_verbs_are_staff_write_verbs_and_refuse_clients_freelancers_and_vendors(self) -> None:
        from t6.client import Client
        from t6.verbs import Done, FrameioProjectInput, Preview, Refused
        entries = {v['verb']: v for v in catalogue() if v['noun'] == 'frameio'}
        self.assertEqual(set(entries), {'project link', 'project unlink'})
        for entry in entries.values():
            self.assertEqual((entry['role'], entry['read_only']), ('staff', False))
        client_person, vendor, freelancer = 't6n_' + '3' * 32, 't6n_' + '4' * 32, 't6n_' + '5' * 32
        with self.registry._transaction() as db:
            for person, kind, telegram in ((client_person, 'client', 44), (vendor, 'vendor', 45), (freelancer, 'freelancer', 46)):
                db.execute("INSERT INTO persons VALUES (?, ?, '[]', '[]', ?, 0, 1)", (person, kind, telegram))
        self.api.secrets.update({'client-secret': client_person, 'vendor-secret': vendor, 'freelancer-secret': freelancer})
        project = self.registry.register(actor='setup', idempotency_key='fio-project')
        assert isinstance(project, Registered)
        body = {'project': project.project.id, 'frameio_project': 'fp1', 'idempotency_key': 'fio-link'}
        self.assertEqual(self.request('/v1/frameio/project/link', body, secret='worker-secret')[1]['rule'], 'permission')
        for secret in ('client-secret', 'vendor-secret', 'freelancer-secret'):
            self.assertEqual(self.request('/v1/frameio/project/link', body, secret=secret)[1]['outcome'], 'refused')
        staff = Client('http://127.0.0.1:%s' % self.server.server_port, 'staff-secret')
        inputs = FrameioProjectInput(project=project.project.id, frameio_project='fp1', idempotency_key='fio-link')
        preview = staff.frameio_project_link(inputs)
        assert isinstance(preview, Preview)
        inputs.confirm = preview.token
        self.assertIsInstance(staff.frameio_project_link(inputs), Done)
        other = FrameioProjectInput(project=project.project.id, frameio_project='fp1', idempotency_key='fio-unlink')
        preview = staff.frameio_project_unlink(other)
        assert isinstance(preview, Preview)
        other.confirm = preview.token
        self.assertIsInstance(staff.frameio_project_unlink(other), Done)
