"""An AI agent makes a one-step change that is safe to retry (#956, spec #873): tool call, MCP server, HTTP, test API."""
import contextlib
import io
import json
import os
import socket
import tempfile
import unittest
from datetime import date as day_of
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import test_drive_approve_undo as undo_tests
import test_drive_guesses as guess_tests
import test_jo_draft as draft_tests
import test_lists as list_tests
from test_ai_agents import OWNER
from test_drive_reload import HEADER
from http_helper import start_test_server
from t6.apps.mcp import MCPServer
from t6.apps.server.ai_agents import AIAgent
from t6.apps.server.app import Request, Response
from t6.apps.server.http import make_server
from t6.apps.server.queue import JobQueue
from t6.apps.server.verbs import VerbAPI
from t6.client import Client
from t6.integrations.notion.generated import MeetingNotesRow, ProjectsRow
from t6.integrations.notion.testing import FakeNotion, date, select, title
from t6.persons.person import People
from t6.preview import PreviewTokens
from t6.privacy import Registry
from t6.projects.registry.sqlite import SqliteProjectRegistry
from t6.studios.actions import Actions
from t6.studios.entries import Values
from t6.verbs import AI_WRITES_NOTHING, VERBS

HELPER = 'helper-secret'
TLR = {'project': 'ABC123', 'deliverable': 't6v_trailer'}
ONE_STEP = {(v.noun, v.verb): v for v in VERBS
            if v.ai_group == 'alone' and v.noun != 'change' and 'confirm' not in v.input_model.model_fields}
NO_KEY = {
    ('crm', 'snooze'): 'the same end date is set again, so the snooze is as it was',
    ('crm', 'unsnooze'): 'there is no snooze left to end, so nothing is written',
    ('drive', 'mapping propose'): 'it only proposes a mapping from the sheets and saves nothing',
    ('jo', 'draft'): 'it only words a draft and saves nothing',
    ('jo', 'format'): 'it only formats a file and saves nothing',
    ('vfxprep', 'job'): 'it only reads how a queued job stands',
}


def call(url: str, name: str, arguments: dict[str, Any], secret: str = HELPER) -> dict[str, Any]:
    """One tool call through the MCP server, over HTTP to the test API."""
    response = MCPServer(Client(url, secret)).handle(
        {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {'name': name, 'arguments': arguments}})
    assert response is not None
    return dict(json.loads(response['result']['content'][0]['text']))


def add_helper(api: VerbAPI, person: str) -> None:
    """Give `person` an AI agent `helper` with real names."""
    api.ai_agents[HELPER] = AIAgent(person, 'helper', True)
    with api.people.registry._transaction() as db:
        db.execute("INSERT OR IGNORE INTO person_permissions VALUES (?, 'unmasked')", (person,))


def serve(test: unittest.TestCase, api: VerbAPI) -> str:
    server = make_server(('127.0.0.1', 0), api)
    thread = start_test_server(server)
    test.addCleanup(server.server_close)
    test.addCleanup(thread.join)
    test.addCleanup(server.shutdown)
    return f'http://127.0.0.1:{server.server_address[1]}'


def records(registry: Any) -> list[tuple[Any, ...]]:
    with registry._transaction() as db:
        return [tuple(row) for row in db.execute('SELECT verb, person, agent, idempotency_key, ai_group FROM agent_writes ORDER BY rowid')]


