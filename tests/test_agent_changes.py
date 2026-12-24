"""An AI agent previews and confirms an everyday change (#955, spec #873): tool call, MCP server, HTTP, test API."""
import contextlib
import io
import json
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

from t6 import verbs
from t6.apps import cli
from t6.apps.mcp import MCPServer
from t6.apps.server.app import Request, Response
from t6.apps.server.verbs import VerbAPI
from t6.apps.worker.runner import Worker
from t6.bays.bay import BayStore
from t6.integrations.notion.generated import BaysRow
from t6.integrations.notion.testing import FakeNotion, title
from t6.integrations.transcribe.testing import FakeElevenLabs
from t6.integrations.transcribe.worker import TranscribeQueue, TranscriptWorker
from t6.verbs import VERBS
from media_seed import link_media
from test_ai_agents import AGENT_ONE_STEP_TOOLS, AGENT_TAP_TOOLS, AGENT_WRITE_TOOLS, OWNER, STAFF, Harness
from test_transcribe_folder import wav

MORNING = {'start': '2026-11-20T10:00:00+08:00', 'end': '2026-11-20T13:00:00+08:00'}


class AgentHarness(Harness):
    def __init__(self, test: unittest.TestCase) -> None:
        env = patch.dict(os.environ, {'T6_PREVIEW_SIGNING_KEY': 'test'})
        env.start()
        test.addCleanup(env.stop)
        super().__init__(test)
        with self.registry._transaction() as db:
            db.execute("INSERT INTO person_permissions VALUES (?, 'bookings')", (OWNER,))
        fake = FakeNotion()
        fake.add_snapshot_data_source('bays', 'bays')
        rows = [BaysRow.from_page(fake.add_page('bays', {BaysRow.notion_name('name'): title('Bay')}))]
        store = BayStore(self.registry)
        preview = store.migrate(rows, actor='setup')
        self.bay = store.migrate(rows, actor='setup', apply=True, digest=preview['digest'])['entries'][0]['t6_id']

    def booking(self, **more: Any) -> dict[str, Any]:
        return {'bay': self.bay, 'person': STAFF, 'project': self.project, **MORNING, **more}

    def bookings(self) -> list[Any]:
        return list(self.tool('owner-secret', 'booking__list', {})['result']['bookings'])

    def preview(self, secret: str = 'named-secret', **more: Any) -> dict[str, Any]:
        return self.tool(secret, 'bay__book', self.booking(**more))

    def confirm(self, change: str, secret: str = 'named-secret') -> dict[str, Any]:
        return self.tool(secret, 'change__confirm', {'change': change})

    def names(self, secret: str) -> set[str]:
        return {tool['name'] for tool in MCPServer(self.client(secret)).tools()}


class ToolListTests(unittest.TestCase):
    def setUp(self) -> None:
        self.h = AgentHarness(self)
        self.reads = {MCPServer._name(v.noun, v.verb) for v in VERBS if v.read_only}

    def test_an_agent_with_real_names_sees_the_reads_the_write_tools_and_confirm(self) -> None:
        names = self.h.names('named-secret')
        self.assertEqual(sorted(names - self.reads), sorted(AGENT_WRITE_TOOLS + AGENT_TAP_TOOLS + AGENT_ONE_STEP_TOOLS))
        self.assertLessEqual(self.reads, names)
        self.assertIn('change__get', names)

    def test_an_agent_with_the_switch_off_and_the_mcp_service_see_only_reads(self) -> None:
        for secret in ('masked-secret', 'staff-secret', 'mcp-secret'):
            with self.subTest(secret):
                self.assertEqual(self.h.names(secret), self.reads)

    def test_a_write_tool_says_it_saves_nothing_and_offers_no_confirm_key_force_or_path(self) -> None:
        tools = {tool['name']: tool for tool in MCPServer(self.h.client('named-secret')).tools()}
        for name in AGENT_WRITE_TOOLS + AGENT_TAP_TOOLS:
            with self.subTest(name):
                hidden = {'confirm', 'idempotency_key', 'force', 'file', 'data_sources', 'registry_db'}
                self.assertEqual(hidden & set(tools[name]['inputSchema'].get('properties', {})), set())
        self.assertIn('Saves nothing', tools['bay__book']['description'])
        self.assertNotIn('tap', tools['bay__book']['description'])
        self.assertIn('tap on Telegram', tools['project__archive']['description'])
        self.assertIn('tap on Telegram', tools['list__up']['description'])  # a tap verb without a Preview is not saved at once
        self.assertEqual(list(tools['change__confirm']['inputSchema']['properties']), ['change'])


