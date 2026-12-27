"""Sync, Import and Refresh of the CRM Sheet's Log tab (t6-core #925): the signed webhook, then the main worker's job, on a fake tab."""
import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

from crm_helper import ADA, STALE, CrmCase
from t6.studios.entries import database_log
from t6.studios.sheet_log import CHANGED, COLUMNS, KIND, REPEATED, CrmSheetLog
from t6.apps.server import Request, ServerConfig, WebhookApp
from t6.apps.server.queue import JobQueue
from t6.apps.server.routes import load_routes
from t6.apps.server.signatures import SHEET_SIGNATURE_HEADER, SHEET_TIMESTAMP_HEADER, sheet_signature
from t6.apps.worker.client import WorkerJob
from t6.apps.worker.runner import Refused as JobRefused

SECRET = 'example-crm-secret'
EMAIL = 'producer@example.com'
SERIAL_DEC_1 = (date(2026, 12, 1) - date(1899, 12, 30)).days


class Tab:
    """The Log tab: the Sheet the job reads and writes. Row numbers are 1-based, row 1 is the header."""
    workbook = 'synthetic-crm'

    def __init__(self) -> None:
        self.rows: list[list[Any]] = [list(COLUMNS)]
        self.projects: list[str] = []
        self.reads: list[Callable[[], None] | None] = []  # what people do just before the next reads
        self.calls: list[str] = []

    def tabs(self) -> Mapping[str, tuple[tuple[Any, ...], ...]]:
        self.calls.append('read')
        if self.reads and (meanwhile := self.reads.pop(0)):
            meanwhile()
        return {'Log': tuple(tuple(None if v == '' else v for v in row) for row in self.rows), 'Projects': tuple((line,) for line in self.projects)}

    def sign_in(self) -> str:
        self.calls.append('sign in')
        return 'token'

    def write_cells(self, tab: str, cells: Mapping[tuple[int, int], Any], token: str) -> None:
        assert (tab, token) == ('Log', 'token')
        self.calls.append('write')
        for (row, column), value in cells.items():
            while len(self.rows) < row:
                self.rows.append([''] * len(COLUMNS))
            self.rows[row - 1][column - 1] = value

    def type(self, **cells: Any) -> int:
        """A person types a row; the script gives it its Row key."""
        row = [''] * len(COLUMNS)
        self.rows.append(row)
        number = len(self.rows)
        self.set(number, row_key=f'key-{number}', done=False, **cells)
        return number

    def set(self, number: int, **cells: Any) -> None:
        for name, value in cells.items():
            self.rows[number - 1][[c.lower().replace(' ', '_') for c in COLUMNS].index(name)] = value

    def get(self, number: int, name: str) -> Any:
        return self.rows[number - 1][[c.lower().replace(' ', '_') for c in COLUMNS].index(name)]


class SheetCase(CrmCase):
    def setUp(self) -> None:
        super().setUp()
        self.tab = Tab()
        self.show = self.project()
        self.label = f'Big Show · {self.show}'
        self.tab.projects = [self.label]
        self.queue = JobQueue(str(self.tmp / 'edge-queue'), clock=lambda: self.now)
        secrets = {name: 'unused' for name in ('FRAMEIO_WEBHOOK_SECRET', 'NOTION_WEBHOOK_TOKEN', 'T6_GOOGLE_CHANNEL_TOKEN', 'T6_SHEET_SUBMIT_SECRET')}
        routes = load_routes(str(Path(__file__).resolve().parent.parent / 'docs' / 'edge-routes.example.yaml'), {**secrets, 'T6_CRM_SHEET_SUBMIT_SECRET': SECRET})
        self.app = WebhookApp(self.queue, ServerConfig(edge_routes=routes), clock=lambda: self.now)
        self.handler = CrmSheetLog(self.registry, lambda: self.tab, self.tab)
        self.presses = 0

    def press(self, action: str = 'import', email: str = EMAIL, secret: str = SECRET) -> Any:
        """The button: a signed POST to the edge, then the queued job on the main worker."""
        self.presses += 1
        body = json.dumps({'id': f'click-{self.presses}', 'email': email, 'action': action}).encode()
        stamp = str(int(self.now))
        answer = self.app.public(Request('POST', '/webhook/sheets/crm', {SHEET_TIMESTAMP_HEADER: stamp, SHEET_SIGNATURE_HEADER: sheet_signature(secret, stamp, body)}, body))
        if answer.status != 200:
            return answer
        job = self.queue.claim('main', 60)
        assert job is not None
        self.job = WorkerJob(job.job_id, 'main', job.kind, job.dedupe_key, job.payload, job.token, 1)
        result = self.handler.handle(self.job)
        self.queue.ack(job.job_id, job.token, result)
        return result

    def redeliver(self) -> Any:
        """The last press's job, run again as the queue does when its answer was lost."""
        return self.handler.handle(replace(self.job, attempt=self.job.attempt + 1))

    def press_while(self, meanwhile: Callable[[], None], action: str = 'import') -> Any:
        """A press during which people change the tab, after t6 read it and before it writes."""
        self.tab.reads = [None, meanwhile]
        result = self.press(action)
        self.assertEqual(self.tab.reads, [])
        return result

    def notes(self) -> dict[str, tuple[str, int, str]]:
        """Each row of the tab by its note: Entry ID, Revision and Result."""
        return {self.tab.get(n, 'note'): (self.tab.get(n, 'entry_id'), self.tab.get(n, 'revision'), self.tab.get(n, 'result'))
                for n in range(2, len(self.tab.rows) + 1)}

    def entries(self) -> list[Any]:
        return [row for rows in database_log(self.registry).by_project.values() for row in rows]