class OneStepChecks(unittest.TestCase):
    url: str

    def done(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        answer = call(self.url, name, arguments)
        self.assertEqual(answer['outcome'], 'done', answer)
        return answer

    def once(self, name: str, arguments: dict[str, Any], state: Any, other: dict[str, Any] | None = None) -> dict[str, Any]:
        """One call saves and answers a key; the same call with the key answers the same and writes nothing; other inputs are refused."""
        first = self.done(name, arguments)
        key = first['idempotency_key']
        after = state()
        self.assertEqual(self.done(name, {**arguments, 'idempotency_key': key}), first)
        self.assertEqual(state(), after)
        if other is not None:
            refused = call(self.url, name, {**other, 'idempotency_key': key})
            self.assertEqual((refused['outcome'], refused.get('rule'), refused.get('idempotency_key')), ('refused', 'idempotency_key', key), refused)
            self.assertEqual(state(), after)
        return first


class EveryVerbTests(unittest.TestCase):
    def test_every_verb_without_a_preview_is_covered_and_those_without_a_key_say_why_a_repeat_is_harmless(self) -> None:
        keyed = {name for name, v in ONE_STEP.items() if 'idempotency_key' in v.input_model.model_fields}
        self.assertEqual(set(ONE_STEP) - keyed, set(NO_KEY))
        self.assertLessEqual(AI_WRITES_NOTHING, set(NO_KEY))
        covered = {('list', verb) for verb in ('make', 'add', 'tick', 'untick', 'drop', 'copy', 'sync', 'resync', 'detach')}
        covered |= {('crm', verb) for verb in ('log', 'update', 'done', 'cancel')}
        covered |= {('lead', 'capture'), ('lead', 'undo'), ('lead', 'defer')}
        covered |= {('bill', verb) for verb in ('add', 'update', 'remove', 'undo')}
        covered |= {('bay', 'stamps refresh'), ('vfxprep', 'plan'), ('drive', 'approve'), ('drive', 'approve undo'), ('meeting-notes', 'append')}
        self.assertEqual(set(ONE_STEP), covered | set(NO_KEY))


class ListFixture(list_tests.ListCase, OneStepChecks):
    """Lists, the CRM log, `bay stamps refresh` and `vfxprep`, all on the Project of the list tests."""

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)

        def on_disk() -> SqliteProjectRegistry:
            # The list tests keep the database in memory, on one thread; the HTTP server answers on others.
            registry = SqliteProjectRegistry(directory.name + '/registry')
            registry.db = SimpleNamespace(close=lambda: None)  # type: ignore[attr-defined]
            return registry
        with patch.object(list_tests, 'MemoryRegistry', on_disk):
            super().setUp()
        add_helper(self.api, list_tests.MAKER)
        self.url = serve(self, self.api)

    def rows(self, table: str) -> list[tuple[Any, ...]]:
        with self.registry._transaction() as db:
            return [tuple(row) for row in db.execute(f'SELECT * FROM {table}')]

    def list_state(self) -> Any:
        return [self.rows(table) for table in ('packages', 'list_items', 'list_history', 'internal_jobs', 'agent_writes')]

    def make_list(self, text: str = 'TLR VFX shots\n- shot a') -> str:
        return str(self.once('list__make', {'text': text, **TLR}, self.list_state,
                             other={'text': 'Other list'})['result']['list_id'])