class PreviewAndConfirmTests(unittest.TestCase):
    def setUp(self) -> None:
        self.h = AgentHarness(self)

    def test_a_preview_saves_nothing_and_says_so(self) -> None:
        preview = self.h.preview()
        self.assertEqual(preview['outcome'], 'preview')
        self.assertIn('Not saved yet', preview['notice'])
        self.assertTrue(preview['change'])
        self.assertEqual(preview['plan']['bay_id'], self.h.bay)
        self.assertNotIn('token', preview)
        self.assertEqual(self.h.bookings(), [])

    def test_confirm_with_only_the_change_id_saves_once_and_repeats_the_first_result(self) -> None:
        change = self.h.preview()['change']
        first = self.h.confirm(change)
        self.assertEqual(first['outcome'], 'done')
        self.assertEqual(self.h.confirm(change), first)
        self.assertEqual([booking['id'] for booking in self.h.bookings()], [first['result']['booking_id']])

    def test_a_confirm_whose_answer_was_lost_returns_the_first_result(self) -> None:
        change = self.h.preview()['change']
        answered = VerbAPI.__call__

        def dropped(api: VerbAPI, request: Request) -> Response:
            response = answered(api, request)
            if request.path == '/v1/change/confirm':
                raise ConnectionResetError('the reply never left')
            return response
        with patch.object(VerbAPI, '__call__', dropped), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(self.h.confirm(change)['outcome'], 'Unavailable')
        self.assertEqual(len(self.h.bookings()), 1)
        self.assertEqual(self.h.confirm(change)['outcome'], 'done')
        self.assertEqual(len(self.h.bookings()), 1)

    def test_an_agent_cannot_confirm_with_a_token_or_choose_the_key(self) -> None:
        response = self.h.post('named-secret', '/v1/bay/book', self.h.booking(confirm='anything', idempotency_key='mine'))
        self.assertEqual(response.body['rule'], 'ai_agent_confirm')
        first = self.h.post('named-secret', '/v1/bay/book', self.h.booking(idempotency_key='mine')).body
        self.assertNotEqual(first['plan']['idempotency_key'], 'mine')

    def test_the_change_is_read_by_its_id_with_its_state_and_result(self) -> None:
        change = self.h.preview()['change']
        def read() -> dict[str, Any]:
            return dict(self.h.tool('named-secret', 'change__get', {'change': change})['result'])
        self.assertEqual((read()['state'], read()['verb'], read()['result']), ('previewed', 'bay book', None))
        done = self.h.confirm(change)
        self.assertEqual((read()['state'], read()['result']), ('done', done))

    def test_a_refused_confirm_is_the_result_of_the_change(self) -> None:
        change, other = self.h.preview()['change'], self.h.preview()['change']
        self.h.confirm(other)
        refused = self.h.confirm(change)
        self.assertEqual((refused['outcome'], refused['rule']), ('refused', 'overlap'))
        self.assertEqual(self.h.tool('named-secret', 'change__get', {'change': change})['result']['state'], 'refused')
        self.assertEqual(self.h.confirm(change), refused)

    def test_an_unknown_or_expired_change_is_refused_with_its_rule(self) -> None:
        self.assertEqual(self.h.confirm('nothing')['rule'], 'change_unknown')
        change = self.h.preview()['change']
        later = self.h.registry._clock() + 901
        self.h.registry._clock = lambda: later
        self.assertEqual(self.h.confirm(change)['rule'], 'change_expired')
        self.assertEqual(self.h.tool('named-secret', 'change__get', {'change': change})['result']['state'], 'expired')
        self.assertEqual(self.h.bookings(), [])

    def test_another_agent_or_person_cannot_confirm_or_read_a_change(self) -> None:
        self.h.api.ai_agents['other-secret'] = replace(self.h.api.ai_agents['named-secret'], agent='second')
        self.h.api.ai_agents['staff-helper'] = replace(self.h.api.ai_agents['named-secret'], person=STAFF)
        with self.h.registry._transaction() as db:
            db.execute("INSERT INTO person_permissions VALUES (?, 'unmasked')", (STAFF,))
        change = self.h.preview()['change']
        for secret in ('other-secret', 'staff-helper', 'owner-secret'):
            with self.subTest(secret):
                for path in ('/v1/change/confirm', '/v1/change/get'):
                    self.assertEqual(self.h.post(secret, path, {'change': change}).body['rule'], 'change_unknown')
        self.assertEqual(self.h.bookings(), [])

    def test_the_stored_inputs_are_cleared_when_finished_or_expired(self) -> None:
        def stored() -> list[tuple[str, str | None]]:
            with self.h.registry._transaction() as db:
                return [tuple(row) for row in db.execute('SELECT state, inputs FROM agent_changes ORDER BY rowid')]
        finished = self.h.preview()['change']
        self.h.preview()
        self.assertTrue(all(inputs for _, inputs in stored()))
        self.h.confirm(finished)
        later = self.h.registry._clock() + 901
        self.h.registry._clock = lambda: later
        self.h.tool('owner-secret', 'booking__list', {})  # any verb call clears what expired
        self.assertEqual(stored(), [('done', None), ('expired', None)])


