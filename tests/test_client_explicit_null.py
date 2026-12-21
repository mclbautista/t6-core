"""A field whose null has meaning can be sent as null; every other payload is unchanged (#852, spec t6-drives#69)."""
import json
import threading
import unittest
from datetime import date
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

from pydantic import BaseModel, ValidationError

from test_drive_reload import DriveReloadFixture, HEADER
from t6.client import Client
from t6.apps.server.http import make_server
from t6.apps.server.verbs import VerbAPI
from t6.verbs import VERBS, Done, MovementCorrectInput
from t6.apps.worker.internal_queue import InternalJobQueue
from http_helper import start_test_server


class Recorder(unittest.TestCase):
    def sent(self, inputs: BaseModel, noun: str = 'movement', verb: str = 'correct') -> dict[str, Any]:
        bodies: list[bytes] = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                bodies.append(self.rfile.read(int(self.headers.get('Content-Length', 0))))
                body = json.dumps({'outcome': 'refused', 'rule': 'fake', 'reason': 'fake'}).encode()
                self.send_response(200)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args: object) -> None:
                pass

        server = HTTPServer(('127.0.0.1', 0), Handler)
        start_test_server(server)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        Client(f'http://127.0.0.1:{server.server_port}', 'secret').call(noun, verb, inputs)
        return dict(json.loads(bodies[0]))


class PayloadTests(Recorder):
    def test_an_explicit_null_project_is_sent_as_null(self) -> None:
        body = self.sent(MovementCorrectInput(movement='m1', project=None, idempotency_key='k'))
        self.assertEqual(body, {'movement': 'm1', 'project': None, 'idempotency_key': 'k'})

    def test_an_unset_project_is_omitted(self) -> None:
        body = self.sent(MovementCorrectInput(movement='m1', place='BOX', idempotency_key='k'))
        self.assertEqual(body, {'movement': 'm1', 'place': 'BOX', 'idempotency_key': 'k'})

    def test_a_set_project_is_sent_as_given(self) -> None:
        body = self.sent(MovementCorrectInput(movement='m1', project='Synthetic', idempotency_key='k'))
        self.assertEqual(body['project'], 'Synthetic')

    def test_no_payload_carries_a_null_except_a_declared_null_field(self) -> None:
        """Callers (the CLI, MCP) build models with every field set, None included; none of those nulls may reach the wire."""
        bodies: list[bytes] = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                bodies.append(self.rfile.read(int(self.headers.get('Content-Length', 0))))
                body = json.dumps({'outcome': 'refused', 'rule': 'fake', 'reason': 'fake'}).encode()
                self.send_response(200)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args: object) -> None:
                pass

        server = HTTPServer(('127.0.0.1', 0), Handler)
        thread = start_test_server(server)
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        client = Client(f'http://127.0.0.1:{server.server_port}', 'secret')

        checked = 0
        for entry in VERBS:
            model = entry.input_model
            values = {name: None for name in model.model_fields}
            try:
                inputs = model.model_validate(values)
            except ValidationError:
                continue  # needs real values; covered by the unset-field test
            checked += 1
            client.call(entry.noun, entry.verb, inputs)
            body = dict(json.loads(bodies[-1]))
            declared = set(getattr(model, 'null_fields', ()))
            self.assertEqual({k for k, v in body.items() if v is None} - declared, set(), (entry.noun, entry.verb))
        self.assertGreater(checked, 5)

    def test_the_cli_does_not_clear_a_project_it_was_not_asked_to(self) -> None:
        import argparse
        from unittest.mock import patch
        from t6 import verbs
        entry = next(v for v in VERBS if (v.noun, v.verb) == ('movement', 'correct'))
        seen: list[BaseModel] = []

        class Recording(Client):
            def call(self, noun: str, verb: str, inputs: BaseModel) -> verbs.Refused:
                seen.append(inputs)
                return verbs.Refused(rule='fake', reason='fake')
        args = argparse.Namespace(registered_verb=entry, **{**{name: None for name in entry.input_model.model_fields},
                                                            'movement': 'm1', 'place': 'BOX'})
        with patch('t6.client.Client', Recording):
            verbs.run(args, lambda *a, **k: None)
        self.assertEqual(seen[0].model_dump(exclude_unset=True, exclude_none=True), {'movement': 'm1', 'place': 'BOX'})
        self.assertNotIn('project', seen[0].model_fields_set)