class ListToolTests(ListFixture):
    def test_the_list_item_verbs_work_as_one_call_and_write_once(self) -> None:
        listed = self.make_list()
        for name, arguments, other in (('list__add', {'text': '- shot b'}, {'text': '- shot c'}),
                                       ('list__tick', {'numbers': [1]}, {'numbers': [2]}),
                                       ('list__untick', {'numbers': [1]}, {'numbers': [2]}),
                                       ('list__drop', {'numbers': [1]}, {'numbers': [2]}),
                                       ('list__resync', {}, {'chat': list_tests.CHAT})):
            with self.subTest(name):
                self.once(name, {'list_id': listed, **arguments}, self.list_state, other={'list_id': listed, **other})

    def test_copy_works_on_a_closed_list(self) -> None:
        listed = self.make_list()
        with self.registry._transaction() as db:
            db.execute("UPDATE packages SET state = 'closed' WHERE id = ?", (listed,))
        self.once('list__copy', {'list_id': listed}, self.list_state, other={'list_id': 'nothing'})

    def test_sync_and_detach_work_on_a_list_with_a_timeline(self) -> None:
        self.stamped()
        listed = self.make_list()
        with self.registry._transaction() as db:
            db.execute('UPDATE list_items SET source_timeline = ?, marker_frame = 48', (list_tests.STAMP,))
        self.once('list__sync', {'list_id': listed}, self.list_state, other={'list_id': 'nothing'})
        self.once('list__detach', {'list_id': listed}, self.list_state, other={'list_id': 'nothing'})

    def test_a_key_used_by_one_verb_is_refused_for_another(self) -> None:
        listed = self.make_list()
        key = self.done('list__tick', {'list_id': listed, 'numbers': [1]})['idempotency_key']
        refused = call(self.url, 'list__untick', {'list_id': listed, 'numbers': [1], 'idempotency_key': key})
        self.assertEqual(refused['rule'], 'idempotency_key')

    def test_the_record_of_finished_writes_names_the_agent_once_for_each_write(self) -> None:
        listed = self.make_list()
        first = self.once('list__add', {'list_id': listed, 'text': '- shot b'}, self.list_state)
        self.assertEqual([(verb, person, agent, group) for verb, person, agent, _, group in records(self.registry)],
                         [('list make', list_tests.MAKER, 'helper', 'alone'), ('list add', list_tests.MAKER, 'helper', 'alone')])
        self.assertEqual(records(self.registry)[-1][3], first['idempotency_key'])

    def test_a_direct_api_call_without_a_key_gets_one_and_repeats_with_it(self) -> None:
        def post(**more: Any) -> dict[str, Any]:
            body = json.dumps({'text': 'Direct', **TLR, **more}).encode()
            return dict(self.api(Request('POST', '/v1/list/make', {'Authorization': 'Bearer ' + HELPER}, body)).body)
        first = post()
        self.assertEqual(first['outcome'], 'done', first)
        self.assertEqual(post(idempotency_key=first['idempotency_key']), first)
        self.assertEqual(len(self.rows('packages')), 1)

    def test_the_key_comes_back_when_the_api_cannot_be_reached(self) -> None:
        with socket.socket() as free:
            free.bind(('127.0.0.1', 0))
            dead = f'http://127.0.0.1:{free.getsockname()[1]}'
        arguments = {'text': 'Offline', **TLR}
        answer = call(dead, 'list__make', arguments)
        self.assertEqual(answer['outcome'], 'Unavailable', answer)
        self.assertTrue(answer['idempotency_key'])
        self.assertEqual(call(dead, 'list__make', {**arguments, 'idempotency_key': 'mine'})['idempotency_key'], 'mine')
        self.done('list__make', {**arguments, 'idempotency_key': answer['idempotency_key']})
        self.assertEqual(len(self.rows('packages')), 1)

    def test_a_lost_answer_or_a_server_error_gives_the_key_and_the_repeat_writes_once(self) -> None:
        answered = VerbAPI.__call__

        def lost(failure: Any) -> dict[str, Any]:
            def dropped(api: VerbAPI, request: Request) -> Response:
                response = answered(api, request)
                return failure(response) if request.path == '/v1/list/make' else response
            with patch.object(VerbAPI, '__call__', dropped), contextlib.redirect_stderr(io.StringIO()):
                return call(self.url, 'list__make', {'text': text, **TLR})

        def reset(_: Response) -> Response:
            raise ConnectionResetError('the reply never left')
        for count, (text, failure) in enumerate((('Lost', reset), ('Broken', lambda _: Response(502))), 1):
            with self.subTest(text):
                answer = lost(failure)
                self.assertEqual(answer['outcome'], 'Unavailable', answer)
                self.done('list__make', {'text': text, **TLR, 'idempotency_key': answer['idempotency_key']})
                self.assertEqual(len(self.rows('packages')), count)

    def test_the_tool_says_it_saves_at_once_and_offers_the_key(self) -> None:
        tools = {tool['name']: tool for tool in MCPServer(Client(self.url, HELPER)).tools()}
        for (noun, verb), entry in ONE_STEP.items():
            name = MCPServer._name(noun, verb)
            with self.subTest(name):
                says = 'Changes nothing.' if (noun, verb) in AI_WRITES_NOTHING else 'saved at once'
                self.assertIn(says, tools[name]['description'])
                self.assertEqual('idempotency_key' in tools[name]['inputSchema']['properties'], 'idempotency_key' in entry.input_model.model_fields)