class WorkerPreviewTests(unittest.TestCase):
    """`transcript create` has its Preview made by the transcribe worker, as a job."""

    def setUp(self) -> None:
        self.h = AgentHarness(self)
        self.h.api.secrets['worker-secret'] = 'transcribe'
        media = self.h.tool('named-secret', 'media__list', {'owner': self.h.project})['result']['locations'][0]
        self.preview = self.h.tool('named-secret', 'transcript__create', {'media': media['id'], 'language': 'en'})

    def _worker_reports(self) -> None:
        job = self.h.post('worker-secret', '/v1/transcribe/claim').body['job']
        plan = {'files_found': 1, 'already_done': 0, 'hours_pending': 1.0, 'estimated_cost': 0.4, 'snapshot': 'a' * 64}
        report = {'job_id': job['job_id'], 'token': job['token'], 'kind': 'preview', 'data': plan}
        self.assertEqual(self.h.post('worker-secret', '/v1/transcribe/report', report).status, 200)

    def test_the_change_waits_for_the_plan_then_confirms(self) -> None:
        self.assertIn('Not saved yet', self.preview['notice'])
        self.assertIn(f"transcript get {self.preview['plan']['job_id']}", self.preview['notice'])
        self.assertEqual(self.h.confirm(self.preview['change'])['rule'], 'change_pending')
        self._worker_reports()
        done = self.h.confirm(self.preview['change'])
        self.assertEqual(done['outcome'], 'done')
        self.assertEqual(self.h.confirm(self.preview['change']), done)
        self.assertEqual(self.h.post('worker-secret', '/v1/transcribe/claim').body['job']['kind'], 'transcript.run')

    def test_the_rows_the_worker_causes_name_the_ai_agent(self) -> None:
        self._worker_reports()
        self.assertEqual(self.h.confirm(self.preview['change'])['outcome'], 'done')
        job = self.h.post('worker-secret', '/v1/transcribe/claim').body['job']
        self.assertEqual(self.h.post('worker-secret', '/v1/transcribe/fail', {'job_id': job['job_id'], 'token': job['token']}).status, 200)
        with self.h.registry._transaction() as db:
            rows = db.execute("SELECT action, (SELECT agent FROM audit_agents g WHERE g.audit_id = audit.id) FROM audit "
                              "WHERE action LIKE 'transcript_%' ORDER BY id").fetchall()
        self.assertEqual(rows, [('transcript_created', 'helper'), ('transcript_failed', 'helper')])