class ImportTests(SheetCase):
    def test_a_typed_row_goes_in_once_and_records_who_pressed(self) -> None:
        row = self.tab.type(date=SERIAL_DEC_1, project=self.label, kind='Call', note='Synthetic', by='Casey')
        self.press()
        self.assertEqual((self.tab.get(row, 'result'), self.tab.get(row, 'revision')), ('Imported', 1))
        entry = self.tab.get(row, 'entry_id')
        self.assertEqual([(v[1], v[3]) for v in self.versions(entry)], [('sheet:' + EMAIL, 'sheet')])
        self.press()
        self.assertEqual((len(self.entries()), len(self.versions(entry)), self.tab.get(row, 'result')), (1, 1, 'Unchanged'))
        self.assertEqual([(e.kind, e.day, e.by) for e in self.entries()], [('call', date(2026, 12, 1), 'Casey')])

    def test_a_second_press_before_the_ids_were_written_makes_no_duplicate(self) -> None:
        row = self.tab.type(date='2026-12-01', project=self.label, kind='call')
        self.press()
        self.tab.set(row, entry_id='', revision='', result='')  # as if the write back was lost
        entry = database_log(self.registry).by_project[self.show][0].entry_id
        self.press()
        self.assertEqual(len(self.entries()), 1)
        self.assertEqual([self.tab.get(row, name) for name in ('entry_id', 'revision', 'result')], [entry, 1, 'Unchanged'])

    def test_a_bad_row_stays_with_its_reason_and_goes_in_once_fixed(self) -> None:
        cases = {self.tab.type(date=SERIAL_DEC_1, project='No id', kind='call'): 'No project: pick one from the list',
                 self.tab.type(date=SERIAL_DEC_1, kind='call'): 'No project: pick one from the list',
                 self.tab.type(date=SERIAL_DEC_1, project='t6p_' + 'c' * 24, kind='call'): 'Unknown project',
                 self.tab.type(project=self.label, kind='call'): 'No date',
                 self.tab.type(date='next week', project=self.label, kind='call'): 'The date must be a date',
                 self.tab.type(date=SERIAL_DEC_1, project=self.label, kind='lunch'): 'The kind must be call, message, meeting, proposal, quote, billing or other',
                 self.tab.type(date=SERIAL_DEC_1, project=self.label, kind='quote', remind_on='soon'): 'Remind on must be a date'}
        good = self.tab.type(date=SERIAL_DEC_1, project=self.label, kind='meeting')
        self.press()
        self.assertEqual({row: self.tab.get(row, 'result') for row in cases}, cases)
        self.assertEqual((self.tab.get(good, 'result'), len(self.entries())), ('Imported', 1))
        first = next(iter(cases))
        self.assertEqual(self.tab.get(first, 'project'), 'No id')  # the row is left as typed
        self.tab.set(first, project=self.label)
        self.press()
        self.assertEqual((self.tab.get(first, 'result'), len(self.entries())), ('Imported', 2))

    def test_empty_rows_and_rows_the_script_did_not_send_are_left_alone(self) -> None:
        empty = self.tab.type()
        late = self.tab.type(date=SERIAL_DEC_1, project=self.label, kind='call')
        self.tab.set(late, row_key='')  # typed after the button was pressed
        self.press()
        self.assertEqual((self.entries(), self.tab.get(empty, 'result'), self.tab.get(late, 'result')), ([], '', ''))

    def test_several_reminders_ticked_done_are_cleared_together(self) -> None:
        rows = [self.tab.type(date=SERIAL_DEC_1, project=self.label, kind=kind, remind_on=SERIAL_DEC_1) for kind in ('quote', 'billing')]
        self.press()
        for row in rows:
            self.tab.set(row, done=True)
        self.press()
        self.assertEqual([self.tab.get(row, 'result') for row in rows], ['Updated', 'Updated'])
        self.assertEqual([e.done for e in self.entries()], [True, True])

    def test_an_edit_of_an_entry_changed_elsewhere_is_refused(self) -> None:
        row = self.tab.type(date=SERIAL_DEC_1, project=self.label, kind='call', note='first')
        self.press()
        entry = self.tab.get(row, 'entry_id')
        self.done('update', {'entry': entry, 'revision': 1, 'note': 'from Sixto'})
        self.tab.set(row, note='from the tab')
        self.press()
        self.assertEqual((self.tab.get(row, 'result'), self.tab.get(row, 'note'), self.tab.get(row, 'revision')), (STALE + ': Note.', 'from the tab', 1))
        self.assertEqual([e.note for e in self.entries()], ['from Sixto'])

    def test_an_untouched_old_row_is_not_a_conflict(self) -> None:
        row = self.tab.type(date=SERIAL_DEC_1, project=self.label, kind='call', note='first')
        self.press()
        self.done('update', {'entry': self.tab.get(row, 'entry_id'), 'revision': 1, 'note': 'from Sixto'})
        self.press()
        self.assertEqual((self.tab.get(row, 'result'), self.tab.get(row, 'revision')), ('Unchanged', 1))
        self.assertEqual([e.note for e in self.entries()], ['from Sixto'])

    def test_a_number_that_is_no_date_fails_only_its_row(self) -> None:
        bad = {self.tab.type(date=20261201, project=self.label, kind='call'): 'The date must be a date',
               self.tab.type(date=SERIAL_DEC_1, project=self.label, kind='quote', remind_on=20261201): 'Remind on must be a date'}
        good = self.tab.type(date=SERIAL_DEC_1, project=self.label, kind='meeting')
        self.press()
        self.assertEqual({row: self.tab.get(row, 'result') for row in bad}, bad)
        self.assertEqual((self.tab.get(good, 'result'), len(self.entries())), ('Imported', 1))

    def test_a_date_cell_with_a_time_goes_in_as_its_day(self) -> None:
        self.tab.type(date=datetime(2026, 11, 20, 9, 30), project=self.label, kind='quote', remind_on=datetime(2026, 12, 5, 9, 30))
        self.press()
        self.assertEqual([(e.day, e.remind_on) for e in self.entries()], [(date(2026, 11, 20), date(2026, 12, 5))])

    def test_columns_are_found_by_header_name_in_any_order(self) -> None:
        self.tab.rows = [list(reversed(COLUMNS))]
        values = {'Date': SERIAL_DEC_1, 'Project': self.label, 'Kind': 'quote', 'Link': 'https://example.invalid/q', 'Done': False, 'Row key': 'key-2'}
        self.tab.rows.append([values.get(name, '') for name in reversed(COLUMNS)])
        self.press()
        self.assertEqual([(e.kind, e.day, e.link) for e in self.entries()], [('quote', date(2026, 12, 1), 'https://example.invalid/q')])
        written = dict(zip(self.tab.rows[0], self.tab.rows[1]))
        self.assertEqual((written['Result'], written['Revision'], written['Date']), ('Imported', 1, SERIAL_DEC_1))

    def test_a_missing_tab_or_column_fails_the_job_for_good(self) -> None:
        job = WorkerJob(1, 'main', KIND, 'k', {'email': EMAIL, 'action': 'import'}, 't', 1)
        for tabs, reason in (({}, 'no Log tab'), ({'Log': (('Date', 'Kind'),)}, 'no Project, ')):
            with self.subTest(reason), patch.object(self.tab, 'tabs', lambda: tabs), self.assertRaisesRegex(JobRefused, reason):
                self.handler.handle(job)

    def test_an_unsigned_press_queues_nothing(self) -> None:
        self.assertEqual(self.press(secret='wrong').status, 401)
        self.assertIsNone(self.queue.claim('main', 60))

    def test_a_malformed_request_fails_the_job_for_good(self) -> None:
        for payload in ({'action': 'import'}, {'email': EMAIL, 'action': 'wipe'}):
            with self.subTest(payload=payload), self.assertRaises(JobRefused):
                self.handler.handle(WorkerJob(1, 'main', KIND, 'k', payload, 't', 1))