class CrmToolTests(ListFixture):
    def entries(self) -> Any:
        return [self.rows('crm_log_versions'), self.rows('crm_snooze'), self.rows('agent_writes')]

    def test_the_crm_log_verbs_work_as_one_call_and_write_once(self) -> None:
        logged = self.once('crm__log', {'project': 'ABC123', 'kind': 'call', 'by': 'Sample'}, self.entries,
                           other={'project': 'ABC123', 'kind': 'quote', 'by': 'Sample'})['result']['entry']
        entry = logged['entry_id']
        changed = self.once('crm__update', {'entry': entry, 'revision': 1, 'note': 'first'}, self.entries,
                            other={'entry': entry, 'revision': 1, 'note': 'second'})['result']['entry']
        done = self.once('crm__done', {'entry': entry, 'revision': changed['revision']}, self.entries,
                         other={'entry': entry, 'revision': changed['revision'], 'undo': True})['result']['entry']
        self.once('crm__cancel', {'entry': entry, 'revision': done['revision']}, self.entries, other={'entry': entry, 'revision': 1})
        self.assertEqual({(a.actor, a.agent) for a in self.registry.audit('p1') if a.action == 'crm_log'}, {(list_tests.MAKER, 'helper')})

    def test_lead_undo_works_as_one_call_and_writes_once(self) -> None:
        actions = Actions(self.registry)
        first, second = (actions.log(Values('p1', day_of(2026, 1, 1), 'call'), actor=list_tests.MAKER, source='telegram', key=key).action_id
                         for key in ('one', 'two'))
        with patch.dict(os.environ, {'T6_CRM_CARDS': '1'}):
            self.once('lead__undo', {'action': first}, self.entries, other={'action': second})

    def test_the_bill_verbs_work_as_one_call_and_write_once(self) -> None:
        with self.registry._transaction() as db:
            db.execute("INSERT INTO person_permissions VALUES (?, 'pipeline')", (list_tests.MAKER,))

        def bills() -> Any:
            return [self.rows('crm_bill_versions'), self.rows('crm_actions'), self.rows('agent_writes')]

        with patch.dict(os.environ, {'T6_CRM_CARDS': '1', 'T6_CRM_BILL_PAYMENT_DAYS': '9'}):
            added = self.once('bill__add', {'project': 'ABC123', 'name': 'Extra edit'}, bills,
                              other={'project': 'ABC123', 'name': 'Another'})['result']
            bill = added['bill']['bill']
            sent = self.once('bill__update', {'bill': bill, 'revision': 1, 'state': 'sent'}, bills,
                             other={'bill': bill, 'revision': 1, 'invoice': 'INV-0001'})['result']
            self.once('bill__undo', {'action': sent['action']}, bills, other={'action': added['action']})
            self.once('bill__remove', {'bill': bill, 'revision': 3}, bills, other={'bill': bill, 'revision': 1})

    def test_lead_capture_works_as_one_call_and_writes_once(self) -> None:
        notion = FakeNotion()
        notion.add_snapshot_data_source('projects', 'projects')
        page = notion.add_page('projects', {})['id']
        with self.registry._transaction() as db:
            db.execute("INSERT INTO bindings (page_id, project_id, system, active, bound_at) VALUES (?, 'p1', 'notion', 1, 0)", (page,))
        self.api.open_notion = lambda _: notion.client()
        with patch.dict(os.environ, {'T6_CRM_CARDS': '1', 'T6_NOTION_TOKEN': 'fake'}):
            self.once('lead__capture', {'project': 'ABC123', 'field': 'eps', 'value': '3'}, lambda: notion.page(page),
                      other={'project': 'ABC123', 'field': 'eps', 'value': '4'})

    def test_a_repeat_is_checked_against_what_the_person_may_see_today(self) -> None:
        with self.registry._transaction() as db:
            db.execute("INSERT INTO person_permissions VALUES (?, 'pipeline')", (list_tests.MAKER,))
        logged = self.done('crm__log', {'project': 'ABC123', 'kind': 'billing', 'note': 'a billing note', 'by': 'Sample'})
        change = {'entry': logged['result']['entry']['entry_id'], 'revision': 1, 'link': 'https://example.invalid/b'}
        updated = self.done('crm__update', change)
        with self.registry._transaction() as db:
            db.execute("DELETE FROM person_permissions WHERE permission = 'pipeline'")
        again = call(self.url, 'crm__update', {**change, 'idempotency_key': updated['idempotency_key']})
        self.assertEqual(again['outcome'], 'refused', again)
        self.assertNotIn('a billing note', json.dumps(again))

    def test_a_person_who_lost_the_permission_does_not_get_the_first_result_again(self) -> None:
        self.stamped()
        with self.registry._transaction() as db:
            db.execute("INSERT INTO person_permissions VALUES (?, 'operator')", (list_tests.MAKER,))
        first = self.done('bay__stamps__refresh', {'project': 'p1'})
        with self.registry._transaction() as db:
            db.execute("DELETE FROM person_permissions WHERE permission = 'operator'")
        again = call(self.url, 'bay__stamps__refresh', {'project': 'p1', 'idempotency_key': first['idempotency_key']})
        self.assertEqual((again['outcome'], again['rule']), ('refused', 'permission'), again)

    def test_a_repeated_snooze_or_unsnooze_is_harmless(self) -> None:
        def snoozed() -> Any:
            return [row[:2] for row in self.rows('crm_snooze')]
        until = {'until': '1970-01-10'}  # the list tests' clock reads 1970
        first = self.done('crm__snooze', until)
        after = snoozed()
        self.assertEqual(self.done('crm__snooze', until), first)
        self.assertEqual(snoozed(), after)
        self.assertTrue(self.done('crm__unsnooze', {})['result']['was_snoozed'])
        self.assertFalse(self.done('crm__unsnooze', {})['result']['was_snoozed'])
        self.assertEqual(snoozed(), [])
        self.assertEqual({(verb, agent) for verb, _, agent, _, _ in records(self.registry)},
                         {('crm snooze', 'helper'), ('crm unsnooze', 'helper')})


