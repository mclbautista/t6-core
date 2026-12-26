"""The staff pipeline page (t6-core #925): the `crm pipeline` read verb over the API, and the page over HTTP."""
import json
import os
import re
import urllib.error
import urllib.request
from typing import Any
from unittest.mock import patch

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from crm_helper import ADA, BEN, STALE, CrmCase, manila
from http_helper import start_test_server
from test_crm_import import SERIAL_DEC_1, Tab
from test_list_panel import BOT_ID, PanelTests
from t6.ids import EntityKind, T6Id
from t6.integrations.notion.testing import FakeNotion, relation, select, title
from t6.studios.sheet_log import KIND, CrmSheetLog
from t6.apps.server import ServerConfig, WebhookApp
from t6.apps.server.http import PUBLIC_BODY_LIMITS, make_server
from t6.apps.server.panel import Panel, PanelConfig
from t6.apps.server.pipeline_page import PIPELINE_PAGE
from t6.apps.worker.client import WorkerJob


class PipelineCase(CrmCase):
    def setUp(self) -> None:
        super().setUp()
        env = patch.dict(os.environ, {'T6_NOTION_TOKEN': 'fake'})
        env.start()
        self.addCleanup(env.stop)
        self.notion = FakeNotion()
        for source in ('projects', 'contacts', 'studios'):
            self.notion.add_snapshot_data_source(source, source)
        self.olive = self.notion.add_page('contacts', {'Name': title('Olive Owner')})['id']
        self.pat = self.notion.add_page('contacts', {'Name': title('Pat Producer')})['id']
        self.api.data_sources = {name: name for name in ('projects', 'contacts', 'studios')}
        self.api.open_notion = lambda _: self.notion.client()
        with self.registry._transaction() as db:
            db.execute("INSERT INTO person_permissions VALUES (?, 'pipeline')", (ADA,))

    def lead(self, name: str, status: str | None, registered: str = '2026-11-01', owner: str | None = None) -> str:
        properties: dict[str, Any] = {'Name': title(name)}
        if status:
            properties['Status'] = select(status)
        if owner:
            properties['Lead Owner'] = relation(owner)
        page = self.notion.add_page('projects', properties)['id']
        now, self.now = self.now, manila(registered + 'T09:00')
        project = self.project(page)
        self.now = now
        return project

    def pipeline(self, **inputs: Any) -> dict[str, Any]:
        return self.done('pipeline', inputs)


