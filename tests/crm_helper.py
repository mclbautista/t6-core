"""Shared setup for the CRM log tests: a temporary t6 database with synthetic Persons and Projects."""
import json
import uuid
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from typing import Any

from t6.domain.studio_time import MANILA
from t6.ids import EntityKind, T6Id
from t6.persons.person import People
from t6.preview import PreviewTokens
from t6.projects.registry import Registered
from t6.projects.registry.sqlite import SqliteProjectRegistry
from t6.apps.server import Request, ServerConfig, WebhookApp
from t6.apps.server.queue import JobQueue
from t6.apps.server.verbs import VerbAPI

ADA = 't6n_' + 'a' * 32
BEN = 't6n_' + 'b' * 32
STALE = 'Changed since your last refresh'


def manila(text: str) -> float:
    return datetime.fromisoformat(text).replace(tzinfo=MANILA).timestamp()


class CrmCase(unittest.TestCase):
    """Ada (Telegram 701) and Ben (Telegram 702) are staff; today is 2026-12-01 in Manila."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.now = manila('2026-12-01T10:00')
        self.registry = SqliteProjectRegistry(self.tmp / 't6.db', clock=lambda: self.now, new_id=lambda: str(T6Id.mint(EntityKind.PROJECT)))
        with self.registry._transaction() as db:
            for person, telegram in ((ADA, 701), (BEN, 702)):
                db.execute("INSERT INTO persons VALUES (?, 'staff', '[]', '[]', ?, 0, 1)", (person, telegram))
        queue = JobQueue(str(self.tmp / 'queue'))
        self.api = VerbAPI(People(self.registry, PreviewTokens('test')), queue,
                           {'ada-secret': ADA, 'ben-secret': BEN, 'gateway-secret': 'gateway', 'reports-secret': 'reports'}, lambda _: None,
                           WebhookApp(queue, ServerConfig(), registry=self.registry))

    def allow_billing(self, person: str) -> None:
        with self.registry._transaction() as db:
            db.execute("INSERT INTO person_permissions VALUES (?, 'pipeline')", (person,))

    def project(self, page: str = 'page-1') -> str:
        result = self.registry.register(actor='setup', idempotency_key=page, notion_page_id=page)
        assert isinstance(result, Registered)
        return result.project.id

    def call(self, path: str, body: dict[str, Any], secret: str = 'ada-secret', **headers: str) -> dict[str, Any]:
        """A CRM write gets a fresh idempotency key, as `t6.client` gives it, unless the body names one."""
        if path in ('/v1/crm/log', '/v1/crm/update', '/v1/crm/done', '/v1/crm/cancel'):
            body = {'idempotency_key': uuid.uuid4().hex, **body}
        answer = self.api(Request('POST', path, {'Authorization': 'Bearer ' + secret, **headers}, json.dumps(body).encode()))
        assert answer.status == 200, (answer.status, answer.body)
        return dict(answer.body)

    def done(self, verb: str, body: dict[str, Any], secret: str = 'ada-secret') -> dict[str, Any]:
        answer = self.call('/v1/crm/' + verb, body, secret)
        assert answer['outcome'] == 'done', answer
        return dict(answer['result'])

    def versions(self, entry: str) -> list[tuple[Any, ...]]:
        with self.registry._transaction() as db:
            return db.execute('SELECT revision, actor, at, source, note, done, cancelled FROM crm_log_versions WHERE entry_id = ? ORDER BY revision', (entry,)).fetchall()