class MacToolTests(ListFixture):
    """The writes that queue work for a studio Mac."""

    PACKAGE = 't6k_' + 'a' * 32

    def jobs(self) -> Any:
        return [self.rows('internal_jobs'), self.rows('agent_writes')]

    def test_bay_stamps_refresh_queues_once(self) -> None:
        self.stamped()
        with self.registry._transaction() as db:
            db.execute("INSERT INTO person_permissions VALUES (?, 'operator')", (list_tests.MAKER,))
        self.once('bay__stamps__refresh', {'project': 'p1'}, self.jobs, other={'project': 'ABC123'})

    def test_vfxprep_plan_queues_once_and_vfxprep_job_only_reads(self) -> None:
        checklist = [{'text': 'Premiere read checked', 'kind': 'mise', 'blocking': True, 'checked_at': 1.0, 'checked_by': list_tests.MAKER}]
        with self.registry._transaction() as db:
            db.execute("INSERT INTO person_permissions VALUES (?, 'admin')", (list_tests.MAKER,))
            db.execute("INSERT INTO packages VALUES (?, 't6v_ep1', 'vfx_prep', ?, 'x', ?, NULL, '{}', ?, 'prepared', NULL, 1)",
                       (self.PACKAGE, list_tests.MAKER, list_tests.MAKER, json.dumps(checklist)))
        arguments = {'package': self.PACKAGE, 'resolve_project': list_tests.REF, 'host': list_tests.HOST}
        queued = self.once('vfxprep__plan', arguments, self.jobs, other={**arguments, 'resolve_project': 'db1/Shows/other'})
        before = self.jobs()
        number = queued['result']['plan_job']
        self.assertEqual(self.done('vfxprep__job', {'job': number}), self.done('vfxprep__job', {'job': number}))
        self.assertEqual(self.jobs(), before)


class DriveApproveToolTests(guess_tests.DriveGuessFixture, OneStepChecks):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(patch.dict(os.environ, {'T6_DRIVE_PHOTO_DIR': str(self.folder / 'photos')}))
        api = VerbAPI(self.people, self.queue, {}, lambda _: None, notion_source=self.notion_source)
        add_helper(api, 't6n_synthetickeeper')
        self.url = serve(self, api)

    def state(self) -> Any:
        return (self.http('drive/list'), self.inbox(), self.movements(), self.http('drive/matches'), records(self.registry))

    def test_drive_approve_and_its_undo_work_as_one_call_and_write_once(self) -> None:
        capture = self.capture(undo_tests.POSTS['new'], photo='')['capture']
        item = {'capture': capture, 'item': 0}
        approve = {**item, 'choice': 'new', 'label': 'Synthetic new box', 'serial': 'SAMPLE-NEW'}
        self.once('drive__approve', approve, self.state, other={**approve, 'label': 'Another box'})
        self.once('drive__approve__undo', item, self.state, other={**item, 'item': 1})
        self.assertEqual({(verb, agent) for verb, _, agent, _, _ in records(self.registry)},
                         {('drive approve', 'helper'), ('drive approve undo', 'helper')})