class RefreshTests(SheetCase):
    def test_refresh_adds_what_was_logged_elsewhere_once(self) -> None:
        entry = self.done('log', {'project': self.show, 'kind': 'message', 'note': 'from Sixto', 'remind_on': '2026-12-05'})['entry']['entry_id']
        self.press('refresh')
        self.press('refresh')
        self.assertEqual(len(self.tab.rows), 2)
        self.assertEqual([self.tab.get(2, name) for name in ('date', 'project', 'kind', 'note', 'by', 'remind_on', 'done', 'entry_id', 'revision')],
                         [SERIAL_DEC_1, self.label, 'message', 'from Sixto', '', SERIAL_DEC_1 + 4, False, entry, 1])
        self.assertTrue(self.tab.get(2, 'row_key'))
        self.press()  # importing what Refresh wrote changes nothing
        self.assertEqual(len(self.versions(entry)), 1)

    def test_refresh_shows_the_current_version_of_an_unedited_row(self) -> None:
        row = self.tab.type(date=SERIAL_DEC_1, project=self.label, kind='call', note='first')
        self.press()
        self.done('update', {'entry': self.tab.get(row, 'entry_id'), 'revision': 1, 'note': 'second'})
        self.press('refresh')
        self.assertEqual((self.tab.get(row, 'note'), self.tab.get(row, 'revision'), self.tab.get(row, 'result'), len(self.tab.rows)), ('second', 2, 'Updated', 2))

    def test_refresh_keeps_an_unimported_edit_and_import_then_judges_it(self) -> None:
        kept = self.tab.type(date=SERIAL_DEC_1, project=self.label, kind='call', note='one')
        stale = self.tab.type(date=SERIAL_DEC_1, project=self.label, kind='call', note='two')
        self.press()
        self.done('update', {'entry': self.tab.get(stale, 'entry_id'), 'revision': 1, 'note': 'elsewhere'})
        self.tab.set(kept, note='my edit')
        self.tab.set(stale, note='my other edit')
        self.press('refresh')
        self.assertEqual((self.tab.get(kept, 'note'), self.tab.get(stale, 'note'), self.tab.get(stale, 'revision')), ('my edit', 'my other edit', 1))
        self.press()
        self.assertEqual((self.tab.get(kept, 'result'), self.tab.get(stale, 'result')), ('Updated', STALE + ': Note.'))
        self.press('refresh')  # after the refusal, Refresh shows the current version and says what it replaced
        self.assertEqual((self.tab.get(stale, 'note'), self.tab.get(stale, 'revision')), ('elsewhere', 2))
        self.assertIn('my other edit', self.tab.get(stale, 'result'))

    def test_refresh_keeps_an_invalid_edit_and_adds_below_the_typed_rows(self) -> None:
        row = self.tab.type(date=SERIAL_DEC_1, project=self.label, kind='call')
        self.press()
        self.done('update', {'entry': self.tab.get(row, 'entry_id'), 'revision': 1, 'note': 'elsewhere'})
        self.tab.set(row, date='next week')
        typed = self.tab.type(date=SERIAL_DEC_1, project=self.label, kind='meeting', note='not imported')
        entry = self.done('log', {'project': self.show, 'kind': 'message'})['entry']['entry_id']
        self.press('refresh')
        self.assertEqual((self.tab.get(row, 'date'), self.tab.get(row, 'note'), self.tab.get(row, 'revision')), ('next week', '', 1))
        self.assertEqual(self.tab.get(typed, 'note'), 'not imported')
        self.assertEqual((self.tab.get(typed + 1, 'entry_id'), len(self.tab.rows)), (entry, typed + 1))

    def test_a_cancelled_entry_is_marked_and_cannot_be_edited_from_the_tab(self) -> None:
        row = self.tab.type(date=SERIAL_DEC_1, project=self.label, kind='call')
        self.press()
        self.done('cancel', {'entry': self.tab.get(row, 'entry_id'), 'revision': 1})
        self.press('refresh')
        self.assertEqual(self.tab.get(row, 'result'), 'Cancelled')
        self.tab.set(row, note='again')
        self.press()
        self.assertEqual((self.tab.get(row, 'result'), self.entries()), ('This entry was cancelled', []))


