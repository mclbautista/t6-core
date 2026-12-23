"""The verb-call table and the `agent list` / `agent usage` read verbs (#859, spec #856 D18, D20, D14)."""
import io
import json
import os
import re
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from unittest.mock import patch

from t6.domain.studio_time import MANILA
from t6.apps.mcp import MCPServer
from t6.client import Client
from t6.verbs import AgentUsageInput
from t6.persons.person import People
from t6.preview import PreviewTokens
from t6.privacy import Registry
from t6.integrations.resolve.agent_heartbeats import AgentHeartbeats
from t6.integrations.resolve.agent_jobs import agent_identity
from t6.apps.server.app import Request
from t6.apps.server.verbs import VerbAPI
from t6.apps.ops.verb_calls import KEEP_DAYS, VerbCalls
from test_person import MemoryRegistry

ROOT = Path(__file__).resolve().parents[1]
STAFF, OWNER = 't6n_' + '1' * 32, 't6n_' + '2' * 32
HEARTBEAT: dict[str, Any] = {
    'agent_version': '0.1.0',
    'adapters': [{'name': 'resolve', 'kinds': ['resolve.plan', 'resolve.apply'], 'ready': True, 'reason': None, 'app_version': '20.2', 'mcp_up': True},
                 {'name': 'premiere', 'kinds': ['premiere.probe'], 'ready': False, 'reason': 'Premiere is not running', 'app_version': None, 'mcp_up': False}],
    'projects': {'resolve': ['Local/Show/Ep1'], 'premiere': []},
    'pause': None,
    'current_job': None,
}


def at(text: str) -> float:
    """A Manila wall-clock time as the registry clock reads it."""
    return datetime.fromisoformat(text).replace(tzinfo=MANILA).timestamp()


class Harness:
    def __init__(self, test: unittest.TestCase, request_log: Any = None) -> None:
        self.registry = MemoryRegistry()
        test.addCleanup(self.registry.db.close)
        self.now = at('2026-12-03T10:00:00')
        self.registry._clock = lambda: self.now
        with self.registry._transaction() as db:
            db.execute("INSERT INTO persons VALUES (?, 'staff', '[]', '[]', 42, 0, 1)", (STAFF,))
            db.execute("INSERT INTO persons VALUES (?, 'staff', '[]', '[]', 43, 0, 1)", (OWNER,))
            db.execute("INSERT INTO person_permissions VALUES (?, 'admin')", (OWNER,))
        directory = tempfile.TemporaryDirectory()
        test.addCleanup(directory.cleanup)
        self.api = VerbAPI(People(self.registry, PreviewTokens('test'), {'munki': frozenset({'fleet'}), 'reports': frozenset({'agent_usage'}), 'fleet-page': frozenset({'agent_usage'}), 'hermes': frozenset({'agent_usage'})}), None,
                           {'staff': STAFF, 'owner': OWNER, 'munki': 'munki', 'gateway': 'gateway', 'mcp': 'mcp', 'reports': 'reports', 'fleet-page': 'fleet-page', 'hermes': 'hermes', 'agent-a': agent_identity('edit-a')},
                           lambda *args: None, request_log=request_log, privacy_registry=Registry(people=[]))

    def call(self, path: str, body: Any = None, secret: str = 'staff', **headers: str) -> Any:
        headers['Authorization'] = 'Bearer ' + secret
        data = body if isinstance(body, bytes) else json.dumps(body or {}).encode()
        return self.api(Request('POST', path, headers, data))

    def rows(self) -> list[tuple[str, str, str, str]]:
        return [tuple(row) for row in self.registry.db.execute('SELECT day, verb, identity, outcome FROM verb_calls ORDER BY rowid')]