class MeetingNotesToolTests(OneStepChecks):
    PERSON = 't6n_' + '4' * 32

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.notion = FakeNotion()
        self.notion.add_snapshot_data_source('meeting_notes', 'meeting_notes')
        self.note = self.notion.add_page('meeting_notes', {MeetingNotesRow.notion_name('name'): title('Weekly'),
                                                           MeetingNotesRow.notion_name('meeting_date'): date('2026-11-16')})['id']
        self.registry = SqliteProjectRegistry(directory.name + '/registry')
        with self.registry._transaction() as db:
            db.execute("INSERT INTO persons VALUES (?, 'staff', '[]', '[]', NULL, 0, 1)", (self.PERSON,))
            db.execute("INSERT INTO person_permissions VALUES (?, 'minutes')", (self.PERSON,))
        api = VerbAPI(People(self.registry, PreviewTokens('key')), JobQueue(directory.name + '/queue'), {}, lambda _: self.notion.client(),
                      privacy_registry=Registry(), data_sources={'meeting_notes': 'meeting_notes'})
        env = patch.dict(os.environ, {'T6_NOTION_TOKEN': 'fake'})
        env.start()
        self.addCleanup(env.stop)
        add_helper(api, self.PERSON)
        self.url = serve(self, api)

    def lines(self) -> list[Any]:
        return list(self.notion.client().list_block_children(self.note))

    def append(self, text: str) -> dict[str, Any]:
        return {'note': self.note, 'blocks': [{'kind': 'paragraph', 'text': text, 'spans': [{'text': text}], 'children': []}]}

    def test_append_works_as_one_call_and_writes_once(self) -> None:
        self.once('meeting-notes__append', self.append('first'), lambda: (self.lines(), records(self.registry)), other=self.append('second'))
        self.assertEqual(len(self.lines()), 1)

    def test_an_append_that_may_have_reached_notion_is_not_repeated(self) -> None:
        from t6.integrations.notion.sync import NotionClient
        real = NotionClient.append_block_children

        def cut(client: Any, *args: Any, **kwargs: Any) -> Any:
            real(client, *args, **kwargs)
            raise OSError('the answer from Notion never came')
        arguments = {**self.append('once'), 'idempotency_key': 'k'}
        with patch.object(NotionClient, 'append_block_children', cut):
            self.assertEqual(call(self.url, 'meeting-notes__append', arguments)['rule'], 'unconfirmed')
        self.assertEqual(call(self.url, 'meeting-notes__append', arguments)['rule'], 'unconfirmed')
        self.assertEqual(len(self.lines()), 1)


class JoDraftToolTests(draft_tests.JoDraftFixture, OneStepChecks):
    def setUp(self) -> None:
        captured: list[VerbAPI] = []
        real = VerbAPI.__init__

        def keep(api: VerbAPI, *args: Any, **kwargs: Any) -> None:
            real(api, *args, **kwargs)
            captured.append(api)
        with patch.object(VerbAPI, '__init__', keep):
            super().setUp()
        add_helper(captured[0], 't6n_' + '1' * 32)
        self.url = serve(self, captured[0])

    def test_jo_draft_works_as_one_call_and_a_repeat_saves_nothing(self) -> None:
        arguments = {'line': 'HBR grade the trailer for Maya', 'date': '2026-11-25'}
        self.assertEqual(self.done('jo__draft', arguments)['result']['text'], self.done('jo__draft', arguments)['result']['text'])
        self.assertEqual(records(self.registry), [])


class JoFormatToolTests(OneStepChecks):
    def test_jo_format_works_as_one_call_with_the_text_of_the_file(self) -> None:
        import test_agent_changes
        harness = test_agent_changes.AgentHarness(self)
        brief = {'file_contents': 'HBR grade the trailer for Maya', 'date': '2026-11-25'}
        first = harness.tool('named-secret', 'jo__format', brief)
        self.assertEqual(first['outcome'], 'done', first)
        self.assertEqual(harness.tool('named-secret', 'jo__format', brief), first)
        self.assertEqual(records(harness.registry), [])