class PipelineReadTests(PipelineCase):
    def test_open_leads_longest_without_contact_first_with_real_names_and_no_ids(self) -> None:
        self.lead('Quiet Show', 'Leads', '2026-10-01', self.olive)
        recent = self.lead('Recent Show', 'Negotiations', '2026-10-01', self.pat)
        self.done('log', {'project': recent, 'kind': 'call', 'date': '2026-11-30'})
        for name, status in (('Lost Show', 'Lost'), ('Later Show', 'Malayo Pa'), ('Blank Show', None), ('Running Show', 'In-Progress')):
            self.lead(name, status)
        result = self.pipeline()
        self.assertEqual(result['leads'], [
            {'name': 'Quiet Show', 'stage': 'Leads', 'lead_owners': ['Olive Owner'], 'last_contact': '2026-10-01', 'days_since_contact': 61, 'cold': True},
            {'name': 'Recent Show', 'stage': 'Negotiations', 'lead_owners': ['Pat Producer'], 'last_contact': '2026-11-30', 'days_since_contact': 1, 'cold': False}])
        self.assertEqual(result['lead_owners'], ['Olive Owner', 'Pat Producer'])
        self.assertNotIn('t6p_', json.dumps(result))
        filtered = self.pipeline(lead_owner='Pat Producer')
        self.assertEqual(([lead['name'] for lead in filtered['leads']], filtered['lead_owners']), (['Recent Show'], ['Olive Owner', 'Pat Producer']))

    def test_due_quotes_and_billing_oldest_first_also_after_in_progress(self) -> None:
        lead, running = self.lead('Lead Show', 'Leads'), self.lead('Running Show', 'In-Progress')
        lost, later = self.lead('Lost Show', 'Lost'), self.lead('Later Show', 'Malayo Pa')
        for project, kind, remind, done in ((running, 'billing', '2026-11-20', False), (lead, 'quote', '2026-12-01', False), (lead, 'quote', '2026-12-02', False),
                                            (lead, 'quote', '2026-11-01', True), (lead, 'call', '2026-11-01', False), (lost, 'billing', '2026-11-01', False),
                                            (later, 'quote', '2026-11-01', False)):
            self.done('log', {'project': project, 'kind': kind, 'remind_on': remind, 'done': done, 'note': 'Synthetic', 'by': 'Casey'})
        self.assertEqual(self.pipeline()['due'], [
            {'project': 'Running Show', 'kind': 'billing', 'remind_on': '2026-11-20', 'note': 'Synthetic', 'link': None, 'by': 'Casey'},
            {'project': 'Lead Show', 'kind': 'quote', 'remind_on': '2026-12-01', 'note': 'Synthetic', 'link': None, 'by': 'Casey'}])

    def test_rows_that_did_not_import_are_listed_until_they_are_fixed(self) -> None:
        show = self.lead('Lead Show', 'Leads')
        tab = Tab()
        row = tab.type(date=SERIAL_DEC_1, project=f'Lead Show · {show}', kind='lunch', note='Synthetic')
        job = CrmSheetLog(self.registry, lambda: tab, tab)
        job.handle(WorkerJob(1, 'main', KIND, 'a', {'email': 'producer@example.com', 'action': 'import'}, 't', 1))
        self.assertEqual(self.pipeline()['to_fix'], [{'row': row, 'date': '2026-12-01', 'project': 'Lead Show', 'kind': 'lunch', 'note': 'Synthetic',
                                                     'reason': 'The kind must be call, message, meeting, proposal, quote, billing or other'}])
        tab.set(row, kind='call')
        job.handle(WorkerJob(2, 'main', KIND, 'b', {'email': 'producer@example.com', 'action': 'import'}, 't', 1))
        self.assertEqual(self.pipeline()['to_fix'], [])

    def test_rows_of_lost_later_and_blank_status_projects_are_not_listed(self) -> None:
        tab = Tab()
        shows = [('Lead Show', 'Leads'), ('Lost Show', 'Lost'), ('Later Show', 'Malayo Pa'), ('Blank Show', None), ('Dropped Show', 'Leads')]
        ids = {name: self.lead(name, status) for name, status in shows}
        with self.registry._transaction() as db:  # the stage history overrides the Notion Status
            db.execute("INSERT INTO project_stage_history (project_id, at, actor, field, to_value, event) VALUES (?, ?, 'setup', 'Status', 'Lost', 'synthetic-1')",
                       (ids['Dropped Show'], self.now))
        for name, project in ids.items():
            tab.type(date=SERIAL_DEC_1, project=f'{name} · {project}', kind='lunch')
        tab.type(date=SERIAL_DEC_1, project='No id', kind='call')
        self.press(tab, 'import')
        self.assertEqual([row['project'] for row in self.pipeline()['to_fix']], ['Lead Show', 'No id'])
        self.done('log', {'project': ids['Dropped Show'], 'kind': 'quote', 'remind_on': '2026-11-01'})
        self.assertEqual(self.pipeline()['due'], [])

    def test_a_cancelled_reminder_is_not_due(self) -> None:
        entry = self.done('log', {'project': self.lead('Lead Show', 'Leads'), 'kind': 'quote', 'remind_on': '2026-12-01'})['entry']['entry_id']
        self.done('cancel', {'entry': entry, 'revision': 1})
        self.assertEqual(self.pipeline()['due'], [])

    def test_a_refused_row_that_refresh_replaced_no_longer_needs_fixing(self) -> None:
        show = self.lead('Lead Show', 'Leads')
        tab = Tab()
        row = tab.type(date=SERIAL_DEC_1, project=f'Lead Show · {show}', kind='call', note='first')
        self.press(tab, 'import')
        self.done('update', {'entry': tab.get(row, 'entry_id'), 'revision': 1, 'note': 'elsewhere'})
        tab.set(row, note='mine')
        self.press(tab, 'import')
        self.assertEqual([r['reason'] for r in self.pipeline()['to_fix']], [STALE + ': Note.'])
        self.press(tab, 'refresh')
        self.assertEqual(self.pipeline()['to_fix'], [])

    def press(self, tab: Tab, action: str) -> None:
        job = CrmSheetLog(self.registry, lambda: tab, tab)
        job.handle(WorkerJob(1, 'main', KIND, action, {'email': 'producer@example.com', 'action': action}, 't', 1))

    def test_only_the_access_list_reads_it_and_removal_works_at_once(self) -> None:
        with self.registry._transaction() as db:
            db.execute("INSERT INTO person_permissions VALUES (?, 'admin')", (BEN,))  # `admin` does not include it
        self.assertEqual(self.call('/v1/crm/pipeline', {}, 'ben-secret')['rule'], 'permission')
        with self.registry._transaction() as db:
            db.execute("INSERT INTO person_permissions VALUES (?, 'pipeline')", (BEN,))
        self.assertEqual(self.call('/v1/crm/pipeline', {}, 'ben-secret')['outcome'], 'done')
        with self.registry._transaction() as db:
            db.execute('DELETE FROM person_permissions WHERE person_id = ?', (ADA,))
        self.assertEqual(self.call('/v1/crm/pipeline', {})['rule'], 'permission')


class DefaultByTests(PipelineCase):
    def test_a_contact_logged_without_by_is_by_the_person_who_logged_it(self) -> None:
        show = self.lead('Lead Show', 'Leads')
        self.registry.bind_entity('notion', self.olive, T6Id.parse(ADA, EntityKind.PERSON), actor='setup')
        self.assertEqual(self.done('log', {'project': show, 'kind': 'call'})['entry']['by'], 'Olive Owner')