class ApiTransport:
    """The transcribe worker's way to the API, without a socket."""

    def __init__(self, api: VerbAPI) -> None:
        self.api = api

    def send(self, method: str, path: str, headers: Any, body: bytes) -> tuple[int, dict[str, Any]]:
        response = self.api(Request(method, path, headers, body))
        return response.status, dict(response.body)


class OutsideShareTests(unittest.TestCase):
    """An AI agent may name a NAS folder in `media link` (#974); the transcribe worker still opens only a configured share."""

    def test_transcript_create_for_a_folder_outside_the_shares_is_refused_and_opens_nothing(self) -> None:
        h = AgentHarness(self)
        h.api.secrets['worker-secret'] = 'transcribe'
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        share, outside = Path(directory.name).resolve() / 'share', Path(directory.name).resolve() / 'outside'
        share.mkdir()
        wav(outside / 'one.wav')
        media = link_media(h.registry, h.project, str(outside), role='backup')
        preview = h.tool('named-secret', 'transcript__create', {'media': media, 'language': 'en'})
        queue = TranscribeQueue(ApiTransport(h.api), 'worker-secret')
        client = FakeElevenLabs([])
        worker = TranscriptWorker(client, queue.report, shares={'Studio': str(share)})

        touched: list[str] = []
        def watched(real: Any) -> Any:
            def call(path: Any = '.', *args: Any, **kwargs: Any) -> Any:
                if isinstance(path, (str, os.PathLike)) and Path(os.fsdecode(path)).is_relative_to(outside):
                    touched.append(os.fsdecode(path))
                return real(path, *args, **kwargs)
            return call
        with patch('builtins.open', watched(open)), patch('io.open', watched(io.open)), patch('os.open', watched(os.open)), \
                patch('os.scandir', watched(os.scandir)), patch('os.listdir', watched(os.listdir)):
            self.assertTrue(Worker(queue, 'transcribe', {'transcript.preview': worker.preview}).run_once())

        self.assertEqual(touched, [])
        self.assertEqual(client.calls, [])
        self.assertEqual(sorted(path.name for path in outside.iterdir()), ['one.wav'])
        read = h.tool('named-secret', 'transcript__get', {'transcript': str(preview['plan']['job_id'])})
        self.assertEqual((read['outcome'], read['rule']), ('refused', 'outside_shares'))
        self.assertEqual(h.confirm(preview['change'])['outcome'], 'refused')
        self.assertIsNone(h.post('worker-secret', '/v1/transcribe/claim').body['job'])


class RecordTests(unittest.TestCase):
    def setUp(self) -> None:
        self.h = AgentHarness(self)

    def test_audit_activity_and_the_write_record_show_the_agent_beside_the_person(self) -> None:
        done = self.h.confirm(self.h.preview()['change'])
        entries = self.h.tool('owner-secret', 'project__activity', {'project': self.h.project})['result']['entries']
        self.assertEqual([(e['actor'], e.get('agent')) for e in entries if e['action'] == 'booking_book'], [(OWNER, 'helper')])
        self.assertEqual([e.get('agent') for e in entries if e['action'] == 'note'], [None])
        audit = self.h.registry.audit(done['result']['booking_id'])
        self.assertEqual([(a.actor, a.agent) for a in audit], [(OWNER, 'helper')])
        with self.h.registry._transaction() as db:
            records = [tuple(row) for row in db.execute('SELECT verb, person, agent, idempotency_key, ai_group, at > 0 FROM agent_writes')]
        self.assertEqual(records, [('bay book', OWNER, 'helper', done['result']['idempotency_key'], 'alone', 1)])

    def test_a_write_by_the_person_shows_no_agent(self) -> None:
        preview = self.h.post('owner-secret', '/v1/bay/book', self.h.booking()).body
        self.h.post('owner-secret', '/v1/bay/book', self.h.booking(confirm=preview['token'], idempotency_key=preview['plan']['idempotency_key']))
        self.assertEqual({a.agent for a in self.h.registry.activity(self.h.project)}, {None})


