"""An AI agent reads T6 with its own secret (#953, spec #873): identity, real-names switch, routes, logs and the start."""
import json
import tempfile
import unittest
from typing import Any
from unittest.mock import patch

from http_helper import start_test_server
from t6.apps.mcp import MCPServer
from t6.apps.server.ai_agents import AIAgent, ai_agents_from_env
from t6.apps.server.app import Request, WebhookApp
from t6.apps.server.http import make_server
from t6.apps.server.queue import JobQueue
from t6.apps.server.verbs import VerbAPI
from t6.client import APIError, Client
from t6.persons.person import People
from t6.preview import PreviewTokens
from t6.privacy import Person, Registry
from t6.projects.registry.sqlite import SqliteProjectRegistry
from t6.verbs import VERBS
from test_mcp import seeded_project

# The write tools of an AI agent with real names: the "alone" verbs that have a Preview (#955, #959).
AGENT_WRITE_TOOLS = [
    'bay__book', 'booking__extend', 'booking__move', 'camera__enrich', 'change__confirm', 'concern__note', 'concern__raise', 'concern__record-message',
    'concern__reopen', 'concern__resolve', 'contact__create', 'deliverable__define', 'deliverable__edit', 'drive__add', 'drive__assign',
    'drive__catalog-snapshot', 'drive__edit', 'drive__promote-serial', 'drive__receive', 'drive__release', 'drive__return', 'drive__unassign',
    'jo__assign', 'jo__block', 'jo__delay', 'jo__note', 'jo__raise', 'jo__reassign', 'jo__submit', 'jo__unblock', 'media__unlink', 'movement__correct',
    'package__prepare', 'person__shift', 'swing__assign', 'swing__return', 'swing__unassign', 'transcript__create', 'transcript__speakers', 'transcript__translate',
    'version__add']
# And the write tools of every "tap" verb (#957, #958).
AGENT_TAP_TOOLS = [
    'abang__cancel', 'abang__request', 'approval__request', 'booking__cancel', 'deliverable__delay', 'deliverable__deliver',
    'deliverable__milestone__record', 'deliverable__miss', 'deliverable__rebind', 'drive__mapping__apply', 'drive__recycle', 'drive__reload', 'drive__retire',
    'frameio__project__link', 'frameio__project__unlink', 'jo__cancel', 'jo__close', 'lead__move', 'list__close', 'list__owner', 'list__up', 'machine__edit', 'media__link', 'meeting-notes__mark-sent',
    'meeting-notes__trash', 'package__accept',
    'package__check', 'package__handoff', 'package__reject', 'person__add', 'person__assign', 'person__create', 'person__master-brief',
    'person__unassign', 'project__archive', 'project__hold', 'project__link-chat', 'project__resume', 'project__start', 'project__unlink-chat', 'queue__dismiss', 'timeline__link', 'timeline__restamp',
    'version__lock', 'vfxprep__check', 'vfxprep__export', 'vfxprep__mark', 'vfxprep__nest', 'vfxprep__prepare', 'vfxprep__rename', 'vfxprep__undo']
# And the "alone" verbs without a Preview, which save at once (#956); `jo format` takes its file's text (#959).
AGENT_ONE_STEP_TOOLS = [
    'bay__stamps__refresh', 'bill__add', 'bill__remove', 'bill__undo', 'bill__update', 'crm__cancel', 'crm__done', 'crm__log', 'crm__snooze', 'crm__unsnooze', 'crm__update', 'drive__approve',
    'drive__approve__undo', 'drive__mapping__propose', 'jo__draft', 'jo__format', 'lead__capture', 'lead__defer', 'lead__undo', 'list__add', 'list__copy', 'list__detach', 'list__drop', 'list__make',
    'list__resync', 'list__sync', 'list__tick', 'list__untick', 'meeting-notes__append', 'vfxprep__job', 'vfxprep__plan']

OWNER, STAFF, GONE = ('t6n_' + c * 32 for c in '789')
NAME = 'Client Corp'  # synthetic: the name in the seeded Project's Media location
SETTING = 'T6_API_AI_AGENT_SECRETS'