class SameFieldTests(SheetCase):
    """#1010: an outdated row is refused only when somebody else changed a field that it changes."""

    def imported(self, **cells: Any) -> tuple[int, str]:
        row = self.tab.type(date=SERIAL_DEC_1, project=self.label, kind='quote', note='first', remind_on=SERIAL_DEC_1, **cells)
        self.press()
        return row, self.tab.get(row, 'entry_id')

    def shown(self, row: int, *names: str) -> list[Any]:
        return [self.tab.get(row, name) for name in names]

    def current(self) -> list[tuple[Any, ...]]:
        return [(e.note, e.done, e.link, e.revision) for e in self.entries()]

    def tap_done(self, entry: str, revision: int) -> None:
        data = f'crm-done:{entry}:{revision}'
        answer = self.call('/tap', {'data': data, 'from': {'id': 701}}, 'gateway-secret',
                           **{'X-Telegram-User-Id': '701', 'Idempotency-Key': data})
        self.assertEqual(answer['outcome'], 'accepted')

    def test_done_in_telegram_and_a_note_in_the_tab_are_both_kept(self) -> None:
        row, entry = self.imported()
        self.tap_done(entry, 1)
        self.tab.set(row, note='from the tab')
        self.press()
        self.assertEqual(self.current(), [('from the tab', True, None, 3)])
        self.assertEqual(self.shown(row, 'note', 'done', 'revision', 'result'), ['from the tab', True, 3, 'Updated'])
        self.press()  # the row shows the whole result, so the next press undoes nothing
        self.assertEqual((self.tab.get(row, 'result'), self.current()), ('Unchanged', [('from the tab', True, None, 3)]))

    def test_a_note_in_the_tab_then_done_in_telegram_are_both_kept(self) -> None:
        row, entry = self.imported()
        self.tab.set(row, note='from the tab')
        self.press()
        self.tap_done(entry, 2)
        self.press()
        self.assertEqual(self.current(), [('from the tab', True, None, 3)])

    def test_done_in_the_tab_and_a_note_elsewhere_are_both_kept(self) -> None:
        row, entry = self.imported()
        self.done('update', {'entry': entry, 'revision': 1, 'note': 'from Sixto'})
        self.tab.set(row, done=True)
        self.press()
        self.assertEqual(self.current(), [('from Sixto', True, None, 3)])
        self.assertEqual(self.shown(row, 'note', 'done', 'revision', 'result'), ['from Sixto', True, 3, 'Updated'])
        self.press()
        self.assertEqual((self.tab.get(row, 'result'), self.current()), ('Unchanged', [('from Sixto', True, None, 3)]))

    def test_every_field_of_the_new_version_is_shown(self) -> None:
        row, entry = self.imported()
        other = self.project('page-2')
        self.done('update', {'entry': entry, 'revision': 1, 'project': other, 'kind': 'proposal', 'date': '2026-11-30',
                             'link': 'https://example.invalid/q', 'by': 'Casey', 'remind_on': ''})
        self.tab.set(row, note='from the tab')
        self.press()
        self.assertEqual(self.shown(row, 'date', 'project', 'kind', 'note', 'link', 'by', 'remind_on', 'done', 'revision'),
                         [SERIAL_DEC_1 - 1, other, 'proposal', 'from the tab', 'https://example.invalid/q', 'Casey', '', False, 3])
        self.press()
        self.assertEqual((self.tab.get(row, 'result'), len(self.versions(entry))), ('Unchanged', 3))

    def test_an_equal_note_is_not_a_clash_and_the_row_still_gets_the_rest(self) -> None:
        row, entry = self.imported()
        self.done('update', {'entry': entry, 'revision': 1, 'note': 'same', 'by': 'Casey'})
        self.tab.set(row, note='same')
        self.press()
        self.assertEqual(self.shown(row, 'note', 'by', 'revision', 'result'), ['same', 'Casey', 2, 'Unchanged'])
        self.assertEqual(len(self.versions(entry)), 2)

    def test_a_clash_names_the_field_saves_nothing_and_refresh_shows_both(self) -> None:
        row, entry = self.imported()
        self.done('update', {'entry': entry, 'revision': 1, 'note': 'from Sixto'})
        self.tab.set(row, note='from the tab', link='https://example.invalid/tab')
        self.press()
        self.assertEqual(self.shown(row, 'note', 'link', 'revision', 'result'),
                         ['from the tab', 'https://example.invalid/tab', 1, STALE + ': Note.'])
        self.assertEqual(self.current(), [('from Sixto', False, None, 2)])
        self.press('refresh')
        self.assertEqual(self.shown(row, 'note', 'link', 'revision'), ['from Sixto', '', 2])
        self.assertIn('from the tab', self.tab.get(row, 'result'))

    def test_every_clashing_field_is_named(self) -> None:
        row, entry = self.imported()
        self.done('update', {'entry': entry, 'revision': 1, 'note': 'from Sixto', 'date': '2026-11-30'})
        self.tab.set(row, note='from the tab', date=SERIAL_DEC_1 - 2)
        self.press()
        self.assertEqual(self.tab.get(row, 'result'), STALE + ': Date, Note.')

    def test_text_typed_meanwhile_stays_and_the_others_changes_still_reach_the_row(self) -> None:
        row, entry = self.imported()
        self.tap_done(entry, 1)
        self.tab.set(row, note='second')
        self.press_while(lambda: self.tab.set(row, note='third'))
        self.assertEqual(self.shown(row, 'note', 'done', 'revision', 'result'), ['third', True, 3, CHANGED])
        self.press()
        self.assertEqual(self.current(), [('third', True, None, 4)])

    def test_typing_meanwhile_over_a_field_somebody_else_changed_is_refused(self) -> None:
        row, entry = self.imported()
        self.done('update', {'entry': entry, 'revision': 1, 'link': 'https://example.invalid/sixto'})
        self.tab.set(row, note='second')
        self.press_while(lambda: self.tab.set(row, link='https://example.invalid/tab'))
        self.assertEqual(self.shown(row, 'link', 'revision', 'result'), ['https://example.invalid/tab', 1, CHANGED])
        self.press()
        self.assertEqual(self.tab.get(row, 'result'), STALE + ': Link.')


