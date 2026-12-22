"""The CRM log by Project: last contact, links by kind, reminders due; and the CRM Sheet settings."""
import tempfile
import unittest
from datetime import date, datetime, timedelta
from typing import Any
from unittest.mock import patch

from t6.studios.entries import Values
from t6.studios.log import CrmLog, LogRow, due_reminders, links_by_kind

A = 't6p_' + 'a' * 24
B = 't6p_' + 'b' * 24
HEADER = ('Date', 'Project', 'Kind', 'Note', 'Link', 'By', 'Remind on', 'Done')


def _day(value: Any) -> date:
    """A date, a datetime, or a Sheet serial number."""
    if isinstance(value, datetime):
        return value.date()
    return value if isinstance(value, date) else date(1899, 12, 30) + timedelta(days=value)


def row(day: Any, project: str, kind: str = 'call', link: str | None = None, remind: Any = None, done: bool = False) -> Values:
    return Values(project[-len(A):], _day(day), kind, 'note', link, 'Synthetic', None if remind is None else _day(remind), done)


class DerivedTests(unittest.TestCase):
    def log(self) -> CrmLog:
        log = CrmLog()
        for values in (
            row(46000, A, 'call'),
            row(46010, A, 'quote', 'https://example.invalid/q1', remind=46020),
            row(46005, A, 'billing', 'https://example.invalid/b1', remind=46030, done=True),
            row(46006, A, 'message', 'https://mail.google.com/mail/u/0/#inbox/g1'),
            row(46007, A, 'other', 'https://example.invalid/o'),
            row(46008, A, 'quote', None),
            row(46100, B, 'billing', 'https://example.invalid/b2', remind=46200),
        ):
            log.by_project.setdefault(values.project_id, []).append(
                LogRow(values.project_id, values.day, values.kind, values.note, values.link, values.by, values.remind_on, values.done))
        return log

    def test_last_contact_is_the_later_of_newest_row_and_stage_change(self) -> None:
        log = self.log()
        newest = date(1899, 12, 30).fromordinal(date(1899, 12, 30).toordinal() + 46010)
        self.assertEqual(log.last_contact(A, lambda _: None), newest)
        later = date.fromordinal(newest.toordinal() + 3)
        self.assertEqual(log.last_contact(A, lambda _: later), later)
        self.assertEqual(log.last_contact(A, lambda _: date(2000, 1, 1)), newest)

    def test_last_contact_without_rows_is_the_stage_change_or_none(self) -> None:
        log = CrmLog()
        self.assertIsNone(log.last_contact(A, lambda _: None))
        self.assertEqual(log.last_contact(A, lambda _: date(2026, 1, 2)), date(2026, 1, 2))

    def test_links_by_kind_keeps_only_the_known_kinds_in_sheet_order(self) -> None:
        self.assertEqual(links_by_kind(self.log(), A), {
            'quote': ['https://example.invalid/q1'],
            'billing': ['https://example.invalid/b1'],
            'gmail_thread': ['https://mail.google.com/mail/u/0/#inbox/g1']})
        self.assertEqual(links_by_kind(self.log(), 't6p_' + 'd' * 24), {'quote': [], 'billing': [], 'gmail_thread': []})

    def test_due_reminders_are_quote_or_billing_due_today_or_earlier_and_not_done(self) -> None:
        log = self.log()
        base = date.fromordinal(date(1899, 12, 30).toordinal() + 46020)
        self.assertEqual([(r.project_id, r.kind) for r in due_reminders(log, base)], [(A, 'quote')])
        self.assertEqual(due_reminders(log, date.fromordinal(base.toordinal() - 1)), [])
        far = date.fromordinal(base.toordinal() + 500)
        self.assertEqual([(r.project_id, r.kind) for r in due_reminders(log, far)], [(A, 'quote'), (B, 'billing')])


class ConfigTests(unittest.TestCase):
    def test_off_without_the_setting_or_without_credentials(self) -> None:
        from t6.studios.config import crm_source
        self.assertIsNone(crm_source({}))
        self.assertIsNone(crm_source({'T6_CRM_SHEET_ID': '  '}))
        self.assertIsNone(crm_source({'T6_CRM_SHEET_ID': 'synthetic'}))  # the worker warns at startup

    def test_sheet_source_reads_with_the_readonly_scope(self) -> None:
        from t6.studios.config import crm_source
        from test_drive_sheets import SheetsHttp, account
        http = SheetsHttp()
        http.tab_rows = {'Log': [list(HEADER)]}
        with tempfile.NamedTemporaryFile('w', suffix='.json') as key, patch('t6.integrations.google.http.UrllibHttp', lambda: http), \
                patch('t6.integrations.google.http.ServiceAccount.from_json', lambda _: account()):
            key.write('{}')
            key.flush()
            source = crm_source({'T6_CRM_SHEET_ID': 'synthetic-crm', 'GOOGLE_APPLICATION_CREDENTIALS': key.name})
            assert source is not None
            self.assertEqual(source.workbook, 'synthetic-crm')
            self.assertEqual(source.tabs()['Log'], (HEADER,))
        self.assertEqual(http.scopes, ['https://www.googleapis.com/auth/spreadsheets.readonly'])
        self.assertEqual(http.ids, ['synthetic-crm'])