class Harness:
    def __init__(self, test: unittest.TestCase) -> None:
        directory = tempfile.TemporaryDirectory()
        test.addCleanup(directory.cleanup)
        self.registry = SqliteProjectRegistry(directory.name + '/registry')
        self.project = seeded_project(self.registry)
        with self.registry._transaction() as db:
            for person, active in ((OWNER, 1), (STAFF, 1), (GONE, 0)):
                db.execute("INSERT INTO persons VALUES (?, 'staff', '[]', '[]', NULL, 0, ?)", (person, active))
            db.executemany("INSERT INTO person_permissions VALUES (?, ?)", [(OWNER, 'operator'), (OWNER, 'admin')])
        self.lines: list[str] = []
        queue = JobQueue(directory.name + '/queue')
        self.api = VerbAPI(
            People(self.registry, PreviewTokens('test')), queue, {'mcp-secret': 'mcp', 'owner-secret': OWNER}, lambda _: None,
            self.tap_app(directory.name, queue), privacy_registry=Registry(people=[Person(name=NAME)]), request_log=self.lines.append,
            ai_agents={'named-secret': AIAgent(OWNER, 'helper', True), 'masked-secret': AIAgent(OWNER, 'drafter'),
                       'staff-secret': AIAgent(STAFF, 'planner', True), 'gone-secret': AIAgent(GONE, 'sorter', True)})
        server = make_server(('127.0.0.1', 0), self.api)
        start_test_server(server)
        test.addCleanup(server.server_close)
        test.addCleanup(server.shutdown)
        self.url = f'http://127.0.0.1:{server.server_address[1]}'

    def tap_app(self, directory: str, queue: JobQueue) -> WebhookApp | None:
        """The app that sends operator cards; None here, as on a server without them."""
        return None

    def client(self, secret: str) -> Client:
        return Client(self.url, secret)

    def tool(self, secret: str, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """One tool call through the MCP server, over HTTP to the test API."""
        response = MCPServer(self.client(secret)).handle(
            {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {'name': name, 'arguments': arguments}})
        assert response is not None
        return dict(json.loads(response['result']['content'][0]['text']))

    def post(self, secret: str, path: str, body: Any = None, method: str = 'POST', **headers: str) -> Any:
        headers['Authorization'] = 'Bearer ' + secret
        return self.api(Request(method, path, headers, json.dumps(body or {}).encode()))


class AIAgentReadTests(unittest.TestCase):
    def setUp(self) -> None:
        self.h = Harness(self)

    def _media(self, secret: str) -> str:
        return json.dumps(self.h.tool(secret, 'media__list', {'owner': self.h.project}))

    def _media_direct(self, secret: str) -> str:
        return json.dumps(self.h.post(secret, '/v1/media/list', {'owner': self.h.project}).body)

    def test_an_agent_with_real_names_reads_them(self) -> None:
        self.assertIn(NAME, self._media('named-secret'))
        self.assertIn(NAME, self._media_direct('named-secret'))

    def test_an_agent_without_real_names_is_masked_even_for_the_owner(self) -> None:
        for read in (self._media, self._media_direct):
            answer = read('masked-secret')
            self.assertIn('"done"', answer)
            self.assertNotIn(NAME, answer)

    def test_the_switch_does_not_exceed_what_the_person_may_read(self) -> None:
        for read in (self._media, self._media_direct):
            answer = read('staff-secret')
            self.assertIn('"done"', answer)
            self.assertNotIn(NAME, answer)

    def test_the_persons_own_role_checks_apply(self) -> None:
        self.assertEqual(self.h.tool('named-secret', 'queue__failed', {})['outcome'], 'done')
        self.assertEqual(self.h.tool('staff-secret', 'queue__failed', {})['rule'], 'permission')
        self.assertEqual(self.h.tool('gone-secret', 'media__list', {'owner': self.h.project})['outcome'], 'refused')

    def test_the_mcp_service_stays_masked(self) -> None:
        self.assertNotIn(NAME, self._media('mcp-secret'))

    def test_a_caller_that_needs_real_names_is_stopped_without_the_switch(self) -> None:
        body = {'owner': self.h.project}
        headers = {'X-T6-Require-Unmasked': '1'}
        self.assertEqual(self.h.post('masked-secret', '/v1/media/list', body, **headers).body['rule'], 'unmasked')
        self.assertEqual(self.h.post('named-secret', '/v1/media/list', body, **headers).body['outcome'], 'done')


class AIAgentWriteAndRouteTests(unittest.TestCase):
    def setUp(self) -> None:
        self.h = Harness(self)

    def test_every_write_route_is_refused_with_a_named_rule_unless_the_agent_may_preview_it(self) -> None:
        writes = [(path, verb) for path, verb in self.h.api.routes.items() if not verb.read_only]
        self.assertGreater(len(writes), 100)
        taps = {name.replace('__', ' ') for name in AGENT_TAP_TOOLS}
        rules = {'never': 'ai_agent_never', 'not_offered': 'ai_agent_not_offered'}
        for path, verb in writes:
            for secret in ('masked-secret', 'staff-secret', 'named-secret'):
                with self.subTest(secret=secret, path=path):
                    response = self.h.post(secret, path)
                    if secret != 'named-secret':
                        self.assertEqual((response.status, response.body['rule']), (200, 'ai_agent_masked'))
                    elif verb.ai_group == 'alone' or f'{verb.noun} {verb.verb}' in taps:
                        self.assertFalse(str(response.body.get('rule')).startswith('ai_agent'))
                    else:
                        self.assertEqual((response.status, response.body['outcome'], response.body['rule']), (200, 'refused', rules[str(verb.ai_group)]))

    def test_a_write_changes_nothing(self) -> None:
        grant = {'person_id': STAFF, 'permission': 'unmasked'}
        self.assertEqual(self.h.post('named-secret', '/v1/person/grant', grant).body['rule'], 'ai_agent_never')
        person = self.h.api.people.get(STAFF)
        assert person is not None
        self.assertNotIn('unmasked', person['permissions'])

    def test_the_catalogue_and_health_are_open(self) -> None:
        for secret in ('named-secret', 'masked-secret'):
            self.assertEqual(self.h.post(secret, '/v1/commands', method='GET').status, 200)
            self.assertEqual(self.h.post(secret, '/health', method='GET').status, 200)

    def test_every_other_route_is_refused(self) -> None:
        for path in ('/v1/admin/media/migrate', '/tap', '/v1/transcribe/claim', '/v1/transcribe/result', '/v1/agent/heartbeat',
                     '/v1/agent/claim', '/registry/projects', '/queue/claim', '/nothing'):
            with self.subTest(path):
                self.assertEqual(self.h.post('named-secret', path).status, 403)
        with self.assertRaises(APIError) as refused:
            self.h.client('named-secret').tap({}, idempotency_key='k')
        self.assertEqual(refused.exception.status, 403)

    def test_an_agent_cannot_act_on_behalf_of_a_telegram_user(self) -> None:
        response = self.h.post('named-secret', '/v1/media/list', {'owner': self.h.project}, **{'X-Telegram-User-Id': '1'})
        self.assertEqual(response.body['rule'], 'identity')


class AIAgentRecordTests(unittest.TestCase):
    def setUp(self) -> None:
        self.h = Harness(self)

    def test_the_request_log_and_agent_usage_show_the_agent_beside_the_person(self) -> None:
        self.h.tool('named-secret', 'media__list', {'owner': self.h.project})
        self.h.tool('named-secret', 'media__list', {'owner': self.h.project})
        self.h.tool('masked-secret', 'media__list', {'owner': self.h.project})
        self.h.post('owner-secret', '/v1/media/list', {'owner': self.h.project})
        self.assertIn(f'identity={OWNER} agent=helper verb=media.list', self.h.lines[0])
        self.assertIn(f'identity={OWNER} verb=media.list', self.h.lines[-1])
        usage = self.h.tool('owner-secret', 'agent__usage', {'include_outcomes': True})['result']
        for rows in (usage['usage'], usage['by_outcome']):
            self.assertEqual({(row['identity'], row.get('agent'), row['count']) for row in rows if row['verb'] == 'media.list'},
                             {(OWNER, 'helper', 2), (OWNER, 'drafter', 1), (OWNER, None, 1)})


class AIAgentSettingTests(unittest.TestCase):
    ENTRY = {'person': OWNER, 'agent': 'helper', 'real_names': True}

    def _env(self, value: Any, **other: str) -> dict[str, str]:
        return {SETTING: value if isinstance(value, str) else json.dumps(value), **other}

    def test_no_setting_means_no_agents(self) -> None:
        self.assertEqual(ai_agents_from_env({}), {})

    def test_the_switch_is_off_when_left_out(self) -> None:
        agents = ai_agents_from_env(self._env({'secret-a': {'person': OWNER, 'agent': 'drafter'}, 'secret-b': self.ENTRY}))
        self.assertEqual(agents, {'secret-a': AIAgent(OWNER, 'drafter', False), 'secret-b': AIAgent(OWNER, 'helper', True)})

    def test_two_persons_may_use_the_same_agent_name(self) -> None:
        self.assertEqual(len(ai_agents_from_env(self._env({'a': self.ENTRY, 'b': {**self.ENTRY, 'person': STAFF}}))), 2)

    def test_a_bad_setting_stops_the_start_and_names_only_the_setting(self) -> None:
        entry = self.ENTRY
        bad: list[Any] = [
            'secret-a not json', '["secret-a"]', {'': entry}, {'s\u00e9cret-a': entry}, {'secret-a': 'helper'}, {'secret-a': {'agent': 'helper'}},
            {'secret-a': {'person': OWNER}}, {'secret-a': {**entry, 'person': 'mcp'}}, {'secret-a': {**entry, 'agent': 'Secret Agent'}},
            {'secret-a': {**entry, 'agent': ''}}, {'secret-a': {**entry, 'real_names': 'yes'}}, {'secret-a': {**entry, 'realnames': True}},
            {'secret-a': entry, 'secret-b': entry},  # one agent name twice for one Person
            '{"secret-a": %s, "secret-a": %s}' % (json.dumps(entry), json.dumps({**entry, 'agent': 'planner'})),
        ]
        for value in bad:
            with self.subTest(value=value):
                with self.assertRaises(ValueError) as stopped:
                    ai_agents_from_env(self._env(value))
                self.assertEqual(str(stopped.exception), f'Invalid {SETTING}')
                self.assertTrue(stopped.exception.__suppress_context__ or stopped.exception.__context__ is None)

    def test_a_secret_that_is_also_an_api_secret_stops_the_start(self) -> None:
        with self.assertRaises(ValueError) as stopped:
            ai_agents_from_env(self._env({'shared': self.ENTRY}, T6_API_SECRETS=json.dumps({'shared': 'mcp'})))
        self.assertEqual(str(stopped.exception), f'Invalid {SETTING}')

    def test_the_server_start_stops_on_a_bad_entry(self) -> None:
        from t6.apps.server.__main__ import main

        with tempfile.TemporaryDirectory() as directory:
            environ = {'T6_QUEUE_DB': directory + '/queue', 'T6_REGISTRY_DB': directory + '/registry',
                       SETTING: json.dumps({'secret-a': {'person': OWNER}})}
            with patch.dict('os.environ', environ, clear=True), self.assertRaisesRegex(ValueError, f'^Invalid {SETTING}$'):
                main()


class AIAgentToolListTests(unittest.TestCase):
    def test_an_agent_without_real_names_gets_only_the_read_tools(self) -> None:
        h = Harness(self)
        names = {tool['name'] for tool in MCPServer(h.client('masked-secret')).tools()}
        self.assertEqual(names, {MCPServer._name(v.noun, v.verb) for v in VERBS if v.read_only})


if __name__ == '__main__':
    unittest.main()