class MeanwhileTests(SheetCase):
    """People keep working in the tab between the job's read and its write."""

    def three(self) -> dict[str, str]:
        for note in 'ABC':
            self.tab.type(date=SERIAL_DEC_1, project=self.label, kind='call', note=note)
        self.press()
        return {note: entry for note, (entry, _, _) in self.notes().items()}

    def move(self, how: str) -> None:
        rows = self.tab.rows
        if how == 'deleted':
            del rows[1]
        elif how == 'inserted':
            rows.insert(1, [''] * len(COLUMNS))
        else:
            rows[1:] = reversed(rows[1:])

    def test_import_finds_rows_that_moved(self) -> None:
        for how in ('deleted', 'inserted', 'sorted'):
            with self.subTest(how):
                self.setUp()
                ids = self.three()
                for number, note in enumerate('ABC', start=2):
                    self.tab.set(number, kind='meeting')
                self.press_while(lambda: self.move(how))
                left = 'BC' if how == 'deleted' else 'ABC'
                rows = self.notes()
                rows.pop('', None)
                self.assertEqual(rows, {note: (ids[note], 2, 'Updated') for note in left})
                self.press()
                self.assertEqual({e.note: (e.entry_id, e.kind) for e in self.entries()}, {note: (ids[note], 'meeting') for note in 'ABC'})
                self.assertEqual([len(self.versions(entry)) for entry in ids.values()], [2, 2, 2])

    def test_refresh_finds_rows_that_moved(self) -> None:
        for how in ('deleted', 'inserted', 'sorted'):
            with self.subTest(how):
                self.setUp()
                ids = self.three()
                for note in 'ABC':
                    self.done('update', {'entry': ids[note], 'revision': 1, 'note': note + '2'})
                self.press_while(lambda: self.move(how), 'refresh')
                left = 'BC' if how == 'deleted' else 'ABC'
                rows = self.notes()
                rows.pop('', None)
                self.assertEqual(rows, {note + '2': (ids[note], 2, 'Updated') for note in left})

    def test_import_leaves_text_typed_meanwhile_and_the_next_import_takes_it(self) -> None:
        old = self.tab.type(date=SERIAL_DEC_1, project=self.label, kind='call', note='first')
        self.press()
        new = self.tab.type(date=SERIAL_DEC_1, project=self.label, kind='call', note='new')
        self.tab.set(old, note='second')

        def edit() -> None:
            self.tab.set(old, note='third')
            self.tab.set(new, note='newer')
        self.press_while(edit)
        self.assertEqual([(self.tab.get(row, 'note'), self.tab.get(row, 'result')) for row in (old, new)], [('third', CHANGED), ('newer', CHANGED)])
        self.assertEqual([e.note for e in self.entries()], ['second', 'new'])
        self.press()
        self.assertEqual([self.tab.get(row, 'result') for row in (old, new)], ['Updated', 'Updated'])
        self.assertEqual([e.note for e in self.entries()], ['third', 'newer'])

    def test_refresh_leaves_text_typed_meanwhile_and_the_next_import_judges_it(self) -> None:
        row = self.tab.type(date=SERIAL_DEC_1, project=self.label, kind='call', note='first')
        self.press()
        self.done('update', {'entry': self.tab.get(row, 'entry_id'), 'revision': 1, 'note': 'from Sixto'})
        result = self.press_while(lambda: self.tab.set(row, note='mine'), 'refresh')
        self.assertEqual([self.tab.get(row, name) for name in ('note', 'revision', 'result')], ['mine', 1, CHANGED])
        self.assertEqual(result, {'updated': 0, 'added': 0})
        self.press()
        self.assertEqual(self.tab.get(row, 'result'), STALE + ': Note.')
        self.assertEqual([e.note for e in self.entries()], ['from Sixto'])

    def test_refresh_adds_below_a_row_typed_meanwhile(self) -> None:
        entry = self.done('log', {'project': self.show, 'kind': 'message', 'note': 'from Sixto'})['entry']['entry_id']
        self.press_while(lambda: self.tab.set(self.tab.type(date=SERIAL_DEC_1, project=self.label, kind='call', note='typed'), row_key=''), 'refresh')
        self.assertEqual(self.notes(), {'typed': ('', '', ''), 'from Sixto': (entry, 1, 'Added by Refresh')})

    def test_refresh_does_not_add_an_entry_put_back_meanwhile(self) -> None:
        self.three()
        row = self.tab.rows.pop(2)
        self.press_while(lambda: self.tab.rows.append(row), 'refresh')
        self.assertEqual([self.tab.get(n, 'note') for n in range(2, len(self.tab.rows) + 1)], ['A', 'C', 'B'])

    def test_a_row_copied_meanwhile_is_left_alone_with_its_copy(self) -> None:
        self.tab.type(date=SERIAL_DEC_1, project=self.label, kind='call', note='first')
        self.press_while(lambda: self.tab.rows.append(list(self.tab.rows[1])))
        self.assertEqual([(row[8], row[9]) for row in self.tab.rows[1:]], [(CHANGED, ''), (CHANGED, '')])
        self.assertEqual(len(self.entries()), 1)

    def test_a_copy_that_still_has_the_key_of_its_row_does_not_change_the_entry(self) -> None:
        self.tab.type(date=SERIAL_DEC_1, project=self.label, kind='call', note='first')
        self.press()
        self.tab.rows.append(list(self.tab.rows[1]))  # copied and edited after the script gave out the keys
        self.tab.set(3, note='copy')
        self.press()
        self.assertEqual([self.tab.get(n, 'result') for n in (2, 3)], [CHANGED, CHANGED])
        self.assertEqual([e.note for e in self.entries()], ['first'])

    def test_a_blank_row_left_from_a_copy_does_not_block_the_real_row(self) -> None:
        for blank in (2, 3):  # the original or the copy is cleared; the hidden columns stay
            with self.subTest(blank=blank):
                self.setUp()
                self.tab.type(date=SERIAL_DEC_1, project=self.label, kind='call', note='first')
                self.press()
                self.tab.rows.append(list(self.tab.rows[1]))
                self.tab.set(blank, date='', project='', kind='', note='')
                real = 5 - blank
                self.tab.set(real, note='second')
                self.press()
                self.assertEqual((self.tab.get(real, 'result'), self.tab.get(real, 'revision')), ('Updated', 2))
                self.done('update', {'entry': self.tab.get(real, 'entry_id'), 'revision': 2, 'note': 'third'})
                self.press('refresh')
                self.assertEqual((self.tab.get(real, 'note'), self.tab.get(real, 'result'), self.tab.get(blank, 'note')), ('third', 'Updated', ''))
                self.assertEqual((len(self.entries()), len(self.tab.rows)), (1, 3))

    def test_the_sign_in_comes_before_the_last_read(self) -> None:
        self.tab.type(date=SERIAL_DEC_1, project=self.label, kind='call')
        for action in ('import', 'refresh'):
            with self.subTest(action):
                self.tab.calls = []
                self.press(action)
                self.assertEqual(self.tab.calls, ['read', 'sign in', 'read', 'write'])

    def shift_at_the_write(self, action: str) -> None:
        """A press during which row 2 is deleted after the last read."""
        write = self.tab.write_cells

        def shifted(tab: str, cells: Mapping[tuple[int, int], Any], token: str) -> None:
            del self.tab.rows[1]
            write(tab, cells, token)
        with patch.object(self.tab, 'write_cells', shifted):
            self.press(action)

    def test_an_entry_refresh_wrote_over_a_typed_row_is_not_logged_twice(self) -> None:
        ids = self.three()
        self.tab.type(date=SERIAL_DEC_1, project=self.label, kind='call', note='typed')
        self.done('update', {'entry': ids['C'], 'revision': 1, 'note': 'C2'})
        self.shift_at_the_write('refresh')
        self.assertEqual(self.tab.get(4, 'note'), 'C2')  # the limit: the text typed here is lost
        self.press()
        self.assertEqual(self.tab.get(4, 'result'), REPEATED)
        self.assertEqual({e.note: e.entry_id for e in self.entries()}, {'A': ids['A'], 'B': ids['B'], 'C2': ids['C']})

    def test_a_new_row_that_got_another_rows_entry_id_still_goes_in(self) -> None:
        ids = self.three()
        self.tab.type(date=SERIAL_DEC_1, project=self.label, kind='call', note='new')
        self.tab.set(5, entry_id=ids['C'], revision=1)
        self.press()
        self.assertEqual((self.tab.get(5, 'result'), len(self.entries())), ('Imported', 4))
        self.assertNotEqual(self.tab.get(5, 'entry_id'), ids['C'])

    def test_refresh_adds_an_entry_whose_id_stands_in_another_row(self) -> None:
        ids = self.three()
        self.shift_at_the_write('import')
        self.assertEqual(self.notes()['B'][0], ids['A'])
        self.press('refresh')
        self.assertEqual(self.notes()['A'], (ids['A'], 1, 'Added by Refresh'))

    def test_a_row_deleted_in_the_last_moment_cannot_mix_up_entries(self) -> None:
        """Google has no write that checks first, so a shift can still slip in: the Row key then settles whose row it is."""
        ids = self.three()
        self.shift_at_the_write('import')
        self.assertEqual(self.notes()['B'][0], ids['A'])  # the hidden columns are one row off
        self.press()
        self.assertEqual({note: self.notes()[note] for note in 'BC'}, {note: (ids[note], 1, 'Unchanged') for note in 'BC'})
        self.assertEqual({e.note: e.entry_id for e in self.entries()}, ids)

    def test_an_edit_in_a_row_with_another_rows_entry_id_is_refused(self) -> None:
        ids = self.three()
        self.tab.set(3, entry_id=ids['A'], note='B edited')
        self.press()
        self.assertEqual(self.tab.get(3, 'result'), STALE)
        self.assertEqual({e.note: e.entry_id for e in self.entries()}, ids)

    def test_a_row_refresh_added_is_known_by_its_key(self) -> None:
        entry = self.done('log', {'project': self.show, 'kind': 'message', 'note': 'from Sixto'})['entry']['entry_id']
        self.press('refresh')
        self.tab.set(2, entry_id='', revision='', note='edited')
        self.press()
        self.assertEqual((self.tab.get(2, 'entry_id'), self.tab.get(2, 'result')), (entry, 'Updated'))
        self.assertEqual([e.note for e in self.entries()], ['edited'])