class PipelinePageTests(PipelineCase):
    def setUp(self) -> None:
        super().setUp()
        self.key = Ed25519PrivateKey.generate()  # stands in for Telegram's production key
        public = self.key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
        app = WebhookApp(self.api.queue, ServerConfig(), registry=self.registry)
        app.mount_panel(Panel(self.api, PanelConfig(public, BOT_ID), lambda: self.now))
        self.server = make_server(('127.0.0.1', 0), app.public, body_limits=PUBLIC_BODY_LIMITS)
        thread = start_test_server(self.server)
        self.addCleanup(thread.join)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f'http://127.0.0.1:{self.server.server_port}'
        self.lead('Quiet Show', 'Leads', '2026-10-01', self.olive)

    init_data: Any = PanelTests.init_data  # the list panel's signed initData and HTTP helpers
    call_page: Any = PanelTests.call

    def open_page(self, user: int = 701, **options: Any) -> tuple[int, Any]:
        lead_owner = options.pop('lead_owner', None)
        body = {'init_data': self.init_data(None, user=user, **options), **({'lead_owner': lead_owner} if lead_owner else {})}
        status, answer = self.call_page('/panel/pipeline/open', body)
        return int(status), answer

    def test_the_page_is_served_and_holds_no_data(self) -> None:
        with urllib.request.urlopen(self.base + '/panel/pipeline') as response:
            page = response.read().decode()
        self.assertEqual(response.headers.get_content_type(), 'text/html')
        self.assertIn('/panel/pipeline/open', page)
        self.assertNotIn('Quiet Show', page)
        self.assertEqual(self.call_page('/panel/pipeline')[0], 405)

    def test_a_person_on_the_access_list_sees_all_three_sections(self) -> None:
        status, body = self.open_page()
        self.assertEqual(status, 200)
        self.assertEqual(([lead['name'] for lead in body['leads']], body['due'], body['to_fix']), (['Quiet Show'], [], []))
        self.assertEqual(self.open_page(lead_owner='Nobody')[1]['leads'], [])

    def test_everyone_else_is_refused_and_removal_works_at_once(self) -> None:
        self.assertEqual(self.open_page(user=702)[0], 403)  # staff, not on the list
        self.assertEqual(self.open_page(user=999)[0], 403)  # no Person
        self.assertEqual(self.open_page(key=Ed25519PrivateKey.generate())[0], 401)
        self.assertEqual(self.call_page('/panel/pipeline/open', {})[0], 400)
        with self.registry._transaction() as db:
            db.execute('DELETE FROM person_permissions WHERE person_id = ?', (ADA,))
        status, body = self.open_page()
        self.assertEqual((status, 'leads' in body), (403, False))

    def test_the_page_shows_due_and_rows_to_fix_and_filters_by_lead_owner(self) -> None:
        show = self.lead('Due Show', 'Leads', '2026-11-01', self.pat)
        self.done('log', {'project': show, 'kind': 'quote', 'remind_on': '2026-12-01'})
        tab = Tab()
        tab.type(date=SERIAL_DEC_1, project=f'Due Show · {show}', kind='lunch')
        CrmSheetLog(self.registry, lambda: tab, tab).handle(WorkerJob(1, 'main', KIND, 'a', {'email': 'producer@example.com', 'action': 'import'}, 't', 1))
        status, body = self.open_page(lead_owner='Pat Producer')
        self.assertEqual((status, [lead['name'] for lead in body['leads']], [d['project'] for d in body['due']], [r['project'] for r in body['to_fix']]),
                         (200, ['Due Show'], ['Due Show'], ['Due Show']))
        self.assertEqual(self.call_page('/panel/pipeline/open', {'init_data': self.init_data(None, user=701), 'lead_owner': 5})[0], 400)

    def test_the_page_changes_nothing(self) -> None:
        show = self.lead('Due Show', 'Leads')
        self.done('log', {'project': show, 'kind': 'quote', 'remind_on': '2026-12-01'})

        def stored() -> list[Any]:
            with self.registry._transaction() as db:
                return db.execute('SELECT * FROM crm_log_versions').fetchall()

        before = stored()
        status, body = self.open_page()
        self.assertEqual((status, len(body['due'])), (200, 1))
        self.assertEqual(self.call_page('/panel/pipeline')[0], 405)  # POST to the page
        self.assertEqual(self.call_page('/panel/pipeline/open', method='GET')[0], 405)
        for method in ('PUT', 'PATCH', 'DELETE'):
            for path in ('/panel/pipeline', '/panel/pipeline/open'):
                with self.subTest(method=method, path=path), self.assertRaises(urllib.error.HTTPError) as refused:
                    urllib.request.urlopen(urllib.request.Request(self.base + path, data=b'{}', method=method))
                self.assertGreaterEqual(refused.exception.code, 400)
        self.assertEqual(stored(), before)
        self.assertEqual(re.findall(r'fetch\(([^,)]*)', PIPELINE_PAGE), ['"/panel/pipeline/open"'])
