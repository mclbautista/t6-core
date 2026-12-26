"""The Notion ledger of a closed ad-hoc list (spec #739, #745), driven from outside: the close command, the internal job and a fake Notion."""
import json
import unittest
import uuid
from datetime import datetime
from typing import Any

import test_lists
from t6.domain.studio_time import MANILA
from t6.deliverables.lists.history import ListHistory
from t6.deliverables.lists.lists import Lists
from t6.integrations.notion.testing import FakeNotion, title
from t6.apps.worker.client import WorkerJob
from t6.apps.worker.gateway import GatewayClient
from t6.apps.worker.internal_queue import InternalJobQueue, InternalQueueClient
from t6.apps.worker.list_ledger import KIND, ListLedger
from t6.apps.worker.lists import ListCopies
from t6.apps.worker.runner import Worker

MAKER, OTHER, CHAT, TOPIC = test_lists.MAKER, test_lists.OTHER, test_lists.CHAT, test_lists.TOPIC


def epoch(day: int, hour: int = 10) -> float:
    return datetime(2026, 11, day, hour, tzinfo=MANILA).timestamp()


def text_of(block: dict[str, Any]) -> str:
    return ''.join(part['text']['content'] for part in block[block['type']]['rich_text'])


class LedgerTests(test_lists.ListCase):
    """The setUp and helpers of `test_lists.ListCase`."""

    def setUp(self) -> None:
        super().setUp()
        self.notion = FakeNotion()
        self.notion.add_snapshot_data_source('contacts', 'contacts')
        self.notion.add_data_source('pages')
        self.people = {MAKER: self.notion.add_page('contacts', {'Name': title('Cyril')})['id'], OTHER: self.notion.add_page('contacts', {'Name': title('Wynn')})['id']}
        self.deliverable_page = self.notion.add_page('pages', {}, str(uuid.uuid4()))['id']
        self.project_page = self.notion.add_page('pages', {}, str(uuid.uuid4()))['id']
        for entity, page in (('t6v_trailer', self.deliverable_page), ('p1', self.project_page), (MAKER, self.people[MAKER]), (OTHER, self.people[OTHER])):
            self.bind(entity, page)
        self.now = epoch(24)
        self.registry._clock = lambda: self.now
        self.jobs = InternalJobQueue(self.registry, clock=lambda: self.now)
        self.ledger = ListLedger(self.registry, self.notion.client())
        self.worker = ListCopies(self.registry, GatewayClient(self.gateway, 'secret'))
        self.runner = Worker(InternalQueueClient(self.jobs), 'main', {KIND: self.ledger.handle})

    def bind(self, entity: str, page: str) -> None:
        with self.registry._transaction() as db:
            db.execute("INSERT INTO bindings (system, page_id, project_id, bound_at, active) VALUES ('notion', ?, ?, 0, 1)", (page.replace('-', ''), entity))

    def close_list(self, text: str = 'TLR VFX shots\n- shot a\n2. shot b\n[ ] shot c', *, ticks: str = '1 3') -> str:
        """Make a list as MAKER, let OTHER tick `ticks` on 25 Nov, and close it as MAKER on 27 Nov. Returns the list id."""
        copy = self.make(text)
        with self.registry._transaction() as db:
            list_id = str(db.execute("SELECT id FROM packages WHERE kind = 'list' ORDER BY rowid DESC LIMIT 1").fetchone()[0])
        self.now = epoch(25)
        if ticks:
            self.assertEqual(self.command(8, 'done', ticks, reply_to=copy).body['outcome'], 'accepted')
        self.now = epoch(27)
        self.assertEqual(self.command(7, 'close', '', reply_to=copy).body['outcome'], 'accepted')
        return list_id

    def run_job(self, advance: float = 0.0) -> bool:
        self.now += advance
        return self.runner.run_once()

    def originals(self, page: str | None = None) -> list[dict[str, Any]]:
        return [block for block in self.notion.block_children(page or self.deliverable_page) if block['type'] == 'synced_block']

    def content(self, original: dict[str, Any]) -> list[dict[str, Any]]:
        return self.notion.block_children(original['id'])

    def job_state(self) -> list[tuple[str, str]]:
        with self.registry._transaction() as db:
            return db.execute('SELECT kind, state FROM internal_jobs ORDER BY id').fetchall()

    # What closing does

    def test_closing_queues_one_job_and_writes_nothing_while_the_list_is_open(self) -> None:
        copy = self.make()
        self.assertEqual(self.job_state(), [])
        self.command(8, 'close', '', reply_to=copy)  # not the owner: refused
        self.assertEqual(self.job_state(), [])
        self.assertEqual(self.command(7, 'close', '', reply_to=copy).body['outcome'], 'accepted')
        self.assertEqual(self.job_state(), [(KIND, 'queued')])
        self.command(7, 'close', '', reply_to=copy, key='again')  # a closed list takes no more commands
        self.assertEqual(len(self.job_state()), 1)
        self.assertEqual(self.notion.requests, [])

    def test_the_job_for_a_list_that_is_not_closed_is_refused_and_writes_nothing(self) -> None:
        self.make()
        with self.registry._transaction() as db:
            list_id = str(db.execute("SELECT id FROM packages WHERE kind = 'list'").fetchone()[0])
            self.jobs.submit('main', KIND, list_id, {'list_id': list_id}, db=db)
        self.assertTrue(self.run_job())
        self.assertEqual(self.job_state(), [(KIND, 'failed')])
        self.assertEqual(self.notion.requests, [])

    # What the ledger holds

    def test_the_original_holds_the_header_the_items_and_the_history_csv(self) -> None:
        list_id = self.close_list()
        self.assertTrue(self.run_job())
        self.assertEqual(self.job_state(), [(KIND, 'done')])
        (original,) = self.originals()
        self.assertIsNone(original['synced_block']['synced_from'])
        header, *items, attached = self.content(original)
        self.assertEqual(text_of(header).split('\n'), [
            'VFX shots', 'Deliverable: TLR · Owner: Cyril', 'Opened 24 Nov 2026 · Closed 27 Nov 2026 by Cyril',
            '2 of 3 done · closed early', f'T6 list {list_id}'])
        self.assertTrue(header['paragraph']['rich_text'][0]['annotations']['bold'])
        self.assertEqual([(text_of(item), item['to_do']['checked']) for item in items],
                         [('shot a · Wynn, 25 Nov', True), ('shot b', False), ('shot c · Wynn, 25 Nov', True)])
        self.assertEqual((attached['type'], attached['file']['name']), ('file', 'history-tlr-vfx-shots.csv'))
        self.assertEqual(self.notion.file_content(attached), ListHistory(self.registry, self.notion.client()).csv(list_id).content)  # type: ignore[union-attr]
        self.assertEqual(self.notion.file_upload_count(), 1)

    def test_a_list_closed_with_every_item_ticked_is_not_closed_early_and_a_dropped_item_is_left_out(self) -> None:
        copy = self.make('TLR VFX shots\n- shot a\n- shot b\n- timeline shot')
        with self.registry._transaction() as db:
            db.execute("UPDATE list_items SET timecode = '01:00:05:12' WHERE number = 3")
        self.command(7, 'drop', '2', reply_to=copy)
        self.command(8, 'done', '1 3', reply_to=copy)
        self.command(7, 'close', '', reply_to=copy)
        self.assertTrue(self.run_job())
        (original,) = self.originals()
        header, *items, _ = self.content(original)
        self.assertEqual(text_of(header).split('\n')[3], '2 of 2 done')
        self.assertEqual([text_of(item) for item in items], ['shot a · Wynn, 24 Nov', 'timeline shot · Wynn, 24 Nov · 01:00:05:12'])

    def test_an_imported_timeline_item_shows_its_timecode_once(self) -> None:
        self.stamped()
        copy = self.make('TLR VFX shots\n- shot a')
        self.attach(self.reader(), copy)
        self.command(7, 'close', '', reply_to=copy)
        self.assertTrue(self.run_job())
        (original,) = self.originals()
        _, *items, _ = self.content(original)
        self.assertEqual([text_of(item) for item in items], ['shot a', '01:00:02:00 · Fix flicker', '01:00:05:00 · Roto edge', '01:00:10:00 · Fix flicker'])

    def test_a_list_made_by_copy_says_in_its_ledger_which_list_it_continues(self) -> None:
        copy = self.make('TLR VFX shots\n- shot a\n- shot b')
        self.command(7, 'done', '1', reply_to=copy)
        self.now = epoch(27)
        self.command(7, 'close', '', reply_to=copy)
        self.assertTrue(self.run_job())
        self.now = epoch(28)
        self.command(7, 'copy', '', reply_to=copy, key='copy-ledger')
        self.worker.tick()
        with self.registry._transaction() as db:
            new = str(db.execute("SELECT id FROM packages WHERE kind = 'list' ORDER BY rowid DESC LIMIT 1").fetchone()[0])
            new_copy = int(db.execute('SELECT message_id FROM list_copies WHERE list_id = ?', (new,)).fetchone()[0])
        self.assertIn('<i>Continues VFX shots, closed 27 Nov</i>', self.gateway.sent('/notify')[-1]['text'])
        self.now = epoch(29)
        self.command(7, 'close', '', reply_to=new_copy, key='close-new')
        self.assertTrue(self.run_job())
        originals = self.originals()
        header = text_of(self.content(originals[1])[0]).split('\n')
        self.assertEqual(header[3], 'Continues VFX shots, closed 27 Nov 2026')
        self.assertEqual(header[-1], f'T6 list {new}')

    def test_the_copy_on_the_project_page_sits_under_a_lists_heading_and_shows_the_original(self) -> None:
        self.close_list()
        self.assertTrue(self.run_job())
        (original,) = self.originals()
        (heading,) = self.notion.block_children(self.project_page)
        self.assertEqual((heading['type'], text_of(heading), heading['heading_2']['is_toggleable']), ('heading_2', 'Lists', True))
        (copy,) = self.notion.block_children(heading['id'])
        self.assertEqual(copy['synced_block']['synced_from'], {'type': 'block_id', 'block_id': original['id']})
        self.assertEqual(self.notion.block_children(copy['id']), self.content(original))

    def test_a_second_list_goes_under_the_same_heading_and_an_existing_heading_is_reused(self) -> None:
        self.notion.add_page('pages', {}, 'unused')  # the page store holds other pages too
        self.close_list()
        self.close_list('TLR second\n- one', ticks='1')
        self.assertTrue(self.run_job())
        self.assertTrue(self.run_job())
        self.assertEqual(len(self.originals()), 2)
        (heading,) = self.notion.block_children(self.project_page)
        self.assertEqual(len(self.notion.block_children(heading['id'])), 2)

    def test_a_lists_heading_that_is_not_a_toggle_gets_the_copy_at_the_end_of_the_page(self) -> None:
        self.notion.client().append_block_children(self.project_page, [
            {'type': 'heading_2', 'heading_2': {'rich_text': [{'type': 'text', 'text': {'content': 'Lists'}}]}},
            {'type': 'paragraph', 'paragraph': {'rich_text': [{'type': 'text', 'text': {'content': 'notes'}}]}}])
        self.close_list()
        self.assertTrue(self.run_job())
        self.assertEqual([block['type'] for block in self.notion.block_children(self.project_page)], ['heading_2', 'paragraph', 'synced_block'])

    def test_a_list_over_100_items_is_written_in_requests_of_at_most_100(self) -> None:
        self.close_list('TLR big list\n' + '\n'.join(f'- shot {number}' for number in range(1, 231)), ticks='1-5')
        self.assertTrue(self.run_job())
        (original,) = self.originals()
        header, *items, attached = self.content(original)
        self.assertEqual((len(items), attached['type']), (230, 'file'))
        self.assertEqual(text_of(items[229]), 'shot 230')
        appends = [len(json.loads(request.content)['children']) for request in self.notion.requests
                   if request.method == 'PATCH' and request.url.path == f'/v1/blocks/{original["id"]}/children']
        self.assertEqual(appends, [100, 100, 30, 1])
        self.assertEqual(max(len(json.loads(request.content)['children']) for request in self.notion.requests if request.method == 'PATCH'), 100)

    def test_item_text_longer_than_a_rich_text_part_is_split_not_refused(self) -> None:
        self.close_list('TLR long\n- ' + 'x' * 4500, ticks='')
        self.assertTrue(self.run_job())
        (original,) = self.originals()
        self.assertEqual(text_of(self.content(original)[1]), 'x' * 4500)

    # Retries

    def test_a_credential_typed_into_an_item_is_not_written_to_notion(self) -> None:
        self.close_list('TLR secrets\n- password: hunter2hunter2', ticks='')
        self.assertTrue(self.run_job())
        (original,) = self.originals()
        *_, attached = self.content(original)
        self.assertNotIn(b'hunter2hunter2', self.notion.file_content(attached))
        self.assertNotIn('hunter2hunter2', text_of(self.content(original)[1]))

    def test_a_missing_notion_page_fails_the_job_for_a_retry_and_the_list_stays_closed(self) -> None:
        with self.registry._transaction() as db:
            db.execute("DELETE FROM bindings WHERE project_id = 't6v_trailer'")
        list_id = self.close_list()
        self.assertTrue(self.run_job())
        self.assertEqual(self.job_state(), [(KIND, 'queued')])
        self.assertEqual(self.notion.requests, [])
        self.bind('t6v_trailer', self.deliverable_page)
        self.assertFalse(self.run_job())  # not due yet
        self.assertTrue(self.run_job(60))
        self.assertEqual(self.job_state(), [(KIND, 'done')])
        self.assertEqual(Lists(self.registry).ledger(list_id).closed_by, MAKER)  # type: ignore[union-attr]

    def sweep(self, inject: str) -> None:
        """Make Notion fail at each request of the job in turn; every time, the retries finish a ledger with one original and one copy."""
        retried = 0
        for after in range(0, 16):
            with self.subTest(inject=inject, after=after):
                list_id = self.close_list(f'TLR sweep {inject} {after}\n- a\n- b', ticks='1')
                self.assertEqual(len(self.jobs.find(KIND, states=['queued'])), 1)
                before = len(self.originals())
                if inject == 'error':
                    self.notion.fail_next(500, after=after)
                else:
                    self.notion.lose_response_next(after=after)
                attempts = 0
                while not self.jobs.find(KIND, states=['done'], payload={'list_id': list_id}):
                    attempts += 1
                    self.assertLess(attempts, 4)
                    self.assertTrue(self.run_job(3600))
                retried += attempts > 1
                self.assertEqual(Lists(self.registry).view(list_id)[0].closed, True)  # type: ignore[index]
                mine = [block for block in self.originals() if list_id in text_of(self.content(block)[0])]
                self.assertEqual((len(mine), len(self.originals()) - before), (1, 1))
                header, first, second, attached = self.content(mine[0])
                self.assertEqual([text_of(first), text_of(second)], ['a · Wynn, 25 Nov', 'b'])
                self.assertEqual(attached['type'], 'file')
                (heading,) = self.notion.block_children(self.project_page)
                copies = [block for block in self.notion.block_children(heading['id']) if block['synced_block']['synced_from']['block_id'] == mine[0]['id']]
                self.assertEqual(len(copies), 1)
        self.assertGreaterEqual(retried, 10)  # the failure really landed inside the job for most points

    def test_a_failed_write_at_any_request_is_finished_by_the_retry_without_a_second_original(self) -> None:
        self.sweep('error')

    def test_a_write_whose_answer_was_lost_is_found_again_by_the_retry(self) -> None:
        self.sweep('lost')

    def test_running_the_job_twice_changes_nothing_the_second_time(self) -> None:
        list_id = self.close_list()
        self.assertTrue(self.run_job())
        (original,) = self.originals()
        blocks, uploads = len(self.content(original)), self.notion.file_upload_count()
        with self.registry._transaction() as db:  # the dedupe key keeps a second submit from queueing another job
            self.assertFalse(self.jobs.submit('main', KIND, list_id, {'list_id': list_id}, db=db).created)
        job = self.jobs.find(KIND)[0]
        result = self.ledger.handle(WorkerJob(job.job_id, 'main', KIND, list_id, {'list_id': list_id}, 'token', 2))
        self.assertEqual((result['appended'], result['created_original'], result['created_copy']), (0, False, False))  # type: ignore[call-overload,index]
        self.assertEqual((len(self.originals()), len(self.content(original)), self.notion.file_upload_count()), (1, blocks, uploads))
        (heading,) = self.notion.block_children(self.project_page)
        self.assertEqual(len(self.notion.block_children(heading['id'])), 1)