class WriterTests(SheetCase):
    def test_cells_are_written_raw_in_one_call(self) -> None:
        from test_crm_sheet import FakeSheets
        from test_drive_sheets import account
        from t6.studios.sheet_writer import GoogleSheetWriter
        http = FakeSheets()
        writer = GoogleSheetWriter('synthetic-sheet', account(), http)
        writer.write_cells('Log', {(2, 1): 46000, (3, 10): '=not a formula'}, writer.sign_in())
        method, url, body = http.calls[-1]
        self.assertEqual((method, url.endswith('/values:batchUpdate')), ('POST', True))
        self.assertEqual(body, {'valueInputOption': 'RAW', 'data': [{'range': "'Log'!A2", 'values': [[46000]]},
                                                                  {'range': "'Log'!J3", 'values': [['=not a formula']]}]})


class SyncTests(SheetCase):
    """#1011: one press records the new and changed rows, then shows the current version of everything."""

    def refused_row(self) -> tuple[int, str]:
        row = self.tab.type(date=SERIAL_DEC_1, project=self.label, kind='call', note='first')
        self.press('sync')
        entry = self.tab.get(row, 'entry_id')
        self.done('update', {'entry': entry, 'revision': 1, 'note': 'elsewhere'})
        self.tab.set(row, note='my edit')
        return row, entry

    def shown(self, row: int) -> list[Any]:
        return [self.tab.get(row, name) for name in ('note', 'revision', 'result')]

    def failures(self) -> int:
        with self.registry._transaction() as db:
            return int(db.execute('SELECT COUNT(*) FROM crm_import_failures').fetchone()[0])

    def test_one_job_records_updates_and_adds(self) -> None:
        behind = self.tab.type(date=SERIAL_DEC_1, project=self.label, kind='call', note='first')
        self.press('sync')
        self.done('update', {'entry': self.tab.get(behind, 'entry_id'), 'revision': 1, 'note': 'second'})
        elsewhere = self.done('log', {'project': self.show, 'kind': 'message', 'note': 'from Sixto'})['entry']['entry_id']
        new = self.tab.type(date=SERIAL_DEC_1, project=self.label, kind='meeting', note='typed')
        result = self.press('sync')
        self.assertEqual(result, {'failed': 0, 'updated': 1, 'added': 1})
        self.assertEqual(self.shown(behind), ['second', 2, 'Updated'])
        self.assertEqual(self.shown(new), ['typed', 1, 'Imported'])
        self.assertEqual([self.tab.get(new + 1, name) for name in ('note', 'entry_id', 'result')], ['from Sixto', elsewhere, 'Added by Refresh'])
        self.assertEqual((len(self.tab.rows), len(self.entries())), (new + 1, 3))

    def test_a_refused_row_stays_on_the_first_press_and_shows_the_current_version_on_the_second(self) -> None:
        row, entry = self.refused_row()
        self.press('sync')
        self.assertEqual(self.shown(row), ['my edit', 1, STALE + ': Note.'])
        self.assertEqual(self.failures(), 1)
        self.press('sync')
        self.assertEqual(self.shown(row)[:2], ['elsewhere', 2])
        self.assertIn('Your refused edit was: ', self.tab.get(row, 'result'))
        self.assertIn('Note: my edit', self.tab.get(row, 'result'))
        self.assertEqual((self.failures(), len(self.versions(entry))), (0, 2))

    def test_a_refused_row_changed_again_is_judged_anew_and_stays(self) -> None:
        row, _ = self.refused_row()
        self.press('sync')
        self.tab.set(row, note='another edit')
        self.press('sync')
        self.assertEqual(self.shown(row), ['another edit', 1, STALE + ': Note.'])
        self.press('sync')
        self.assertEqual(self.shown(row)[:2], ['elsewhere', 2])
        self.assertIn('another edit', self.tab.get(row, 'result'))

    def test_a_row_refused_by_the_old_import_button_shows_the_current_version_on_sync(self) -> None:
        row, _ = self.refused_row()
        self.press('import')
        self.press('sync')
        self.assertEqual(self.shown(row)[:2], ['elsewhere', 2])

    def test_pressing_twice_with_no_edits_changes_only_result(self) -> None:
        self.tab.type(date=SERIAL_DEC_1, project=self.label, kind='Call', note='first', by='Casey')
        self.done('log', {'project': self.show, 'kind': 'message', 'note': 'from Sixto', 'remind_on': '2026-12-05'})
        self.press('sync')

        def without_result() -> list[list[Any]]:
            return [[value for name, value in zip(COLUMNS, row) if name != 'Result'] for row in self.tab.rows]

        before, versions = without_result(), [self.versions(e.entry_id) for e in self.entries()]
        self.press('sync')
        self.press('sync')
        self.assertEqual(without_result(), before)
        self.assertEqual([self.versions(e.entry_id) for e in self.entries()], versions)

    def test_a_redelivered_job_writes_nothing_twice(self) -> None:
        row, entry = self.refused_row()
        self.done('log', {'project': self.show, 'kind': 'message', 'note': 'from Sixto'})
        self.tab.type(date=SERIAL_DEC_1, project=self.label, kind='meeting', note='typed')
        self.press('sync')
        first = [list(line) for line in self.tab.rows]
        self.redeliver()
        self.assertEqual(self.shown(row), ['my edit', 1, STALE + ': Note.'])
        self.assertEqual((len(self.tab.rows), len(self.entries()), len(self.versions(entry))), (len(first), 3, 2))
        self.press('sync')
        second = [list(line) for line in self.tab.rows]
        self.redeliver()
        self.assertEqual(self.tab.get(row, 'result'), second[row - 1][COLUMNS.index('Result')])
        self.assertEqual((len(self.tab.rows), len(self.entries()), len(self.versions(entry))), (len(second), 3, 2))

    def test_a_row_typed_in_while_t6_was_working_is_left_alone(self) -> None:
        row = self.tab.type(date=SERIAL_DEC_1, project=self.label, kind='call', note='first')
        self.press_while(lambda: self.tab.set(row, note='typed meanwhile'), 'sync')
        self.assertEqual((self.tab.get(row, 'note'), self.tab.get(row, 'result')), ('typed meanwhile', CHANGED))

    def test_a_seen_refusal_typed_over_while_t6_was_working_is_left_alone(self) -> None:
        for reads_before in (1, 2):  # before the first write, and between it and the second read
            with self.subTest(reads_before=reads_before):
                row, _ = self.refused_row()
                self.press('sync')
                self.tab.reads = [None] * reads_before + [lambda: self.tab.set(row, note='typed meanwhile')]
                self.press('sync')
                self.assertEqual((self.tab.get(row, 'note'), self.tab.get(row, 'revision')), ('typed meanwhile', 1))


