"""The Google address a Person signs in to the CRM web app with (#1017): `person set-google` and `person get`, over HTTP."""
import io
import json
import logging
import os
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest.mock import patch

from t6.apps.cli import main
from t6.apps.server import Request
from t6.apps.server.ai_agents import AIAgent
from t6.apps.server.queue import JobQueue
from t6.apps.server.verbs import VerbAPI
from t6.client import Client
from t6.integrations.notion.testing import FakeNotion, title
from t6.persons.person import People
from t6.preview import PreviewTokens
from t6.privacy import Person, Registry
from t6.projects.registry.sqlite import SqliteProjectRegistry

OWNER, OPERATOR, ADA, BEN, GONE = ('t6n_' + c * 32 for c in '12abc')
ADDRESS = 'ada.lead@example.com'
OTHER = 'ada.desk@example.com'


class SetGoogleTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / 't6.db'
        self.registry = SqliteProjectRegistry(self.db)
        with self.registry._transaction() as db:
            for person, active in ((OWNER, 1), (OPERATOR, 1), (ADA, 1), (BEN, 1), (GONE, 0)):
                db.execute("INSERT INTO persons VALUES (?, 'staff', '[]', '[]', NULL, 0, ?)", (person, active))
            db.execute("INSERT INTO person_permissions VALUES (?, 'admin')", (OWNER,))
            db.execute("INSERT INTO person_permissions VALUES (?, 'operator')", (OPERATOR,))
        self.notion = FakeNotion()
        self.notion.add_snapshot_data_source('contacts', 'contacts')
        self.page = self.notion.add_page('contacts', {'Name': title('Ada Lead')})['id']
        with self.registry._transaction() as db:
            db.execute("INSERT INTO bindings (system, page_id, project_id, bound_at, active) VALUES ('notion', ?, ?, 'now', 1)",
                       (self.page.replace('-', ''), ADA))
        self.api = VerbAPI(People(self.registry, PreviewTokens('key')), JobQueue(tmp.name + '/queue'),
                           {'owner': OWNER, 'operator': OPERATOR, 'ada': ADA}, lambda _: self.notion.client(),
                           privacy_registry=Registry(people=[Person(name='Client Corp')]),
                           data_sources={'contacts': 'contacts'},
                           ai_agents={'agent': AIAgent(OWNER, 'helper', real_names=True), 'masked-agent': AIAgent(OWNER, 'masked')})
        env = patch.dict(os.environ, {'T6_NOTION_TOKEN': 'fake', 'T6_PREVIEW_SIGNING_KEY': 'key'})
        env.start()
        self.addCleanup(env.stop)

    def post(self, path: str, body: dict[str, Any], secret: str = 'owner') -> dict[str, Any]:
        answer = self.api(Request('POST', path, {'Authorization': 'Bearer ' + secret}, json.dumps(body).encode()))
        self.assertEqual(answer.status, 200, answer.body)
        return dict(answer.body)

    def preview(self, person: str, secret: str = 'owner', **body: Any) -> dict[str, Any]:
        return self.post('/v1/person/set-google', {'person_id': person, **body}, secret)

    def confirm(self, preview: dict[str, Any], **body: Any) -> dict[str, Any]:
        self.assertEqual(preview['outcome'], 'preview', preview)
        return self.post('/v1/person/set-google', {'person_id': preview['plan']['person_id'], 'confirm': preview['token'],
                                                   'idempotency_key': preview['plan']['idempotency_key'], **body})

    def set(self, person: str, address: str) -> dict[str, Any]:
        done = self.confirm(self.preview(person, email=address), email=address)
        self.assertEqual(done['outcome'], 'done', done)
        return done

    def remove(self, person: str) -> dict[str, Any]:
        done = self.confirm(self.preview(person, remove=True), remove=True)
        self.assertEqual(done['outcome'], 'done', done)
        return done

    def shown(self, person: str = ADA, secret: str = 'owner') -> dict[str, Any]:
        answer = self.post('/v1/person/get', {'person_id': person}, secret)
        self.assertEqual(answer['outcome'], 'done', answer)
        return dict(answer['result']['person'])

    def stored(self) -> list[tuple[Any, ...]]:
        with self.registry._transaction() as db:
            return db.execute('SELECT person_id, email, account_id FROM person_google ORDER BY person_id').fetchall()

    def sign_in(self, person: str, account: str) -> None:
        """What the first sign-in (#1018) will store."""
        with self.registry._transaction() as db:
            db.execute('UPDATE person_google SET account_id = ? WHERE person_id = ?', (account, person))

    def history(self) -> list[tuple[Any, ...]]:
        with self.registry._transaction() as db:
            return db.execute("SELECT actor, before, after FROM audit WHERE action = 'person_set_google' AND project_id = ? ORDER BY id", (ADA,)).fetchall()

    def test_set_change_and_remove_each_preview_first(self) -> None:
        steps: tuple[tuple[dict[str, Any], str | None, str | None], ...] = (
            ({'email': ADDRESS}, None, ADDRESS), ({'email': OTHER}, ADDRESS, OTHER), ({'remove': True}, OTHER, None))
        for body, before, after in steps:
            stored = self.stored()
            preview = self.preview(ADA, **body)
            self.assertEqual(preview['outcome'], 'preview', preview)
            self.assertEqual((preview['plan']['person_id'], preview['plan']['previous_email'], preview['plan']['email']), (ADA, before, after))
            self.assertEqual(self.stored(), stored)  # nothing is saved until the confirm
            self.assertEqual(self.confirm(preview, **body)['outcome'], 'done')
            self.assertEqual(self.shown().get('google_email'), after)
        self.assertEqual(self.stored(), [])

    def test_another_persons_address_is_refused_in_any_letter_case(self) -> None:
        self.set(ADA, 'Ada.Lead@Example.com')
        for address in (ADDRESS, 'ADA.LEAD@EXAMPLE.COM'):
            refused = self.preview(BEN, email=address)
            self.assertEqual((refused['outcome'], refused['rule']), ('refused', 'google_email'))
            self.assertIn(ADA, refused['reason'])
            self.assertNotIn('example', refused['reason'].lower())
        self.assertEqual(self.stored(), [(ADA, ADDRESS, None)])

    def test_an_address_taken_after_the_preview_is_refused_at_the_confirm(self) -> None:
        late = self.preview(BEN, email=ADDRESS)
        self.set(ADA, ADDRESS)
        self.assertEqual(self.confirm(late, email=ADDRESS)['rule'], 'google_email')
        self.assertEqual(self.stored(), [(ADA, ADDRESS, None)])

    def test_text_that_is_not_an_address_and_an_inactive_person_are_refused(self) -> None:
        for text in ('', 'ada', 'ada@', '@example.com', 'ada@example', 'a da@example.com', 'ada@example.com, ben@example.com', 'Ada <ada@example.com>'):
            self.assertEqual(self.preview(ADA, email=text).get('rule'), 'email', text)
        self.assertEqual(self.preview(GONE, email=ADDRESS)['rule'], 'person')
        self.assertEqual(self.preview('t6n_' + 'f' * 32, email=ADDRESS)['rule'], 'person')
        both: tuple[dict[str, Any], ...] = ({}, {'email': ADDRESS, 'remove': True})
        for body in both:
            self.assertEqual(self.preview(ADA, **body)['rule'], 'input', body)
        self.assertEqual(self.stored(), [])

    def test_an_address_can_be_removed_from_a_person_who_became_inactive(self) -> None:
        self.set(ADA, ADDRESS)
        with self.registry._transaction() as db:
            db.execute('UPDATE persons SET active = 0 WHERE id = ?', (ADA,))
        self.remove(ADA)
        self.assertEqual(self.stored(), [])

    def test_callers_without_admin_and_every_ai_agent_are_refused(self) -> None:
        for secret, rule in (('operator', 'permission'), ('ada', 'permission'), ('agent', 'ai_agent_never'), ('masked-agent', 'ai_agent_masked')):
            refused = self.preview(ADA, secret, email=ADDRESS)
            self.assertEqual((refused['outcome'], refused.get('rule')), ('refused', rule), secret)
        self.assertEqual(self.stored(), [])

    def test_changing_or_removing_the_address_clears_the_google_account_id(self) -> None:
        self.set(ADA, ADDRESS)
        self.sign_in(ADA, 'account-1')
        self.set(ADA, OTHER)
        self.assertEqual(self.stored(), [(ADA, OTHER, None)])
        self.sign_in(ADA, 'account-1')
        self.remove(ADA)
        self.assertEqual(self.stored(), [])
        self.set(ADA, OTHER)
        self.assertEqual(self.stored(), [(ADA, OTHER, None)])

    def test_setting_the_same_address_again_changes_nothing(self) -> None:
        self.set(ADA, ADDRESS)
        self.sign_in(ADA, 'account-1')
        self.set(ADA, ADDRESS.upper())
        self.assertEqual(self.stored(), [(ADA, ADDRESS, 'account-1')])
        self.assertEqual(len(self.history()), 1)

    def test_history_says_who_changed_the_address_and_not_what_it_is(self) -> None:
        self.set(ADA, ADDRESS)
        self.set(ADA, OTHER)
        self.remove(ADA)
        history = self.history()
        self.assertEqual([row[0] for row in history], [OWNER] * 3)
        self.assertNotIn('example', str(history))

    def test_person_get_leaves_the_address_out_without_admin(self) -> None:
        self.set(ADA, ADDRESS)
        self.assertEqual(self.shown()['google_email'], ADDRESS)
        self.assertEqual(self.shown(secret='agent')['google_email'], ADDRESS)
        for secret in ('operator', 'ada', 'masked-agent'):
            self.assertNotIn('google_email', self.shown(secret=secret), secret)

    def test_editing_the_contact_email_changes_nothing(self) -> None:
        self.set(ADA, ADDRESS)
        self.sign_in(ADA, 'account-1')
        with self.notion.client() as client:
            client.update_page(self.page, {'properties': {'Email': {'email': 'other@example.com'}}})
        self.assertEqual(self.shown()['google_email'], ADDRESS)
        self.assertEqual(self.stored(), [(ADA, ADDRESS, 'account-1')])

    def test_no_address_is_in_a_log_line(self) -> None:
        output = io.StringIO()
        handler = logging.StreamHandler(output)
        root = logging.getLogger()
        level = root.level
        root.addHandler(handler)
        self.api.request_log = lambda line: print(line, file=output)
        root.setLevel(logging.DEBUG)
        self.addCleanup(root.setLevel, level)
        self.addCleanup(root.removeHandler, handler)
        with redirect_stdout(output), redirect_stderr(output):
            self.set(ADA, ADDRESS)
            self.preview(BEN, email=ADDRESS)
            self.preview(ADA, 'operator', email=OTHER)
            self.api(Request('POST', '/v1/person/set-google', {'Authorization': 'Bearer owner'},
                             json.dumps({'email': OTHER}).encode()))  # no person_id: a validation error
            self.shown()
            self.remove(ADA)
        self.assertIn('verb=person.set-google', output.getvalue())  # the request log was on
        self.assertNotIn('example.com', output.getvalue().lower())

    def test_the_command_line_takes_the_person_and_an_address_or_remove(self) -> None:
        def call(_client: Any, noun: str, verb: str, inputs: Any) -> Any:
            from pydantic import TypeAdapter
            from t6.verbs import Outcome
            return TypeAdapter(Outcome).validate_python(self.post(f'/v1/{noun}/{verb}', inputs.model_dump(mode='json')))

        def run(*argv: str) -> dict[str, Any]:
            output = io.StringIO()
            with redirect_stdout(output):
                main(argv)
            return dict(json.loads(output.getvalue()))

        with patch.object(Client, 'call', call):
            for flags in (('--email', ADDRESS), ('--remove',)):
                preview = run('person', 'set-google', ADA, *flags)
                self.assertEqual(preview['outcome'], 'preview', preview)
                done = run('person', 'set-google', ADA, *flags, '--idempotency-key', preview['plan']['idempotency_key'], '--confirm', preview['token'])
                self.assertEqual(done['outcome'], 'done', done)
                self.assertEqual(self.shown().get('google_email'), flags[1] if len(flags) > 1 else None)


if __name__ == '__main__':
    unittest.main()