class LeadDeferToolTests(OneStepChecks):
    def test_lead_defer_works_as_one_call_and_writes_once(self) -> None:
        import test_agent_changes
        harness = test_agent_changes.AgentHarness(self)
        fake = FakeNotion()
        fake.add_snapshot_data_source('projects', 'projects')
        page = fake.add_page('projects', {ProjectsRow.notion_name('name'): title('SYNTHETIC SHOW'), 'Status': select('Leads')})['id']
        with harness.registry._transaction() as db:
            db.execute("INSERT INTO bindings (system, page_id, project_id, bound_at, active) VALUES ('notion', ?, ?, 0, 1)",
                       (page.replace('-', ''), harness.project))
        harness.api.open_notion = lambda _: fake.client()
        env = patch.dict(os.environ, {'T6_NOTION_TOKEN': 'fake', 'T6_CRM_CARDS': '1'})
        env.start()
        self.addCleanup(env.stop)

        def written() -> Any:
            with harness.registry._transaction() as db:
                return db.execute('SELECT * FROM crm_deferrals').fetchall()
        arguments = {'project': harness.project, 'weeks': 2}
        first = harness.tool('named-secret', 'lead__defer', arguments)
        self.assertEqual(first['outcome'], 'done', first)
        again = {**arguments, 'idempotency_key': first['idempotency_key']}
        self.assertEqual(harness.tool('named-secret', 'lead__defer', again), first)
        self.assertEqual(harness.tool('named-secret', 'lead__defer', {**again, 'weeks': 6})['rule'], 'idempotency_key')
        self.assertEqual(len(written()), 1)


class MappingProposeToolTests(OneStepChecks):
    def test_mapping_propose_works_as_one_call_and_saves_nothing(self) -> None:
        import test_agent_changes
        harness = test_agent_changes.AgentHarness(self)
        fake = FakeNotion()
        fake.add_snapshot_data_source('projects', 'projects')
        page = fake.add_page('projects', {ProjectsRow.notion_name('name'): title('SYNTHETIC SHOW')})['id']
        with harness.registry._transaction() as db:
            db.execute("INSERT INTO person_permissions VALUES (?, 'drives')", (OWNER,))
            db.execute("INSERT INTO bindings (system, page_id, project_id, bound_at, active) VALUES ('notion', ?, ?, 0, 1)",
                       (page.replace('-', ''), harness.project))
        harness.api.open_notion = lambda _: fake.client()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        sources = directory.name + '/sources.json'
        with open(sources, 'w') as file:
            json.dump({'projects': 'projects'}, file)
        sheets = (SimpleNamespace(workbook='synthetic', tabs=lambda: {'SYNTHETIC SHOW': (tuple(HEADER), ('Synthetic a', 'SAMPLE-A'))}),
                  SimpleNamespace(workbook='synthetic-tracker', tabs=lambda: {}))
        env = patch.dict(os.environ, {'T6_NOTION_TOKEN': 'fake', 'T6_READ_DATA_SOURCES': sources})
        env.start()
        self.addCleanup(env.stop)
        with patch('t6.drives.sheets.configured_sources', return_value=sheets):  # in place of the two Google spreadsheets
            answer = harness.tool('named-secret', 'drive__mapping__propose', {})
        self.assertEqual(answer['outcome'], 'done', answer)
        self.assertEqual(answer['result']['mapping'], [{'name': 'SYNTHETIC SHOW', 'project': harness.project, 'certain': True,
                                                        'project_name': 'SYNTHETIC SHOW'}])
        self.assertEqual(records(harness.registry), [])
        with harness.registry._transaction() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM drive_project_mapping').fetchone()[0], 0)
        for name in ('workbook', 'tracker'):
            with self.subTest(name):
                self.assertEqual(harness.tool('named-secret', 'drive__mapping__propose', {name: '/etc/hosts'})['rule'], 'ai_agent_file_path')
        schema = next(t for t in MCPServer(harness.client('named-secret')).tools() if t['name'] == 'drive__mapping__propose')['inputSchema']
        self.assertEqual(set(schema.get('properties', {})), set())


if __name__ == '__main__':
    unittest.main()
