"""vfxprep export and sheet (t6-core#789): the CSVs, the Google Sheet (a fake, never live Google), the round trip by stable key, grant and MCP."""
from __future__ import annotations

import csv
import io
import json
import os
import unittest
from contextlib import redirect_stderr, redirect_stdout
from typing import Any
from unittest.mock import patch

from cli_api_fake import client_patch
from t6.apps.cli import main
from t6.integrations.google.sheets import GoogleSheets, SheetsError
from t6.integrations.google.testing import FakeHttp, FakeSheets
from t6.apps.mcp import MCPServer
from t6.integrations.notion.testing import FakeNotion
from t6.verbs import VERBS, catalogue
from t6.deliverables.vfxprep.rules import FULL_HEADER, RENAME_TAB, TRACKER_HEADER, TRACKER_TAB, decode_sheet, rename_csv, rename_tab_rows, rows_to_csv, tracker_rows
from t6.deliverables.vfxprep.verbs import VfxPrepExportOutput, VfxPrepSheetOutput, _sheets
from test_person import MemoryRegistry

NOW = 1_800_000_000.0
PACKAGE = 't6k_' + 'a' * 32
OTHER = 't6k_' + 'b' * 32
SHOT_A, SHOT_B = 't6f_' + '1' * 32, 't6f_' + '2' * 32


def shot(code: str, task: str | None, plates: list[dict[str, Any]]) -> dict[str, Any]:
    return {'id': 't6f_' + code[-3:].ljust(32, '0'), 'code': code, 'category': 'cleanup', 'task': task, 'record_in': '01:00:10:00', 'record_out': '01:00:12:00',
            'marker_frame': 1, 'graphic_index': 3, 'state': 'nested', 'plates': plates}


def plate(name: str, key: str, track: str = 'PL01') -> dict[str, Any]:
    return {'timeline_id': 't6t_' + key[-3:].ljust(32, '0'), 'track_name': track, 'timeline_name': name, 'source_clips': ['A001'], 'ocf': 'A001_C002',
            'source_in': '01:00:00:00', 'source_out': '01:00:03:00', 'resolution': '4096x2160', 'camera': 'A', 'stable_key': key}


class PureTests(unittest.TestCase):
    shots = [shot('VFX_010', 'remove-wire', [plate('VFX_010_cleanup_remove-wire_PL01', 'MAIN|PL01|10')]),
             shot('VFX_020', None, [plate('VFX_020_cleanup_PL01', 'MAIN|PL01|20'), plate('VFX_020_cleanup_EL01', 'MAIN|EL01|20', 'EL01')])]

    def test_tracker_tab_has_the_fixed_columns_one_row_per_plate(self) -> None:
        rows = tracker_rows(self.shots)
        self.assertEqual(rows[0], ['shot code', 'category', 'task', 'plates', 'record in', 'record out', 'OCF', 'source in', 'source out', 'timeline name'])
        self.assertEqual(rows[0], TRACKER_HEADER)
        self.assertEqual(len(rows), 4)
        self.assertEqual(rows[1], ['VFX_010', 'cleanup', 'remove-wire', 'PL01', '01:00:10:00', '01:00:12:00', 'A001_C002', '01:00:00:00', '01:00:03:00',
                                   'VFX_010_cleanup_remove-wire_PL01'])

    def test_rename_tab_has_one_cell_per_name_part_and_the_key_last(self) -> None:
        rows = rename_tab_rows(self.shots)
        self.assertEqual(rows[0], ['name', 'stable_key'])
        self.assertEqual(rows[1], ['VFX', '010', 'cleanup', 'remove-wire', 'PL01', 'MAIN|PL01|10'])
        self.assertEqual(rows[2], ['VFX', '020', 'cleanup', 'PL01', 'MAIN|PL01|20'])

    def test_the_tab_and_the_csv_read_the_same_by_stable_key(self) -> None:
        expected = {'MAIN|PL01|10': 'VFX_010_cleanup_remove-wire_PL01', 'MAIN|PL01|20': 'VFX_020_cleanup_PL01', 'MAIN|EL01|20': 'VFX_020_cleanup_EL01'}
        self.assertEqual(decode_sheet(rows_to_csv(rename_tab_rows(self.shots))), expected)
        self.assertEqual(decode_sheet(rename_csv(self.shots)), expected)

    def test_full_csv_has_every_column_and_the_stable_key(self) -> None:
        from t6.deliverables.vfxprep.rules import full_csv
        rows = list(csv.reader(io.StringIO(full_csv(self.shots))))
        self.assertEqual(rows[0], FULL_HEADER)
        self.assertEqual({r[-1] for r in rows[1:]}, {'MAIN|PL01|10', 'MAIN|PL01|20', 'MAIN|EL01|20'})
        self.assertEqual(json.loads(rows[1][FULL_HEADER.index('source_clips')]), ['A001'])


class ExportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.registry = MemoryRegistry()
        self.registry._clock = lambda: NOW
        self.addCleanup(self.registry.db.close)
        with self.registry._transaction() as db:
            for person in ('owner', 'editor', 'outsider'):
                db.execute("INSERT INTO persons VALUES (?, 'staff', '[]', '[]', NULL, 0, 1)", (person,))
            db.execute("INSERT INTO person_permissions VALUES ('owner', 'admin')")
            db.execute('INSERT INTO deliverables VALUES (?, ?, ?, NULL, NULL, NULL)', ('t6v_x', 't6p_x', 'FTR'))
            for package in (PACKAGE, OTHER):
                db.execute("INSERT INTO packages VALUES (?, 't6v_x', 'vfx_prep', 'owner', 'x', 'owner', NULL, '{}', '[]', 'prepared', NULL, 1)", (package,))
        self.sheets = FakeSheets()
        self.add_shot(PACKAGE, 'VFX_010', 'remove-wire', [('PL01', 'VFX_010_cleanup_remove-wire_PL01', 'MAIN|PL01|10')])
        self.add_shot(PACKAGE, 'VFX_020', None, [('PL01', 'VFX_020_cleanup_PL01', 'MAIN|PL01|20'), ('EL01', 'VFX_020_cleanup_EL01', 'MAIN|EL01|20')])

    def add_shot(self, package: str, code: str, task: str | None, plates: list[tuple[str, str, str]]) -> None:
        from t6.ids import EntityKind, T6Id
        shot_id = str(T6Id.mint(EntityKind.VFX_SHOT))
        with self.registry._transaction() as db:
            db.execute("INSERT INTO vfx_shots (id, package_id, code, category, task, record_in, record_out, marker_frame, graphic_index, state) "
                       "VALUES (?, ?, ?, 'cleanup', ?, ?, '01:00:12:00', 1, 3, 'nested')", (shot_id, package, code, task, '01:00:' + code[-2:] + ':00'))
            for track, name, key in plates:
                db.execute("INSERT INTO vfx_plates (timeline_id, shot_id, track_name, timeline_name, source_clips, ocf, source_in, source_out, resolution, camera, stable_key) "
                           "VALUES (?, ?, ?, ?, '[\"A001\"]', 'A001_C002', '01:00:00:00', '01:00:03:00', '4096x2160', 'A', ?)",
                           (str(T6Id.mint(EntityKind.TIMELINE)), shot_id, track, name, key))

    def grant(self, person: str = 'editor', until: float = NOW + 3600) -> None:
        with self.registry._transaction() as db:
            db.execute('INSERT INTO vfxprep_grants (person_id, package_id, granted_by, granted_at, expires_at) VALUES (?, ?, ?, ?, ?)', (person, PACKAGE, 'owner', NOW, until))

    def command(self, actor: str, *args: str) -> dict[str, Any]:
        out = io.StringIO()
        env = {'T6_PREVIEW_SIGNING_KEY': 'test', 'T6_PERSON_ID': actor, 'T6_NOTION_TOKEN': 'x'}
        fake = FakeNotion()
        reset = _sheets.set(self.sheets)
        try:
            with patch.dict(os.environ, env, clear=True), patch('t6.projects.registry.SqliteProjectRegistry', return_value=self.registry), \
                 patch('t6.apps.cli._open_registry', return_value=self.registry), client_patch(lambda _token: fake.client()), \
                 redirect_stdout(out), redirect_stderr(io.StringIO()):
                main(list(args))
        finally:
            _sheets.reset(reset)
        return json.loads(out.getvalue())  # type: ignore[no-any-return]

    def export(self, actor: str = 'owner', *extra: str, key: str = 'k1', package: str = PACKAGE) -> dict[str, Any]:
        base = ('vfxprep', 'export', '--package', package, *extra)
        preview = self.command(actor, *base, '--idempotency-key', key)
        if preview['outcome'] != 'preview':
            return preview
        return self.command(actor, *base, '--idempotency-key', key, '--confirm', preview['token'])

    # -- export --------------------------------------------------------------------------------------------------------------

    def test_preview_changes_nothing_then_confirm_makes_the_sheet_and_returns_the_csvs(self) -> None:
        preview = self.command('owner', 'vfxprep', 'export', '--package', PACKAGE, '--idempotency-key', 'a')
        self.assertEqual(preview['outcome'], 'preview')
        self.assertEqual((preview['plan']['plates'], preview['plan']['sheet']['action']), (3, 'create'))
        self.assertEqual(self.sheets.calls, [])
        done = self.command('owner', 'vfxprep', 'export', '--package', PACKAGE, '--idempotency-key', 'a', '--confirm', preview['token'])
        self.assertEqual(done['outcome'], 'done', done)
        result = VfxPrepExportOutput.model_validate(done['result'])
        assert result.sheet is not None
        self.assertEqual((result.shots, result.plates, result.sheet.created), (2, 3, True))
        self.assertEqual(self.sheets.sheets[result.sheet.id][RENAME_TAB][0], ['name', 'stable_key'])
        self.assertEqual(self.sheets.sheets[result.sheet.id][TRACKER_TAB][0], TRACKER_HEADER)
        self.assertEqual(len(self.sheets.sheets[result.sheet.id][TRACKER_TAB]), 4)
        self.assertEqual(decode_sheet(result.rename_csv), decode_sheet(rows_to_csv(self.sheets.sheets[result.sheet.id][RENAME_TAB])))
        self.assertEqual(next(csv.reader(io.StringIO(result.full_csv))), FULL_HEADER)
        self.assertEqual(self.command('owner', 'vfxprep', 'activity', '--package', PACKAGE)['result']['entries'][0]['action'], 'vfxprep_export')

    def test_a_confirm_retry_with_the_same_key_does_not_make_a_second_sheet(self) -> None:
        first = self.export(key='same')
        again = self.command('owner', 'vfxprep', 'export', '--package', PACKAGE, '--idempotency-key', 'same')
        redo = self.command('owner', 'vfxprep', 'export', '--package', PACKAGE, '--idempotency-key', 'same', '--confirm', again['token'])
        self.assertEqual(redo, first)
        self.assertEqual(len(self.sheets.sheets), 1)

    def test_a_second_export_refreshes_the_same_sheet_and_says_it_replaces_edits(self) -> None:
        first = self.export(key='one')
        second = self.command('owner', 'vfxprep', 'export', '--package', PACKAGE, '--idempotency-key', 'two')
        self.assertEqual((second['plan']['sheet']['action'], second['plan']['sheet']['replaces_edits']), ('update', True))
        done = self.command('owner', 'vfxprep', 'export', '--package', PACKAGE, '--idempotency-key', 'two', '--confirm', second['token'])
        self.assertEqual((done['result']['sheet']['id'], done['result']['sheet']['created']), (first['result']['sheet']['id'], False))
        self.assertEqual(len(self.sheets.sheets), 1)

    def test_csv_only_export_touches_no_google(self) -> None:
        done = self.export('owner', '--sheet', 'false')
        self.assertEqual(done['outcome'], 'done', done)
        self.assertIsNone(done['result']['sheet'])
        self.assertEqual(self.sheets.calls, [])
        self.assertEqual(len(decode_sheet(done['result']['rename_csv'])), 3)

    def test_share_with_gives_the_listed_people_edit_access(self) -> None:
        done = self.export('owner', '--share-with', 'ed@example.com', 'ann@example.com')
        sheet = done['result']['sheet']['id']
        self.assertEqual(self.sheets.shared, [(sheet, 'ed@example.com', 'writer'), (sheet, 'ann@example.com', 'writer')])
        self.assertEqual(self.export('owner', '--share-with', 'nobody', key='k2')['rule'], 'input')

    def test_no_grant_stops_preview_and_confirm_and_a_live_grant_allows_it(self) -> None:
        refused = self.command('editor', 'vfxprep', 'export', '--package', PACKAGE)
        self.assertEqual((refused['outcome'], refused['rule']), ('refused', 'no_grant'))
        self.assertEqual(self.sheets.calls, [])
        self.grant()
        self.assertEqual(self.export('editor', key='g')['outcome'], 'done')
        self.assertEqual(self.export('outsider', key='h')['rule'], 'no_grant')
        with self.registry._transaction() as db:
            db.execute('UPDATE vfxprep_grants SET expires_at = ?', (NOW - 1,))
        self.assertEqual(self.export('editor', key='i')['rule'], 'no_grant')

    def test_a_grant_on_one_package_does_not_open_another(self) -> None:
        self.grant()
        self.add_shot(OTHER, 'VFX_030', None, [('PL01', 'VFX_030_cleanup_PL01', 'MAIN|PL01|30')])
        self.assertEqual(self.export('editor', package=OTHER)['rule'], 'no_grant')

    def test_refusals(self) -> None:
        self.assertEqual(self.command('owner', 'vfxprep', 'export', '--package', 't6k_none')['rule'], 'package')
        empty = 't6k_' + 'c' * 32
        with self.registry._transaction() as db:
            db.execute("INSERT INTO packages VALUES (?, 't6v_x', 'vfx_prep', 'owner', 'x', 'owner', NULL, '{}', '[]', 'prepared', NULL, 1)", (empty,))
        self.assertEqual(self.command('owner', 'vfxprep', 'export', '--package', empty)['rule'], 'nothing_to_export')
        self.sheets_off = _sheets.set(None)
        try:
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop('GOOGLE_APPLICATION_CREDENTIALS', None)
                self.assertEqual(self.command_without_sheets('owner', 'vfxprep', 'export', '--package', PACKAGE)['rule'], 'config')
        finally:
            _sheets.reset(self.sheets_off)

    def command_without_sheets(self, actor: str, *args: str) -> dict[str, Any]:
        sheets, self.sheets = self.sheets, None  # type: ignore[assignment]
        try:
            with patch('t6.deliverables.vfxprep.verbs._sheets_client', return_value=None):
                return self.command(actor, *args)
        finally:
            self.sheets = sheets

    def test_a_google_failure_is_refused_and_a_retry_reuses_the_sheet_already_made(self) -> None:
        self.sheets.fail_next(0)
        preview = self.command('owner', 'vfxprep', 'export', '--package', PACKAGE, '--idempotency-key', 'r')
        original = self.sheets.replace_tab
        calls = {'n': 0}

        def flaky(spreadsheet: str, tab: str, rows: Any) -> None:
            calls['n'] += 1
            if calls['n'] == 1:
                raise SheetsError('boom')
            original(spreadsheet, tab, rows)
        self.sheets.replace_tab = flaky  # type: ignore[method-assign]
        failed = self.command('owner', 'vfxprep', 'export', '--package', PACKAGE, '--idempotency-key', 'r', '--confirm', preview['token'])
        self.assertEqual((failed['outcome'], failed['rule']), ('refused', 'google'))
        again = self.command('owner', 'vfxprep', 'export', '--package', PACKAGE, '--idempotency-key', 'r2')
        done = self.command('owner', 'vfxprep', 'export', '--package', PACKAGE, '--idempotency-key', 'r2', '--confirm', again['token'])
        self.assertEqual(done['outcome'], 'done', done)
        self.assertEqual(len(self.sheets.sheets), 1)
        self.assertFalse(done['result']['sheet']['created'])

    def test_t6_never_writes_a_sheet_it_did_not_make(self) -> None:
        self.sheets.add_foreign('show-tracker', 'Shots', [['Shot', 'Status'], ['VFX_010', 'wip']])
        self.export()
        self.assertEqual(self.sheets.sheets['show-tracker'], {'Shots': [['Shot', 'Status'], ['VFX_010', 'wip']]})
        self.assertTrue(all(spreadsheet != 'show-tracker' for call, spreadsheet in self.sheets.calls if call in ('replace_tab', 'share')))
        with self.registry._transaction() as db:
            self.assertEqual([r[0] for r in db.execute('SELECT spreadsheet_id FROM vfxprep_sheets')], ['fake-sheet-2'])
        self.assertNotIn('sheet_id', VfxPrepExportInput_fields())

    # -- sheet ---------------------------------------------------------------------------------------------------------------

    def test_sheet_reads_back_edits_by_stable_key(self) -> None:
        done = self.export()
        sheet = done['result']['sheet']['id']
        self.sheets.edit(sheet, RENAME_TAB, 1, ['VFX', '010', 'cleanup', 'rig-removal', 'PL01', 'MAIN|PL01|10'])
        out = self.command('editor', 'vfxprep', 'sheet', '--package', PACKAGE)
        self.assertEqual(out['outcome'], 'done', out)
        read = VfxPrepSheetOutput.model_validate(out['result'])
        self.assertEqual(read.changed, 1)
        changed = [r for r in read.rows if r.changed]
        self.assertEqual([(r.stable_key, r.name, r.current_name) for r in changed], [('MAIN|PL01|10', 'VFX_010_cleanup_rig-removal_PL01', 'VFX_010_cleanup_remove-wire_PL01')])
        self.assertEqual((read.unknown_keys, read.missing_keys), ([], []))
        self.assertEqual(decode_sheet(read.csv)['MAIN|PL01|10'], 'VFX_010_cleanup_rig-removal_PL01')
        self.assertEqual(read.url, done['result']['sheet']['url'])

    def test_sheet_reports_unknown_and_missing_keys_and_the_split_form(self) -> None:
        sheet = self.export()['result']['sheet']['id']
        tab = self.sheets.sheets[sheet][RENAME_TAB]
        self.assertEqual(tab[3][-1], 'MAIN|PL01|20')  # plates sort by track: EL01 (row 2) then PL01 (row 3)
        tab[3] = ['VFX_020_cleanup_PL01', 'MAIN|PL01|20']  # the joined form reads the same
        del tab[2]
        tab.append(['X', 'other', 'MAIN|PL01|99'])
        read = self.command('owner', 'vfxprep', 'sheet', '--package', PACKAGE)['result']
        self.assertEqual((read['changed'], read['unknown_keys'], read['missing_keys']), (0, ['MAIN|PL01|99'], ['MAIN|EL01|20']))

    def test_sheet_refusals(self) -> None:
        self.assertEqual(self.command('owner', 'vfxprep', 'sheet', '--package', PACKAGE)['rule'], 'no_sheet')
        sheet = self.export()['result']['sheet']['id']
        self.sheets.sheets[sheet][RENAME_TAB][0] = ['wrong']
        self.assertEqual(self.command('owner', 'vfxprep', 'sheet', '--package', PACKAGE)['rule'], 'sheet_format')
        self.sheets.fail_next()
        self.assertEqual(self.command('owner', 'vfxprep', 'sheet', '--package', PACKAGE)['rule'], 'google')
        self.assertEqual(self.command('owner', 'vfxprep', 'sheet', '--package', 't6k_none')['rule'], 'package')
        self.sheets.sheets[sheet][RENAME_TAB][0] = ['name', 'stable_key']
        self.assertEqual(self.command('outsider', 'vfxprep', 'sheet', '--package', PACKAGE)['outcome'], 'done')

    def test_the_sheet_csv_feeds_rename(self) -> None:
        """The CSV `sheet` returns is what `vfxprep rename` decodes: same codec, same keys."""
        sheet = self.export()['result']['sheet']['id']
        self.sheets.edit(sheet, RENAME_TAB, 3, ['VFX', '020', 'grade', 'PL01', 'MAIN|PL01|20'])
        out = self.command('owner', 'vfxprep', 'sheet', '--package', PACKAGE)
        self.assertEqual(out['outcome'], 'done', out)
        read = out['result']
        self.assertEqual(decode_sheet(read['csv'])['MAIN|PL01|20'], 'VFX_020_grade_PL01')

    # -- catalogue and MCP ---------------------------------------------------------------------------------------------------

    def test_export_is_a_write_and_sheet_is_a_read_only_tool(self) -> None:
        group = {v['verb']: v for v in catalogue() if v['noun'] == 'vfxprep'}
        self.assertFalse(group['export']['read_only'])
        self.assertTrue(group['sheet']['read_only'])
        tools = {t['name'] for t in MCPServer(None).tools()}
        self.assertIn('vfxprep__sheet', tools)
        self.assertNotIn('vfxprep__export', tools)
        self.assertTrue(all(e.output_model for e in VERBS if e.noun == 'vfxprep'))


