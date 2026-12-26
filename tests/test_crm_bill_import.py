"""`t6 admin bills import PATH` loads the bills of Projects that already started (#993). Names and invoice numbers are made up."""
import contextlib
import io
import json
import os
import tempfile
import unittest
from datetime import date
from pathlib import Path
from typing import Any
from unittest.mock import patch

from t6.apps.cli import main
from t6.projects.registry import Registered, SqliteProjectRegistry
from t6.studios.bills import Bills
from t6.studios.entries import EntryRefused, Request

HEADER = 'project,bill,state,due_on,sent_on,paid_on,xero_invoice'


class ImportCase(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.db = self.folder / 'registry.sqlite'
        self.registry = SqliteProjectRegistry(self.db)
        self.bills = Bills(self.registry)
        self.night = self.project('night')
        self.harbor = self.project('harbor')
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop('T6_CRM_CARDS', None)
        os.environ.pop('T6_CRM_BILL_PAYMENT_DAYS', None)

    def project(self, key: str) -> str:
        made = self.registry.register(actor='test', idempotency_key=key)
        assert isinstance(made, Registered)
        return made.project.id

    def run_import(self, *rows: str, apply: bool = False, header: str = HEADER, encoding: str = 'utf-8') -> tuple[int, dict[str, Any]]:
        path = self.folder / 'bills.csv'
        path.write_text('\n'.join([header, *rows]) + '\n', encoding=encoding)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(['admin', 'bills', 'import', str(path), '--registry-db', str(self.db), *(['--apply'] if apply else [])])
        return code, json.loads(out.getvalue() or err.getvalue())

    def stored(self) -> list[tuple[Any, ...]]:
        with self.registry._transaction() as db:
            return db.execute('SELECT project_id, revision, kind, name, state, due, sent_on, paid_on, invoice, source '
                              'FROM crm_bill_versions ORDER BY rowid').fetchall()

    def good_rows(self) -> list[str]:
        return [f'{self.night},Down payment,paid,,2026-11-02,2026-11-20,INV-0001',
                f'{self.night},picture LOCK,sent,2026-11-25,2026-12-01,,',
                f'{self.night},Final delivery,waiting,,,,',
                f'{self.harbor},Extra edit,to_send,2026-12-30,,,']


class PreviewAndApplyTests(ImportCase):
    def test_the_preview_lists_each_project_with_its_bills_and_writes_nothing(self) -> None:
        code, report = self.run_import(*self.good_rows())
        self.assertEqual(code, 0)
        self.assertEqual((report['applied'], report['refused']), (False, []))
        self.assertEqual([(p['project'], [b['bill'] for b in p['bills']]) for p in report['projects']],
                         [(self.night, ['Down payment', 'Picture lock', 'Final delivery']), (self.harbor, ['Extra edit'])])
        self.assertEqual(report['projects'][0]['bills'][0],
                         {'row': 2, 'bill': 'Down payment', 'kind': 'down_payment', 'state': 'paid', 'due_on': None,
                          'sent_on': '2026-11-02', 'paid_on': '2026-11-20', 'xero_invoice': 'INV-0001'})
        self.assertEqual(self.stored(), [])

    def test_apply_writes_each_bill_with_a_first_version_that_says_it_was_imported(self) -> None:
        code, report = self.run_import(*self.good_rows(), apply=True)
        self.assertEqual((code, report['applied']), (0, True))
        self.assertEqual(self.stored(), [
            (self.night, 1, 'down_payment', 'Down payment', 'paid', None, '2026-11-02', '2026-11-20', 'INV-0001', 'import'),
            (self.night, 1, 'picture_lock', 'Picture lock', 'sent', '2026-11-25', '2026-12-01', None, None, 'import'),
            (self.night, 1, 'final_delivery', 'Final delivery', 'waiting', None, None, None, None, 'import'),
            (self.harbor, 1, 'other', 'Extra edit', 'to_send', '2026-12-30', None, None, None, 'import')])
        self.assertEqual([b.sent_on for b in self.bills.current(self.night)], [date(2026, 11, 2), date(2026, 12, 1), None])

    def test_a_project_not_in_the_file_gets_no_bills(self) -> None:
        self.run_import(f'{self.night},Extra edit,waiting,,,,', apply=True)
        self.assertEqual(self.bills.current(self.harbor), [])

    def test_a_named_bill_is_the_one_a_stage_would_make_so_there_is_no_second_one(self) -> None:
        self.run_import(f'{self.night},  down   PAYMENT ,waiting,,,,', apply=True)
        with self.assertRaises(EntryRefused) as refused:
            self.bills.add(self.night, kind='down_payment', name=None, due=None, actor='test', source='api',
                           request=Request('again', 'again'))
        self.assertEqual(refused.exception.rule, 'duplicate')

    def test_a_later_change_keeps_the_paid_date(self) -> None:
        self.run_import(f'{self.night},Down payment,paid,,,2026-11-20,', apply=True)
        (bill,) = self.bills.current(self.night)
        self.bills.update(bill.bill_id, seen=1, invoice='INV-0002', actor='test', source='api', request=Request('k', 'f'))
        self.assertEqual([row[7] for row in self.stored()], ['2026-11-20', '2026-11-20'])

    def test_a_spreadsheet_export_with_a_byte_order_mark_and_empty_rows_is_read(self) -> None:
        code, report = self.run_import(',,,,,,', f'{self.night},Extra edit,waiting,,,,', '', encoding='utf-8-sig', apply=True)
        self.assertEqual((code, report['applied'], report['projects'][0]['bills'][0]['row']), (0, True, 3))


class RefusalTests(ImportCase):
    def refused(self, *rows: str, **kwargs: Any) -> list[tuple[int, str]]:
        """The refused rows of an --apply that also holds one good row, which must not be written."""
        before = self.stored()
        code, report = self.run_import(f'{self.harbor},Good one,waiting,,,,', *rows, apply=True, **kwargs)
        self.assertEqual((code, report['applied']), (1, False), report)
        self.assertEqual(self.stored(), before)
        return [(r['row'], r['reason']) for r in report['refused']]

    def test_a_second_run_is_refused_and_adds_nothing(self) -> None:
        self.run_import(*self.good_rows(), apply=True)
        before = self.stored()
        code, report = self.run_import(*self.good_rows(), apply=True)
        self.assertEqual((code, report['applied']), (1, False))
        self.assertEqual([(r['row'], r['reason']) for r in report['refused']],
                         [(row, 'This Project already has bills') for row in (2, 3, 4, 5)])
        self.assertEqual(self.stored(), before)

    def test_a_project_whose_only_bill_was_removed_still_has_bills(self) -> None:
        self.run_import(f'{self.night},Extra edit,waiting,,,,', apply=True)
        (bill,) = self.bills.current(self.night)
        self.bills.update(bill.bill_id, seen=1, remove=True, actor='test', source='api', request=Request('k', 'f'))
        self.assertEqual(self.refused(f'{self.night},Extra edit,waiting,,,,'), [(3, 'This Project already has bills')])

    def test_each_bad_row_is_refused_with_its_row_number_and_reason(self) -> None:
        self.assertEqual(self.refused(
            't6p_nobody,Extra edit,waiting,,,,',
            f'{self.night},Extra edit,to_send,2026-02-30,,,',
            f'{self.night},Extra edit,sent,,20261201,,',
            f'{self.night},Extra edit,to_send,,,,',
            f'{self.night},Extra edit,sent,2026-12-01,,,',
            f'{self.night},Extra edit,paid,,2026-12-01,,',
            f'{self.night},Extra edit,billed,,,,',
            f'{self.night},Extra edit,waiting,2026-12-01,,,',
            f'{self.night},,waiting,,,,',
            f'{self.night},{"x" * 101},waiting,,,,',
            f'{self.night},Extra edit,waiting',
        ), [
            (3, 'Unknown Project'),
            (4, 'due_on is not a yyyy-mm-dd date'),
            (5, 'sent_on is not a yyyy-mm-dd date'),
            (6, 'to_send needs due_on'),
            (7, 'sent needs sent_on'),
            (8, 'paid needs paid_on'),
            (9, 'Unknown state; use waiting, to_send, sent or paid'),
            (10, 'A waiting bill has no due_on'),
            (11, 'A bill needs a name'),
            (12, 'The name is too long (at most 100 characters)'),
            (13, 'The row has 3 columns, not 7'),
        ])

    def test_two_rows_of_one_named_bill_are_refused(self) -> None:
        self.assertEqual(self.refused(f'{self.night},Picture lock,waiting,,,,', f'{self.night},picture lock,waiting,,,,'),
                         [(4, 'Row 3 is already the picture lock bill of this Project')])

    def test_a_file_with_another_header_writes_nothing(self) -> None:
        code, report = self.run_import(f'{self.night},Extra edit,waiting,,,', apply=True, header=HEADER.rsplit(',', 1)[0])
        self.assertEqual(code, 2)
        self.assertIn('header', report['error'])
        self.assertEqual(self.stored(), [])

    def test_a_missing_file_or_database_is_an_error_and_makes_no_database(self) -> None:
        for path, db in ((self.folder / 'none.csv', self.db), (self.folder / 'none.csv', self.folder / 'none.sqlite')):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertEqual(main(['admin', 'bills', 'import', str(path), '--registry-db', str(db)]), 2)
            self.assertIn('error', json.loads(err.getvalue()))
        self.assertFalse((self.folder / 'none.sqlite').exists())


if __name__ == '__main__':
    unittest.main()