class VerbCallTableTests(unittest.TestCase):
    """D18: one row per API verb call (day, verb, identity, outcome), refusals included, kept 90 days."""

    def setUp(self) -> None:
        self.h = Harness(self)

    def test_a_done_call_adds_one_row_with_the_studio_day(self) -> None:
        self.h.now = at('2026-12-03T23:30:00')  # 15:30 UTC, still 3 December in Manila
        self.assertEqual(self.h.call('/v1/agent/list').body['outcome'], 'done')
        self.assertEqual(self.h.rows(), [('2026-12-03', 'agent.list', STAFF, 'done')])

    def test_refusals_and_errors_add_one_row_each(self) -> None:
        self.h.call('/v1/agent/usage')
        self.h.call('/v1/agent/list', secret='wrong')
        self.h.call('/v1/agent/list', b'[1]')
        self.assertEqual(self.h.rows(), [('2026-12-03', 'agent.usage', STAFF, 'refused:permission'),
                                         ('2026-12-03', 'agent.list', '-', 'refused:unauthorized'),
                                         ('2026-12-03', 'agent.list', STAFF, 'error:422')])

    def test_the_gateway_on_behalf_of_a_person_records_the_person(self) -> None:
        self.h.call('/v1/agent/list', secret='gateway', **{'X-Telegram-User-Id': '42'})
        self.assertEqual(self.h.rows(), [('2026-12-03', 'agent.list', STAFF, 'done')])

    def test_rows_are_written_with_or_without_the_request_log(self) -> None:
        lines: list[str] = []
        logged = Harness(self, request_log=lines.append)
        logged.call('/v1/agent/list', secret='munki')
        self.assertEqual(logged.rows(), [('2026-12-03', 'agent.list', 'munki', 'done')])
        self.assertEqual(len(lines), 1)

    def test_agent_routes_and_other_non_verb_paths_add_no_row(self) -> None:
        self.assertEqual(self.h.call('/v1/agent/heartbeat', HEARTBEAT, secret='agent-a').status, 200)
        self.h.call('/v1/commands')
        self.h.call('/v1/Jane-Doe/secret-path')
        self.assertEqual(self.h.rows(), [])

    def test_no_row_is_older_than_90_days(self) -> None:
        self.assertEqual(KEEP_DAYS, 90)
        self.h.now = at('2026-09-01T12:00:00')
        self.h.call('/v1/agent/list')
        self.h.now = at('2026-09-04T12:00:00')
        self.h.call('/v1/agent/list')
        self.h.now = at('2026-12-02T12:00:00')  # 2026-09-03 is 90 days back: 1 September goes, 4 September stays
        self.h.call('/v1/agent/list')
        self.assertEqual([row[0] for row in self.h.rows()], ['2026-09-04', '2026-12-02'])
        self.h.now = at('2026-12-04T12:00:00')
        VerbCalls(self.h.registry).prune()
        self.assertEqual([row[0] for row in self.h.rows()], ['2026-12-02'])


class AgentListTests(unittest.TestCase):
    """D20: `agent list`, role reader, every host from its last heartbeat."""

    def setUp(self) -> None:
        self.h = Harness(self)

    def test_every_host_with_its_heartbeat_last_seen_and_observed(self) -> None:
        heartbeats = AgentHeartbeats(self.h.registry)
        heartbeats.record(agent_identity('edit-b'), {**HEARTBEAT, 'pause': {'who': STAFF, 'when': '2026-12-03T09:00:00+08:00'}, 'current_job': 7})
        self.h.now += 60
        heartbeats.record(agent_identity('edit-a'), HEARTBEAT)
        self.h.now += 60
        response = self.h.call('/v1/agent/list')
        self.assertEqual(response.body['outcome'], 'done')
        agents = response.body['result']['agents']
        self.assertEqual([(a['host'], a['observed'], a['last_seen']) for a in agents],
                         [('edit-a', True, '2026-12-03T10:01:00+08:00'), ('edit-b', False, '2026-12-03T10:00:00+08:00')])
        self.assertEqual(agents[0]['adapters'], HEARTBEAT['adapters'])
        self.assertEqual(agents[0]['projects'], HEARTBEAT['projects'])
        self.assertEqual(agents[0]['agent_version'], '0.1.0')
        self.assertEqual((agents[1]['pause'], agents[1]['current_job']), ({'who': STAFF, 'when': '2026-12-03T09:00:00+08:00'}, 7))

    def test_no_heartbeat_yet_is_an_empty_list(self) -> None:
        self.assertEqual(self.h.call('/v1/agent/list').body['result'], {'agents': []})

    def test_a_reader_service_may_list_and_an_agent_identity_may_not(self) -> None:
        self.assertEqual(self.h.call('/v1/agent/list', secret='munki').body['outcome'], 'done')
        self.assertEqual(self.h.call('/v1/agent/list', secret='agent-a').status, 404)

    def test_agent_list_is_a_read_only_mcp_tool(self) -> None:
        names = {tool['name'] for tool in MCPServer(None).tools()}
        self.assertIn('agent__list', names)