class UploadTests(unittest.TestCase):
    def test_a_file_is_uploaded_in_two_calls_and_the_fake_checks_the_block_that_uses_it(self) -> None:
        fake = FakeNotion()
        fake.add_data_source('pages')
        page = fake.add_page('pages', {})['id']
        with fake.client() as client:
            upload = client.upload_file('a.csv', b'one,two\n', 'text/csv')
            self.assertEqual(upload['status'], 'uploaded')
            with self.assertRaises(Exception):  # an upload nobody sent is not a file
                client.append_block_children(page, [{'type': 'file', 'file': {'type': 'file_upload', 'file_upload': {'id': str(uuid.uuid4())}}}])
            (block,) = client.append_block_children(page, [{'type': 'file', 'file': {'type': 'file_upload', 'file_upload': {'id': upload['id']}, 'name': 'a.csv'}}])
        self.assertEqual(fake.file_content(block), b'one,two\n')
        self.assertEqual([(request.method, request.url.path) for request in fake.requests][:2], [('POST', '/v1/file_uploads'), ('POST', f'/v1/file_uploads/{upload["id"]}/send')])
        self.assertTrue(fake.requests[1].headers['content-type'].startswith('multipart/form-data; boundary='))


def load_tests(loader: unittest.TestLoader, tests: unittest.TestSuite, pattern: str | None) -> unittest.TestSuite:
    suite = unittest.TestSuite(LedgerTests(name) for name in vars(LedgerTests) if name.startswith('test_'))
    suite.addTests(loader.loadTestsFromTestCase(UploadTests))
    return suite


if __name__ == '__main__':
    unittest.main()