class RefusalTests(unittest.TestCase):
    def setUp(self) -> None:
        self.h = AgentHarness(self)

    CASES = (('person grant', {'person_id': STAFF, 'permission': 'unmasked'}, 'ai_agent_never'),
             ('concern scan', {'project': 'x', 'owner': 'y'}, 'ai_agent_not_offered'))

    def _cli(self, *argv: str) -> tuple[int, str]:
        out = io.StringIO()
        with patch.dict(os.environ, {'T6_API_URL': self.h.url, 'T6_API_SECRET': 'named-secret'}), contextlib.redirect_stdout(out):
            return cli.main(list(argv)), out.getvalue()

    def test_the_other_groups_are_refused_through_mcp_and_the_api(self) -> None:
        for verb, body, rule in self.CASES:
            with self.subTest(verb):
                noun, name = verb.split()
                self.assertEqual(self.h.tool('named-secret', f'{noun}__{name}', body)['rule'], rule)
                self.assertEqual(self.h.post('named-secret', f'/v1/{noun}/{name}', body).body['rule'], rule)

    def test_the_other_groups_are_refused_through_the_t6_command(self) -> None:
        code, out = self._cli('person', 'grant', STAFF, 'unmasked')
        self.assertEqual(code, 2)
        self.assertIn('ai_agent_never', out)
        self.assertIsNone(self.h.api.people.authorize(STAFF, 'reader'))
        self.assertNotIn('unmasked', (self.h.api.people.get(STAFF) or {})['permissions'])

    def test_the_t6_command_previews_and_confirms(self) -> None:
        code, out = self._cli('bay', 'book', self.h.bay, STAFF, self.h.project, '--start', MORNING['start'], '--end', MORNING['end'])
        self.assertEqual(code, 0)
        change = json.loads(out)['change']
        code, out = self._cli('change', 'confirm', '--change', change)
        self.assertEqual((code, json.loads(out)['outcome']), (0, 'done'))
        self.assertEqual(len(self.h.bookings()), 1)

    def test_a_verb_without_a_group_is_refused(self) -> None:
        routes = {path: replace(v, ai_group=None) if (v.noun, v.verb) == ('bay', 'book') else v for path, v in self.h.api.routes.items()}
        self.h.api.routes = routes
        self.assertEqual(self.h.preview()['rule'], 'ai_agent_not_offered')
        self.assertEqual(self.h.post('named-secret', '/v1/bay/book', self.h.booking()).body['rule'], 'ai_agent_not_offered')

    def test_an_agent_is_refused_what_its_person_may_not_do(self) -> None:
        with self.h.registry._transaction() as db:
            db.execute("DELETE FROM person_permissions WHERE person_id = ? AND permission = 'bookings'", (OWNER,))
        refused = self.h.preview()
        self.assertEqual((refused['outcome'], refused['rule']), ('refused', 'permission'))

    def test_the_persons_permission_is_checked_again_at_confirm(self) -> None:
        change = self.h.preview()['change']
        with self.h.registry._transaction() as db:
            db.execute("DELETE FROM person_permissions WHERE person_id = ? AND permission = 'bookings'", (OWNER,))
        self.assertEqual(self.h.confirm(change)['rule'], 'permission')
        self.assertEqual(self.h.bookings(), [])

    def test_an_agent_cannot_force_an_overlapping_booking(self) -> None:
        self.h.confirm(self.h.preview()['change'])
        for answer in (self.h.preview(force=True), self.h.post('named-secret', '/v1/bay/book', self.h.booking(force=True)).body):
            self.assertEqual((answer['outcome'], answer['rule']), ('refused', 'overlap'))
        self.assertEqual(len(self.h.bookings()), 1)


if __name__ == '__main__':
    unittest.main()