def VfxPrepExportInput_fields() -> set[str]:
    from t6.deliverables.vfxprep.verbs import VfxPrepExportInput
    return set(VfxPrepExportInput.model_fields)


class GoogleSheetsAdapterTests(unittest.TestCase):
    """The real adapter over a fake transport: requests are shaped right, and nothing leaves the process."""

    class Account:
        token_uri = 'https://oauth2.example/token'

        def assertion(self, now: float, scope: str) -> str:
            return 'signed:' + scope

    def setUp(self) -> None:
        self.http = FakeHttp()
        self.http.answer('POST', 'https://oauth2.example/token', 200, {'access_token': 'tok', 'expires_in': 3600})
        self.sheets = GoogleSheets(self.Account(), self.http)  # type: ignore[arg-type]

    def test_create_replace_read_share(self) -> None:
        base = 'https://sheets.googleapis.com/v4/spreadsheets'
        self.http.answer('POST', base, 200, {'spreadsheetId': 'S1', 'spreadsheetUrl': 'https://sheets.example.test/S1'})
        self.assertEqual(self.sheets.create('T', ['rename', 'tracker']), ('S1', 'https://sheets.example.test/S1'))
        body = json.loads(self.http.calls[1].body)
        self.assertEqual([s['properties']['title'] for s in body['sheets']], ['rename', 'tracker'])
        self.assertEqual(self.http.calls[1].headers['Authorization'], 'Bearer tok')
        self.http.answer('POST', f"{base}/S1/values/%27rename%27:clear", 200, {})
        self.http.answer('PUT', f"{base}/S1/values/'rename'!A1", 200, {})
        self.sheets.replace_tab('S1', 'rename', [['name', 'stable_key'], ['A', 'B', 'k']])
        put = self.http.calls[-1]
        self.assertEqual((put.method, json.loads(put.body)['values']), ('PUT', [['name', 'stable_key'], ['A', 'B', 'k']]))
        self.assertIn('valueInputOption=RAW', put.url)
        self.http.answer('GET', f"{base}/S1/values/%27rename%27", 200, {'values': [['name', 'stable_key'], ['A', 'B', 'k']]})
        self.assertEqual(self.sheets.read_tab('S1', 'rename'), [['name', 'stable_key'], ['A', 'B', 'k']])
        self.http.answer('POST', 'https://www.googleapis.com/drive/v3/files/S1/permissions', 200, {})
        self.sheets.share('S1', 'ed@example.com')
        self.assertEqual(json.loads(self.http.calls[-1].body), {'type': 'user', 'role': 'writer', 'emailAddress': 'ed@example.com'})

    def test_failures_are_sheets_errors(self) -> None:
        with self.assertRaises(SheetsError):
            self.sheets.create('T', ['rename'])  # no recorded answer: 404
        self.http.fail(OSError('down'))
        with self.assertRaises(SheetsError):
            GoogleSheets(self.Account(), self.http).read_tab('S1', 'rename')  # type: ignore[arg-type]


if __name__ == '__main__':
    unittest.main()