class AgentUsageTests(unittest.TestCase):
    """`agent usage`: the owner's weekly counts per verb and identity for the last 12 weeks."""

    def setUp(self) -> None:
        self.h = Harness(self)

    def test_refused_for_anyone_but_the_owner(self) -> None:
        for secret in ('staff', 'munki', 'gateway'):
            with self.subTest(secret=secret):
                body = self.h.call('/v1/agent/usage', secret=secret).body
                self.assertEqual((body['outcome'], body['rule']), ('refused', 'permission'))
        body = self.h.call('/v1/agent/usage', secret='gateway', **{'X-Telegram-User-Id': '42'}).body
        self.assertEqual(body['outcome'], 'refused')
        self.assertEqual(self.h.call('/v1/agent/usage', secret='owner').body['outcome'], 'done')
        self.assertEqual(self.h.call('/v1/agent/usage', secret='gateway', **{'X-Telegram-User-Id': '43'}).body['outcome'], 'done')

    def test_weekly_counts_per_verb_and_identity_for_the_last_12_weeks(self) -> None:
        calls = VerbCalls(self.h.registry)
        self.h.now = at('2026-09-10T12:00:00')  # 13 weeks before this week: left out
        calls.record('agent.list', 'done', identity=STAFF)
        self.h.now = at('2026-09-14T12:00:00')  # Monday, 11 weeks before 30 November: the oldest week shown
        calls.record('agent.list', 'done', identity=STAFF)
        self.h.now = at('2026-11-30T09:00:00')  # Monday of this week
        calls.record('agent.list', 'done', identity=STAFF)
        calls.record('agent.list', 'refused:permission', identity=STAFF)
        calls.record('agent.list', 'done', identity='munki')
        self.h.now = at('2026-12-02T09:00:00')
        calls.record('machine.sync', 'preview', identity='munki')
        self.h.now = at('2026-12-03T10:00:00')
        body = self.h.call('/v1/agent/usage', secret='owner').body
        self.assertEqual(body['result'], {'weeks': 12, 'usage': [
            {'week': '2026-11-30', 'verb': 'agent.list', 'identity': 'munki', 'count': 1},
            {'week': '2026-11-30', 'verb': 'agent.list', 'identity': STAFF, 'count': 2},
            {'week': '2026-11-30', 'verb': 'machine.sync', 'identity': 'munki', 'count': 1},
            {'week': '2026-09-14', 'verb': 'agent.list', 'identity': STAFF, 'count': 1},
        ]})

    def test_a_service_granted_only_agent_usage_reads_the_weekly_counts(self) -> None:
        """#872: the fleet page's service holds `agent_usage`, not `admin`."""
        VerbCalls(self.h.registry).record('agent.list', 'done', identity=STAFF)
        body = self.h.call('/v1/agent/usage', secret='reports').body
        self.assertEqual(body['outcome'], 'done')
        self.assertEqual(body['result'], {'weeks': 12, 'usage': [{'week': '2026-11-30', 'verb': 'agent.list', 'identity': STAFF, 'count': 1}]})

    def test_the_fleet_page_service_reads_agent_usage_and_agent_list_but_writes_nothing(self) -> None:
        """The fleet page's own service identity is `fleet-page` (t6-fleet#1): granted `agent_usage`, it reads both agent verbs."""
        VerbCalls(self.h.registry).record('agent.list', 'done', identity=STAFF)
        self.assertEqual(self.h.call('/v1/agent/usage', secret='fleet-page').body['outcome'], 'done')
        self.assertEqual(self.h.call('/v1/agent/list', secret='fleet-page').body['outcome'], 'done')
        body = self.h.call('/v1/person/grant', {'person_id': STAFF, 'permission': 'admin'}, secret='fleet-page').body
        self.assertEqual((body['outcome'], body['rule']), ('refused', 'permission'))

    def test_agent_usage_allows_nothing_else(self) -> None:
        """#872: a service with only `agent_usage` is refused on every write verb and on every `admin` verb but `agent usage`."""
        from t6.verbs import VERBS
        checked = 0
        for entry in VERBS:
            if (entry.noun, entry.verb) == ('agent', 'usage') or (entry.read_only and entry.role != 'admin'):
                continue
            with self.subTest(verb=f'{entry.noun} {entry.verb}'):
                if entry.role == 'reader':
                    # A write any reader may call (`crm snooze`) still needs a staff Person, so the service gets no further.
                    self.assertNotEqual(self.h.call(f'/v1/{entry.noun}/{entry.verb}', secret='reports').body.get('outcome'), 'done')
                else:
                    self.assertIsNotNone(self.h.api.people.authorize('reports', entry.role))
                checked += 1
        self.assertGreater(checked, 50)
        body = self.h.call('/v1/person/grant', {'person_id': STAFF, 'permission': 'admin'}, secret='reports').body
        self.assertEqual((body['outcome'], body['rule']), ('refused', 'permission'))

    def test_include_outcomes_counts_each_outcome_per_week_verb_and_identity(self) -> None:
        """#910: done, preview, refused:<rule> and error:<status> are counted apart, beside the unchanged `usage` totals."""
        self.h.now = at('2026-11-25T09:00:00')  # the week before
        self.h.call('/v1/agent/list', secret='munki')
        self.h.now = at('2026-12-03T10:00:00')
        self.h.call('/v1/agent/list')
        self.h.call('/v1/agent/list')
        grant = {'person_id': STAFF, 'permission': 'drives'}
        with patch.dict(os.environ, {'T6_PREVIEW_SIGNING_KEY': 'test'}):
            self.h.call('/v1/person/grant', grant, secret='owner')
        self.h.call('/v1/agent/usage')
        self.h.call('/v1/agent/list', b'["zzz-leak-marker"]')
        result = self.h.call('/v1/agent/usage', {'include_outcomes': True}, secret='hermes').body['result']
        self.assertEqual(result['by_outcome'], [
            {'week': '2026-11-30', 'verb': 'agent.list', 'identity': STAFF, 'outcome': 'done', 'count': 2},
            {'week': '2026-11-30', 'verb': 'agent.list', 'identity': STAFF, 'outcome': 'error:422', 'count': 1},
            {'week': '2026-11-30', 'verb': 'agent.usage', 'identity': STAFF, 'outcome': 'refused:permission', 'count': 1},
            {'week': '2026-11-30', 'verb': 'person.grant', 'identity': OWNER, 'outcome': 'preview', 'count': 1},
            {'week': '2026-11-23', 'verb': 'agent.list', 'identity': 'munki', 'outcome': 'done', 'count': 1},
        ])
        self.assertIn({'week': '2026-11-30', 'verb': 'agent.list', 'identity': STAFF, 'count': 3}, result['usage'])
        for leaked in ('zzz-leak-marker', 'drives'):
            self.assertNotIn(leaked, json.dumps(result))

    def test_without_include_outcomes_the_result_has_no_breakdown(self) -> None:
        """#910: existing callers (`fleet-page`) get the same keys as before."""
        VerbCalls(self.h.registry).record('agent.list', 'done', identity=STAFF)
        for body in ({}, {'include_outcomes': False}):
            with self.subTest(body=body):
                result = self.h.call('/v1/agent/usage', body, secret='fleet-page').body['result']
                self.assertEqual(sorted(result), ['usage', 'weeks'])

    def test_the_client_sends_include_outcomes_only_when_asked(self) -> None:
        """#910: an API from before the field forbids extra inputs, so a call that does not ask for it sends the old body."""
        client = Client('http://t6.test', 'secret')
        calls: list[tuple[Callable[[], object], dict[str, bool]]] = [
            (client.agent_usage, {}), (lambda: client.call('agent', 'usage', AgentUsageInput()), {}),
            (lambda: client.agent_usage(include_outcomes=True), {'include_outcomes': True})]
        for call, expected in calls:
            with self.subTest(expected=expected), patch('t6.client.urlopen', return_value=io.BytesIO(b'{"outcome": "done", "result": {}}')) as sent:
                call()
                self.assertEqual(json.loads(sent.call_args.args[0].data), expected)

    def test_hermes_granted_agent_usage_reads_it_and_nothing_restricted(self) -> None:
        """#910: the stewardship service holds `agent_usage`, not `admin` or `fleet`."""
        self.assertEqual(self.h.call('/v1/agent/usage', {'include_outcomes': True}, secret='hermes').body['outcome'], 'done')
        for path, body in (('/v1/person/grant', {'person_id': STAFF, 'permission': 'admin'}), ('/v1/machine/sync', {'machines': []})):
            with self.subTest(path=path):
                refused = self.h.call(path, body, secret='hermes').body
                self.assertEqual((refused['outcome'], refused['rule']), ('refused', 'permission'))

    def test_include_outcomes_does_not_let_an_unprivileged_caller_in(self) -> None:
        for secret, headers in (('staff', {}), ('munki', {}), ('mcp', {'X-T6-MCP': '1'})):
            with self.subTest(secret=secret):
                body = self.h.call('/v1/agent/usage', {'include_outcomes': True}, secret=secret, **headers).body
                self.assertEqual((body['outcome'], body['rule']), ('refused', 'permission'))

    def test_a_fleet_only_service_is_still_refused(self) -> None:
        body = self.h.call('/v1/agent/usage', secret='munki').body
        self.assertEqual((body['outcome'], body['rule']), ('refused', 'permission'))

    def test_agent_usage_is_a_read(self) -> None:
        self.assertNotIn('idempotency_key', MCPServer(None).entries['agent__usage'].input_model.model_fields)

    def test_agent_usage_is_an_mcp_tool_that_only_its_permission_can_call(self) -> None:
        """Owner decision 2026-12-03 (#856): `t6 mcp` lists `agent usage`; the API still refuses every caller without `agent_usage` (which `admin` includes, #872)."""
        self.assertIn('agent__usage', {tool['name'] for tool in MCPServer(None).tools()})
        body = self.h.call('/v1/agent/usage', secret='mcp', **{'X-T6-MCP': '1'}).body
        self.assertEqual((body['outcome'], body['rule']), ('refused', 'permission'))
        body = self.h.call('/v1/agent/usage', secret='staff', **{'X-T6-MCP': '1'}).body
        self.assertEqual((body['outcome'], body['rule']), ('refused', 'permission'))
        self.assertEqual(self.h.call('/v1/agent/usage', secret='owner', **{'X-T6-MCP': '1'}).body['outcome'], 'done')