class ScriptTests(unittest.TestCase):
    FOLDER = Path(__file__).resolve().parent.parent / 'apps-script' / 'crm-sheet'

    def test_the_script_speaks_the_columns_actions_and_headers_t6_reads(self) -> None:
        script = (self.FOLDER / 'Code.gs').read_text(encoding='utf-8')
        for text in (*COLUMNS, "send_('sync')", 'action: action'):
            self.assertIn(text, script)
        self.assertEqual(re.findall(r'addItem\(([^)]*)\)', script), ["'Sync', 'syncLog'"])
        for header in (SHEET_TIMESTAMP_HEADER, SHEET_SIGNATURE_HEADER):
            self.assertIn(header, script.lower())

    def test_repo_holds_no_script_id_or_url(self) -> None:
        for path in self.FOLDER.iterdir():
            text = path.read_text(encoding='utf-8')
            self.assertNotIn('docs.google.com', text, path.name)
            self.assertNotIn('script.google.com/macros', text, path.name)
        self.assertFalse((self.FOLDER / '.clasp.json').exists())


@unittest.skipUnless(shutil.which('node') or os.environ.get('CI'), 'needs node')
class ScriptKeysTests(SheetCase):
    """The sheet's own script gives out the Row keys, run by node on the rows of the fake tab, then the job runs."""
    RUN = '''
const rows = JSON.parse(require('fs').readFileSync(0, 'utf8'));
const Utilities = { getUuid: () => require('crypto').randomUUID() };
const sheet = {
  getLastRow: () => rows.length,
  getRange: (row, column, height, width) => ({
    getValues: () => rows.slice(row - 1, row - 1 + height).map((cells) => cells.slice(column - 1, column - 1 + width)),
    setValue: (value) => { rows[row - 1][column - 1] = value; }
  })
};
assignKeys_(sheet, rows[0]);
console.log(JSON.stringify(rows));
'''

    def press(self, *args: Any, **options: Any) -> Any:
        script = (ScriptTests.FOLDER / 'Code.gs').read_text(encoding='utf-8')
        ran = subprocess.run(['node', '-e', script + self.RUN], input=json.dumps(self.tab.rows), capture_output=True, text=True, timeout=60)
        self.assertEqual(ran.returncode, 0, ran.stderr)
        self.tab.rows = json.loads(ran.stdout)
        return super().press(*args, **options)

    def clear(self, row: int) -> None:
        self.tab.set(row, date='', project='', kind='', note='')

    def test_a_filled_row_gets_a_key_and_keeps_it(self) -> None:
        self.tab.set(self.tab.type(date=SERIAL_DEC_1, project=self.label, kind='call', note='first'), row_key='')
        self.press()
        key = self.tab.get(2, 'row_key')
        self.press()
        self.assertTrue(key)
        self.assertEqual((self.tab.get(2, 'row_key'), self.tab.get(2, 'result'), len(self.entries())), (key, 'Unchanged', 1))

    def test_a_new_contact_in_a_cleared_row_is_a_new_entry(self) -> None:
        self.tab.type(date=SERIAL_DEC_1, project=self.label, kind='call', note='first')
        self.press()
        self.tab.rows.append(list(self.tab.rows[1]))
        self.clear(2)
        self.tab.set(3, note='edited')
        self.press()
        self.assertEqual((self.tab.get(3, 'result'), self.tab.get(3, 'revision')), ('Updated', 2))
        self.tab.set(2, date=SERIAL_DEC_1, project=self.label, kind='call', note='new')
        self.press()
        self.assertEqual({note: result for note, (_, _, result) in self.notes().items()}, {'new': 'Imported', 'edited': 'Unchanged'})
        self.assertEqual([e.note for e in self.entries()], ['edited', 'new'])

    def test_a_row_cleared_with_a_space_is_blank_too(self) -> None:
        self.tab.type(date=SERIAL_DEC_1, project=self.label, kind='call', note='first')
        self.press()
        self.clear(2)
        self.tab.set(2, note=' ')
        self.press()
        self.tab.set(2, date=SERIAL_DEC_1, project=self.label, kind='call', note='new')
        self.press()
        self.assertEqual([e.note for e in self.entries()], ['first', 'new'])

    def test_a_copied_filled_row_is_a_new_entry(self) -> None:
        self.tab.type(date=SERIAL_DEC_1, project=self.label, kind='call', note='first')
        self.press()
        self.tab.rows.append(list(self.tab.rows[1]))
        self.tab.set(3, note='copy')
        self.press()
        self.assertEqual([e.note for e in self.entries()], ['first', 'copy'])
        self.assertNotEqual(self.tab.get(2, 'row_key'), self.tab.get(3, 'row_key'))

    def test_refresh_brings_back_the_entry_of_a_cleared_row(self) -> None:
        self.tab.type(date=SERIAL_DEC_1, project=self.label, kind='call', note='first')
        self.tab.type(date=SERIAL_DEC_1, project=self.label, kind='call', note='below')
        self.press()
        entry = self.tab.get(2, 'entry_id')
        self.clear(2)
        self.press('refresh')
        self.assertEqual([self.tab.get(2, name) for name in ('result', 'entry_id', 'revision', 'row_key')], ['', '', '', ''])
        self.assertEqual(self.notes()['first'], (entry, 1, 'Added by Refresh'))


class WorkerWiringTests(SheetCase):
    def handlers(self, credentials: bool = True, **extra: str) -> Any:
        from t6.apps.worker.__main__ import WorkerSettings, configured_handlers
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        environ = {'T6_SERVER_URL': 'http://q', 'T6_WORKER_SECRET': 's', 'T6_WORKER_QUEUE': 'main', 'T6_API_URL': 'http://api', 'T6_DATABASE': tmp.name + '/t6.db', **extra}
        with patch('t6.apps.worker.__main__.HttpTransport'), patch('t6.studios.config.crm_source', lambda _: self.tab if extra else None), \
                patch('t6.studios.sheet_writer.configured_writer', lambda _: self.tab if extra and credentials else None), contextlib.redirect_stderr(io.StringIO()):
            return configured_handlers(environ, WorkerSettings.from_env(environ), None).get('main', {})  # type: ignore[arg-type]

    def test_the_main_worker_runs_the_job_only_with_the_crm_sheet(self) -> None:
        self.assertIn(KIND, self.handlers(T6_CRM_SHEET_ID='synthetic-crm'))
        self.assertNotIn(KIND, self.handlers())
        self.assertNotIn(KIND, self.handlers(credentials=False, T6_CRM_SHEET_ID='synthetic-crm'))
