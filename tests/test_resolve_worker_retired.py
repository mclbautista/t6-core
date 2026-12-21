"""The legacy Resolve worker is retired (#861, spec #856 D12, D17, D26): its routes, identity and queue are gone, and a migration
ends the jobs it left and the Timelines that waited on them."""
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from t6.persons.person import SERVICES, People
from t6.preview import PreviewTokens
from t6.projects.registry import sqlite as migrations
from t6.projects.registry.sqlite import RESOLVE_WORKER_RETIRED, RESOLVE_WORKER_RETIRED_VERSION, SqliteProjectRegistry
from t6.integrations.resolve.agent_jobs import agent_identity
from t6.apps.server.app import Request
from t6.apps.server.queue import JobQueue
from t6.apps.server.verbs import VerbAPI
from test_person import MemoryRegistry

REASON = 'Resolve worker retired; link again once the agent stamps'
STAMPS = {name: 't6t_' + char * 32 for name, char in (('legacy', 'a'), ('agent', 'b'), ('done', 'c'), ('failed', 'd'))}


class MigrationTests(unittest.TestCase):
    def test_the_reason_is_the_one_the_spec_names(self) -> None:
        self.assertEqual(RESOLVE_WORKER_RETIRED, REASON)

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'db'
        with patch.object(migrations, '_MIGRATIONS', tuple(m for m in migrations._MIGRATIONS if m[0] < RESOLVE_WORKER_RETIRED_VERSION)):
            SqliteProjectRegistry(self.path)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("PRAGMA foreign_keys = OFF")
            jobs = [('resolve', 'resolve.stamp', 'queued'), ('resolve', 'resolve.stamp', 'claimed'), ('resolve', 'resolve.markers', 'queued'),
                    ('resolve', 'resolve.stamp', 'done'), ('agent-edit-a', 'resolve.plan', 'queued')]
            for n, (queue, kind, state) in enumerate(jobs):
                payload = {'timeline_stamp': STAMPS['agent']} if queue.startswith('agent-') else {'stamp': STAMPS['legacy']}
                db.execute("INSERT INTO internal_jobs (queue, kind, dedupe_key, payload, run_at, state, result, created_at) VALUES (?, ?, ?, ?, 0, ?, ?, 0)",
                           (queue, kind, f'k{n}', json.dumps(payload), state, json.dumps({'status': 'ok', 'value': 'kept'}) if state == 'done' else None))
            for name, state in (('legacy', 'pending'), ('agent', 'pending'), ('done', 'stamped'), ('failed', 'failed')):
                db.execute("INSERT INTO timelines (id, project_id, resolve_media_id, label, stamp_state, stamp_reason) VALUES (?, 't6p_x', 'm', ?, ?, ?)",
                           (STAMPS[name], name, state, 'earlier' if state == 'failed' else None))
        SqliteProjectRegistry(self.path)

    def rows(self, sql: str) -> list[tuple[object, ...]]:
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute(sql).fetchall()

    def test_no_queued_or_claimed_legacy_job_remains_and_each_says_why(self) -> None:
        self.assertEqual(self.rows("SELECT kind, state FROM internal_jobs WHERE queue = 'resolve' AND state IN ('queued', 'claimed')"), [])
        ended = self.rows("SELECT kind, state, result, lease_token FROM internal_jobs WHERE queue = 'resolve' AND state != 'done' ORDER BY id")
        self.assertEqual([(kind, state, token) for kind, state, _, token in ended],
                         [('resolve.stamp', 'dismissed', None), ('resolve.stamp', 'dismissed', None), ('resolve.markers', 'dismissed', None)])
        for row in ended:
            self.assertEqual(json.loads(str(row[2])), {'status': 'failed', 'value': {'outcome': 'refused', 'rule': 'resolve_worker_retired', 'reason': REASON}})
        self.assertEqual(self.rows("SELECT state, result FROM internal_jobs WHERE queue = 'resolve' AND state = 'done'"), [('done', json.dumps({'status': 'ok', 'value': 'kept'}))])
        self.assertEqual(self.rows("SELECT state FROM internal_jobs WHERE queue = 'agent-edit-a'"), [('queued',)])  # the agent's jobs are not the worker's

    def test_no_legacy_timeline_stays_pending_and_each_carries_the_reason(self) -> None:
        self.assertEqual(dict((str(s), (state, reason)) for s, state, reason in self.rows('SELECT id, stamp_state, stamp_reason FROM timelines')), {
            STAMPS['legacy']: ('failed', REASON),
            STAMPS['agent']: ('failed', REASON),  # its stamp is queued on the agent (#863): the agent's outcome still settles it
            STAMPS['done']: ('stamped', None),
            STAMPS['failed']: ('failed', 'earlier')})


class RouteTests(unittest.TestCase):
    def api(self, secrets: dict[str, str]) -> VerbAPI:
        registry = MemoryRegistry()
        self.addCleanup(registry.db.close)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        return VerbAPI(People(registry, PreviewTokens('signing')), JobQueue(Path(directory.name) / 'queue'), secrets, lambda _: None)

    def test_v1_resolve_no_longer_answers(self) -> None:
        api = self.api({'mcp-secret': 'mcp', 'agent-secret': agent_identity('edit-a')})
        for action in ('claim', 'extend', 'report', 'fail', 'agent/claim', 'agent/heartbeat'):
            with self.subTest(action=action):
                response = api(Request('POST', '/v1/resolve/' + action, {'Authorization': 'Bearer mcp-secret'}, b'{}'))
                self.assertEqual(response.status, 404)
                self.assertEqual(api(Request('POST', '/v1/resolve/' + action, {'Authorization': 'Bearer agent-secret'}, b'{}')).status, 403)
        self.assertEqual(api(Request('POST', '/v1/agent/claim', {'Authorization': 'Bearer agent-secret'}, b'{}')).status, 200)

    def test_the_resolve_identity_is_gone(self) -> None:
        self.assertNotIn('resolve', SERVICES)
        with self.assertRaises(ValueError):
            self.api({'resolve-secret': 'resolve'})

    def test_the_resolve_worker_modules_are_gone(self) -> None:
        for module in ('t6.integrations.resolve.worker', 't6.integrations.resolve.marker_jobs'):
            with self.subTest(module=module), self.assertRaises(ImportError):
                __import__(module)
        import t6.integrations.resolve.timelines as timelines
        self.assertFalse(hasattr(timelines, 'ScriptingTimelines') or hasattr(timelines, 'scripting_resolve'))
        self.assertTrue(all(hasattr(timelines, name) for name in ('ResolveTimeline', 'TimelineReader')))
        self.assertFalse(hasattr(timelines, 'StampFailure'))


class WorkerRoleTests(unittest.TestCase):
    def test_the_resolve_queue_has_no_worker_role(self) -> None:
        import contextlib
        import io
        import threading
        from t6.apps.worker.__main__ import main
        stop = threading.Event()
        stop.set()
        errors = io.StringIO()
        settings = {'T6_SERVER_URL': 'http://example.invalid', 'T6_WORKER_SECRET': 'secret', 'T6_WORKER_QUEUE': 'resolve', 'T6_DATABASE': '/unavailable'}
        with contextlib.redirect_stderr(errors):
            self.assertEqual(main(settings, stop=stop), 2)
        self.assertIn("no handler is registered for queue 'resolve'", errors.getvalue())


if __name__ == '__main__':
    unittest.main()
