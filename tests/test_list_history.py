"""`/history` of an ad-hoc list (spec #739, #746): the CSV by DM, through the pushed command, the worker and a fake gateway."""
import csv
import io
import json
import unittest
from email import message_from_bytes
from email.message import Message
from typing import Any, cast

import test_lists
from t6.domain.list_history_csv import csv_filename, history_csv
from t6.list_history import ListHistory
from t6.lists import Lists
from t6.worker.gateway import GatewayClient
from t6.worker.lists import ListCopies
from t6.worker.list_history import HINT, ListHistoryDMs

MAKER, OTHER, CHAT, TOPIC = test_lists.MAKER, test_lists.OTHER, test_lists.CHAT, test_lists.TOPIC


class DocumentGateway(test_lists.ListGateway):
    """Takes `/send-document` as multipart like the gateway. `blocked` holds the Telegram ids that never started Sixto."""

    def __init__(self) -> None:
        super().__init__()
        self.documents: list[dict[str, Any]] = []
        self.blocked: set[int] = set()
        self.refs: dict[str, int] = {}
        self.headers: dict[str, str] = {}

    def send(self, method: str, path: str, headers: Any, body: bytes) -> tuple[int, dict[str, Any]]:
        if method == 'GET' and path.startswith('/notify/'):
            ref = int(path.rsplit('/', 1)[1])
            document = next((d for d in self.documents if d['ref'] == ref), None)
            if document is not None:
                self.calls.append((method, path, {}))
                if document['payload']['to'] in self.blocked:
                    return 200, {'state': 'failed', 'telegram_message_id': None, 'error': 'BlockedByUserError: Forbidden: bot can\'t initiate conversation with a user'}
                return 200, {'state': 'sent', 'telegram_message_id': 2000 + ref, 'error': None}
        if path != '/send-document':
            return super().send(method, path, headers, body)
        self.headers = dict(headers)
        message = message_from_bytes(b'Content-Type: ' + headers['Content-Type'].encode() + b'\r\n\r\n' + body)
        parts = {str(part.get_param('name', header='content-disposition')): part for part in cast(list[Message], message.get_payload())}
        payload = json.loads(cast(bytes, parts['payload'].get_payload(decode=True)))
        if payload['idempotency_key'] not in self.refs:
            self.refs[payload['idempotency_key']] = 500 + len(self.refs)
            self.documents.append({'ref': self.refs[payload['idempotency_key']], 'payload': payload, 'filename': parts['document'].get_filename(),
                                   'content': parts['document'].get_payload(decode=True)})
        return 202, {'message_ref': self.refs[payload['idempotency_key']]}