class RoleToVerbTableTests(unittest.TestCase):
    """ADR 0005's role-to-verb table lists both verbs with their roles, and the D14 role rows."""

    def table(self) -> dict[str, str]:
        text = (ROOT / 'docs' / 'adr' / '0005-studio-verbs.md').read_text()
        section = text[text.index('## Role-to-verb table'):]
        rows = re.findall(r'^\| `([^`]+)` \| ([^|]+) \|', section, re.MULTILINE)
        return {verb: role.strip() for verb, role in rows}

    def test_both_agent_verbs_are_listed_with_the_role_they_are_declared_with(self) -> None:
        from t6.verbs import VERBS
        table = self.table()
        for name in ('agent list', 'agent usage'):
            with self.subTest(verb=name):
                entry = next(v for v in VERBS if f'{v.noun} {v.verb}' == name)
                self.assertIn(f'`{entry.role}`', table[name])
        self.assertEqual(table['agent list'], '`reader`')

    def test_agent_usage_row_is_admin_or_agent_usage_and_names_the_fleet_page(self) -> None:
        """#872: the row changes from `admin` to `admin` or `agent_usage`; a line names the fleet page's service as its holder."""
        text = (ROOT / 'docs' / 'adr' / '0005-studio-verbs.md').read_text()
        section = text[text.index('## Role-to-verb table'):]
        row = next(line for line in section.splitlines() if line.startswith('| `agent usage` |'))
        self.assertEqual(row.split('|')[2].strip(), '`admin` or `agent_usage`')
        self.assertRegex(re.sub(r'\s+', ' ', section), r'`agent_usage`[^.]*fleet page')

    def test_the_d14_staff_roles_have_rows(self) -> None:
        text = (ROOT / 'docs' / 'adr' / '0005-studio-verbs.md').read_text()
        section = re.sub(r'\s+', ' ', text[text.index('## Role-to-verb table'):])
        for who in ('Assistant editors', 'Online editors, TOC and colorists', 'The owner'):
            with self.subTest(who=who):
                self.assertIn(who, section)
        self.assertIn('`vfxprep', section)


if __name__ == '__main__':
    unittest.main()