class ClearProjectEndToEnd(DriveReloadFixture):
    movement = ''

    def load_tracker(self, rows: list[list[Any]]) -> None:
        from openpyxl import Workbook
        path = self.folder / 'tracker.xlsx'
        book = Workbook()
        book.remove(book.active)  # type: ignore[arg-type]
        book.create_sheet('SYNTHETIC MONTH').append(
            ['DATE', 'PROJECT NAME', 'LABEL', 'HD DESCRIPTION', 'IN/OUT', 'RECEIVED BY', 'REMARKS'])
        for row in rows:
            book['SYNTHETIC MONTH'].append(row)
        book.save(path)
        book.close()
        values = {'workbook': str(self.path), 'tracker': str(path), 'idempotency_key': 'movement-reload'}
        preview = self.call('reload', **values)
        self.call('reload', **values, confirm=preview.token)

    def setUp(self) -> None:
        super().setUp()
        with self.registry._transaction() as db:
            db.execute("INSERT INTO persons VALUES ('t6n_synthetickeeper', 'staff', '[]', '[]', 900010, 0, 1)")
            db.execute("INSERT INTO person_permissions VALUES ('t6n_synthetickeeper', 'drives')")
        api = VerbAPI(self.people, InternalJobQueue(self.registry), {'synthetic-keeper': 't6n_synthetickeeper'},
                      lambda _: None, notion_source=self.notion_source)
        self.server = make_server(('127.0.0.1', 0), api)
        thread = start_test_server(self.server)
        self.addCleanup(self.server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)
        self.client = Client(f'http://127.0.0.1:{self.server.server_port}', 'synthetic-keeper')

    def project_of(self, movement: str) -> Any:
        return next(m for m in self.call_list() if m['id'] == movement)['project']

    def call_list(self) -> list[dict[str, Any]]:
        from t6.verbs import MovementListInput
        outcome = self.client.movement_list(MovementListInput())
        assert isinstance(outcome, Done), outcome
        return list(outcome.result['movements'])

    def correct(self, key: str, **changes: Any) -> Done:
        from t6.verbs import Preview
        inputs = MovementCorrectInput(movement=self.movement, idempotency_key=key, **changes)
        preview = self.client.movement_correct(inputs)
        assert isinstance(preview, Preview), preview
        done = self.client.movement_correct(inputs.model_copy(update={'confirm': preview.token}))
        assert isinstance(done, Done), done
        self.movement = done.result['movement']['id']  # a correction is a new entry that replaces the last
        return done

    def test_project_none_clears_the_project_through_the_client(self) -> None:
        self.workbook({'SYNTHETIC PROJECT': [HEADER, ['Synthetic first', 'SAMPLE-FIRST']]})
        self.load_tracker([[date(2026, 4, 1), 'SYNTHETIC PROJECT', 'Synthetic first', None, 'OUT', 'Synthetic borrower']])
        self.movement = self.call_list()[0]['id']
        self.correct('set-project', project='SYNTHETIC TEXT PROJECT')
        self.assertEqual(self.project_of(self.movement)['text'], 'SYNTHETIC TEXT PROJECT')
        self.correct('other-field', place='BOX')  # an unset project leaves it alone
        self.assertEqual(self.project_of(self.movement)['text'], 'SYNTHETIC TEXT PROJECT')
        self.correct('clear-project', project=None)
        self.assertIsNone(self.project_of(self.movement))


if __name__ == '__main__':
    unittest.main()