class ListHistoryTests(test_lists.ListTests):
    """The setUp and helpers of `test_lists.ListTests`; `load_tests` below keeps its own tests from running twice."""

    gateway: DocumentGateway

    def prepare(self) -> int:
        self.gateway = DocumentGateway()
        client = GatewayClient(self.gateway, 'secret')
        self.worker = ListCopies(self.registry, client)
        self.dms = ListHistoryDMs(self.registry, client)
        return self.make('TLR VFX shots\n- shot a\n2. shot b\n[ ] shot c')

    def rows(self, document: dict[str, Any]) -> list[list[str]]:
        return list(csv.reader(io.StringIO(document['content'].decode('utf-8-sig'))))

    def test_history_by_reply_sends_every_row_in_order_to_the_askers_dm(self) -> None:
        copy = self.prepare()
        self.command(7, 'done', '1', reply_to=copy)
        self.command(8, 'undo', '1', reply_to=copy)
        self.command(8, 'add', 'shot d', reply_to=copy)
        self.assertEqual(self.command(8, 'history', '', reply_to=copy, key='h1').body['outcome'], 'accepted')
        self.dms.tick()
        (document,) = self.gateway.documents
        self.assertEqual(document['payload']['to'], 8)
        self.assertEqual(document['filename'], 'history-tlr-vfx-shots.csv')
        self.assertEqual(self.gateway.headers['Authorization'], 'Bearer secret')
        rows = self.rows(document)
        self.assertEqual(rows[0], ['time', 'person', 'action', 'item', 'item_text', 'source'])
        self.assertEqual([(r[1], r[2], r[3], r[4], r[5]) for r in rows[1:]], [
            (MAKER, 'make', '', '', ''), (MAKER, 'add', '1', 'shot a', 'typed'), (MAKER, 'add', '2', 'shot b', 'typed'),
            (MAKER, 'add', '3', 'shot c', 'typed'), (MAKER, 'tick', '1', 'shot a', 'typed'), (OTHER, 'untick', '1', 'shot a', 'typed'),
            (OTHER, 'add', '4', 'shot d', 'typed')])
        self.assertEqual(rows[1][0], '1970-01-01 08:16:40')  # 1000 s after the epoch, in Manila (UTC+8)

    def test_the_same_command_sends_one_file_and_reacts_once(self) -> None:
        copy = self.prepare()
        for _ in range(2):
            self.command(7, 'history', '', reply_to=copy, key='same', message=600)
            self.dms.tick()
            self.worker.tick()
        self.assertEqual(len(self.gateway.documents), 1)
        self.assertEqual(len([c for c in self.gateway.sent('/react') if c['message_id'] == 600]), 1)

    def test_a_sender_who_never_started_sixto_gets_one_hint_line_in_the_group(self) -> None:
        copy = self.prepare()
        self.gateway.blocked.add(8)
        self.command(8, 'history', '', reply_to=copy, key='h2')
        for _ in range(3):
            self.dms.tick()
        hints = [c for c in self.gateway.sent('/notify') if c['text'] == HINT]
        self.assertEqual(len(hints), 1)
        self.assertEqual((hints[0]['to'], hints[0]['topic']), (CHAT, TOPIC))
        self.assertNotIn('\n', HINT)

    def test_history_on_a_closed_list_still_sends_the_csv_with_no_reaction(self) -> None:
        copy = self.prepare()
        self.command(7, 'close', '', reply_to=copy, message=540)
        self.worker.tick()
        reacts, edits = len(self.gateway.sent('/react')), len(self.gateway.sent('/edit'))
        self.assertEqual(self.command(8, 'history', '', reply_to=copy, message=600, key='h-closed').body['outcome'], 'accepted')
        self.dms.tick()
        self.worker.tick()
        (document,) = self.gateway.documents
        self.assertEqual(document['payload']['to'], 8)
        self.assertEqual([row[2] for row in self.rows(document)[1:]][-1], 'close')
        self.assertEqual((len(self.gateway.sent('/react')), len(self.gateway.sent('/edit'))), (reacts, edits))  # the copy stays frozen

    def test_history_on_a_closed_list_still_hints_a_sender_who_never_started_sixto(self) -> None:
        copy = self.prepare()
        self.command(7, 'close', '', reply_to=copy, message=540)
        self.worker.tick()
        self.gateway.blocked.add(8)
        self.command(8, 'history', '', reply_to=copy, key='h-closed-2')
        self.dms.tick()
        self.assertEqual(len([c for c in self.gateway.sent('/notify') if c['text'] == HINT]), 1)

    def test_a_stranger_and_a_plain_message_get_the_usual_refusals(self) -> None:
        copy = self.prepare()
        self.command(test_lists.STRANGER, 'history', '', reply_to=copy)
        self.command(7, 'history', '')
        self.assertEqual(self.gateway.documents, [])
        self.assertEqual(len(self.replies()), 2)
        self.assertIn("I don't know you yet", self.replies()[0])
        self.assertIn('Reply to a list', self.replies()[1])

    def test_the_person_column_shows_contact_names_and_falls_back_to_the_id(self) -> None:
        from t6.notion.testing import FakeNotion, title
        copy = self.prepare()
        self.command(8, 'done', '1', reply_to=copy)
        notion = FakeNotion()
        notion.add_snapshot_data_source('contacts', 'contacts')
        page = notion.add_page('contacts', {'Name': title('Cyril')})['id']
        with self.registry._transaction() as db:
            db.execute("INSERT INTO bindings (system, page_id, project_id, bound_at, active) VALUES ('notion', ?, ?, 0, 1)", (page.replace('-', ''), MAKER))
            list_id = db.execute('SELECT list_id FROM list_copies').fetchone()[0]
        for source, expected in ((notion.client(), ('Cyril', OTHER)), (None, (MAKER, OTHER))):
            built = ListHistory(self.registry, source).csv(list_id)
            assert built is not None
            people = {row[1] for row in csv.reader(io.StringIO(built.content.decode('utf-8-sig')))} - {'person'}
            self.assertEqual(people, set(expected))
        # The DM worker with Notion sends the names.
        self.dms = ListHistoryDMs(self.registry, GatewayClient(self.gateway, 'secret'), notion.client())
        self.command(8, 'history', '', reply_to=copy, key='named')
        self.dms.tick()
        self.assertEqual({row[1] for row in self.rows(self.gateway.documents[-1])[1:]}, {'Cyril', OTHER})

    def test_the_csv_function_is_reusable_for_the_ledger(self) -> None:
        self.prepare()
        with self.registry._transaction() as db:
            list_id = db.execute('SELECT list_id FROM list_copies').fetchone()[0]
        built = ListHistory(self.registry).csv(list_id)
        assert built is not None
        self.assertEqual(built.filename, 'history-tlr-vfx-shots.csv')
        self.assertEqual(built.content, history_csv(Lists(self.registry).history(list_id)))
        self.assertIsNone(ListHistory(self.registry).csv('t6p_missing'))

    def test_text_a_spreadsheet_could_read_as_a_formula_is_defused_and_names_map(self) -> None:
        row = dict(action='add', actor=MAKER, at=0.0, item_number=1, item_text='=SUM(A1)', source='timeline', detail=None)
        out = list(csv.reader(io.StringIO(history_csv([row], {MAKER: 'Ana'}).decode('utf-8-sig'))))
        self.assertEqual(out[1], ['1970-01-01 08:00:00', 'Ana', 'add', '1', "'=SUM(A1)", 'timeline'])
        self.assertEqual(csv_filename('EPS', 'Ünï / cöde!'), 'history-eps-n-c-de.csv')


def load_tests(loader: unittest.TestLoader, tests: unittest.TestSuite, pattern: str | None) -> unittest.TestSuite:
    return unittest.TestSuite(ListHistoryTests(name) for name in vars(ListHistoryTests) if name.startswith('test_'))


if __name__ == '__main__':
    unittest.main()
