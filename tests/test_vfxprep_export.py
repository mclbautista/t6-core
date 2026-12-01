"""`vfxprep export` and the rename read-back (#789, spec #771), with in-memory fakes for the sheet and the CSV store."""
import json
import unittest
from collections.abc import Mapping, Sequence

from test_person import MemoryRegistry
from t6.person import People
from t6.preview import PreviewTokens
from t6.verbs import Done, Refused
from t6.vfxprep_export import SheetError, export_cut, parse_csv, read_rename_sheet, rename_plan
from t6.vfxprep_plan import Plan, ResolveState

T0 = 1_800_000_000.0
KEY_A, KEY_B = 'Cut v12 | PL01 | 01:00:10:00', 'Cut v12 | PL01 | 01:00:20:00'
STAMP_A, STAMP_B = 't6t_' + 'a' * 32, 't6t_' + 'b' * 32
NAME_A, NAME_B = 'A010_CLEANUP_remove-wire_PL01', 'A020_MISC_phone-screen_PL01'


class FakeSheets:
    """Creates sheets and reads tabs; it keeps every call, and the show's own tracker is a sheet T6 did not create."""

    def __init__(self) -> None:
        self.sheets: dict[str, dict[str, list[list[str]]]] = {'show-tracker': {'rename': [['h'], ['x']]}}
        self.calls: list[tuple[str, str]] = []
        self.error: str | None = None

    def create(self, title: str, tabs: Mapping[str, Sequence[Sequence[str]]]) -> tuple[str, str]:
        if self.error:
            raise SheetError(self.error)
        sheet_id = f'sheet{len(self.sheets)}'
        self.sheets[sheet_id] = {tab: [list(r) for r in rows] for tab, rows in tabs.items()}
        self.calls.append(('create', sheet_id))
        return sheet_id, f'https://sheets.example.invalid/{sheet_id}'

    def read_tab(self, sheet_id: str, tab: str) -> list[list[str]]:
        self.calls.append(('read', sheet_id))
        return self.sheets[sheet_id][tab]


class FakeFiles:
    def __init__(self) -> None:
        self.files: dict[str, str] = {}

    def put(self, package: str, name: str, text: str) -> str:
        self.files[name] = text
        return f'/turnover/{package}/{name}'


def state() -> ResolveState:
    report = {'outcome': 'done', 'result': {'state': {'main_timeline': 'Cut v12', 'frame_rate': 24, 'start_timecode': '01:00:00:00', 'markers': [], 'tracks': [],
                                                   'timelines': [{'name': NAME_A, 'stamp': STAMP_A}, {'name': NAME_B, 'stamp': STAMP_B}]}}}
    parsed = ResolveState.from_report(report)
    assert isinstance(parsed, ResolveState)
    return parsed


class ExportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.registry = MemoryRegistry()
        self.addCleanup(self.registry.db.close)
        self.registry._clock = lambda: T0
        with self.registry._transaction() as db:
            for person in ('owner', 'editor'):
                db.execute("INSERT INTO persons VALUES (?, 'staff', '[]', '[]', NULL, 0, 1)", (person,))
            db.execute("INSERT INTO person_permissions VALUES ('owner', 'admin')")
            db.execute("INSERT INTO projects VALUES ('proj', 1, 'SHOW', 'SHOW', 'in', 0)")
            db.execute("INSERT INTO deliverables VALUES ('cut', 'proj', 'FTR', NULL, NULL, NULL)")
            db.execute("INSERT INTO packages VALUES ('k1', 'cut', 'vfx_prep', 'owner', 'Vendor', 'editor', NULL, '{}', '[]', 'prepared', NULL, 1)")
            db.execute("INSERT INTO media_locations VALUES ('media', 'proj', 'proj', 'resolve-project', 'x', 'resolve-project', 1, NULL)")
            for n, (code, cat, task, start, stamp, name, key) in enumerate((('A010', 'CLEANUP', 'remove wire', '01:00:10:00', STAMP_A, NAME_A, KEY_A),
                                                                           ('A020', 'MISC', 'phone screen', '01:00:20:00', STAMP_B, NAME_B, KEY_B))):
                db.execute('INSERT INTO vfx_shots VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?)', (f't6f_{n:032x}', 'k1', code, cat, task, start, start.replace(':10:', ':14:'), n, 'nested'))
                db.execute("INSERT INTO timelines (id, project_id, resolve_media_id, label) VALUES (?, 'proj', 'media', ?)", (stamp, name))
                db.execute('INSERT INTO vfx_plates VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)', (stamp, f't6f_{n:032x}', 'PL01', name, '[]', f'A00{n}C002', '00:00:05:00', '00:00:09:00', '4096x2160', 'Venice', key))
            db.execute("INSERT INTO vfx_shots VALUES ('t6f_" + 'c' * 32 + "', 'k1', 'A030', 'MISC', 'no plate yet', '01:00:30:00', '01:00:32:00', 0, 2, 'read')")
        self.people = People(self.registry, PreviewTokens('secret'))
        self.sheets, self.files = FakeSheets(), FakeFiles()

    def export(self, actor: str = 'owner'):  # type: ignore[no-untyped-def]
        return export_cut(self.people, 'k1', actor=actor, sheets=self.sheets, files=self.files)

    def test_writes_two_csvs_and_a_sheet_with_the_rename_and_the_fixed_tracker_tab(self) -> None:
        done = self.export()
        assert isinstance(done, Done)
        sheet = self.sheets.sheets[done.result['sheet_id']]
        self.assertEqual(sheet['tracker'][0], ['shot code', 'category', 'task', 'plate', 'record in', 'record out', 'OCF', 'source in', 'source out', 'timeline name'])
        self.assertEqual(sheet['tracker'][1], ['A010', 'CLEANUP', 'remove wire', 'PL01', '01:00:10:00', '01:00:14:00', 'A000C002', '00:00:05:00', '00:00:09:00', NAME_A])
        self.assertEqual(sheet['rename'][1], ['A010', 'CLEANUP', 'remove wire', 'PL01', NAME_A.replace('_', ','), KEY_A])
        self.assertEqual(set(done.result['csv']), {'full', 'rename'})
        self.assertEqual(parse_csv(self.files.files['vfxprep-rename.csv']), sheet['rename'])
        full = parse_csv(self.files.files['vfxprep-full.csv'])
        self.assertEqual((full[1][-3:], full[3][3]), (['4096x2160', 'Venice', KEY_A], ''))  # the shot with no plate still has a row
        self.assertIn(done.result['sheet_id'], VfxprepActivity(self.registry))

    def test_sheet_and_csv_round_trip_by_stable_key(self) -> None:
        done = self.export()
        assert isinstance(done, Done)
        edited = [list(r) for r in self.sheets.sheets[done.result['sheet_id']]['rename']]
        edited[1][4] = 'A010_CLEANUP_wire-removal_PL01'.replace('_', ',')
        self.sheets.sheets[done.result['sheet_id']]['rename'] = edited
        rows = read_rename_sheet(self.people, 'k1', done.result['sheet_id'], actor='owner', sheets=self.sheets)
        assert isinstance(rows, list)
        from_sheet = rename_plan(self.people, 'k1', rows, state(), actor='owner')
        assert isinstance(from_sheet, Plan)
        self.assertEqual(from_sheet.skipped, [KEY_B])
        self.assertEqual([(o['stamp'], o['to']) for o in from_sheet.operations if not o['to'].startswith('t6tmp_')], [(STAMP_A, 'A010_CLEANUP_wire-removal_PL01')])
        # the unedited CSV matches the unedited sheet: every plate keeps its name, nothing to do
        from_csv = rename_plan(self.people, 'k1', parse_csv(self.files.files['vfxprep-rename.csv'])[1:], state(), actor='owner')
        assert isinstance(from_csv, Plan)
        self.assertEqual((from_csv.operations, sorted(from_csv.skipped)), ([], [KEY_A, KEY_B]))

    def test_a_row_moved_in_the_sheet_still_finds_its_plate_by_key(self) -> None:
        done = self.export()
        assert isinstance(done, Done)
        rename = self.sheets.sheets[done.result['sheet_id']]['rename']
        rename[1][4], rename[2][4] = rename[2][4], rename[1][4]  # names swapped between the rows; keys stay with their rows
        rows = read_rename_sheet(self.people, 'k1', done.result['sheet_id'], actor='owner', sheets=self.sheets)
        assert isinstance(rows, list)
        plan = rename_plan(self.people, 'k1', list(reversed(rows)), state(), actor='owner')
        assert isinstance(plan, Plan)
        self.assertEqual({(o['stamp'], o['to']) for o in plan.operations if not o['to'].startswith('t6tmp_')}, {(STAMP_A, NAME_B), (STAMP_B, NAME_A)})

    def test_t6_never_writes_into_a_show_tracker(self) -> None:
        before = json.dumps(self.sheets.sheets['show-tracker'])
        done = self.export()
        assert isinstance(done, Done)
        # export only creates: its one sheet call is a create of a new id, and the show's tracker is untouched
        self.assertEqual(self.sheets.calls, [('create', done.result['sheet_id'])])
        self.assertNotEqual(done.result['sheet_id'], 'show-tracker')
        self.assertEqual(json.dumps(self.sheets.sheets['show-tracker']), before)
        # the port has no call that changes an existing sheet
        self.assertEqual({n for n in dir(FakeSheets) if not n.startswith('_') and callable(getattr(FakeSheets, n))}, {'create', 'read_tab'})
        # and a read-back of the tracker, or of any sheet export did not make for this Package, is refused
        refused = read_rename_sheet(self.people, 'k1', 'show-tracker', actor='owner', sheets=self.sheets)
        assert isinstance(refused, Refused)
        self.assertEqual(refused.rule, 'sheet')
        self.assertNotIn(('read', 'show-tracker'), self.sheets.calls)

    def test_refusals(self) -> None:
        for actor, rule in (('editor', 'no_grant'),):
            refused = self.export(actor)
            assert isinstance(refused, Refused)
            self.assertEqual(refused.rule, rule)
        self.assertEqual(self.sheets.calls, [])
        self.sheets.error = 'quota'
        refused = self.export()
        assert isinstance(refused, Refused)
        self.assertEqual((refused.rule, refused.reason), ('sheet', 'quota'))
        refused = export_cut(self.people, 'nope', actor='owner', sheets=self.sheets, files=self.files)
        assert isinstance(refused, Refused)
        self.assertEqual(refused.rule, 'package')
        refused = rename_plan(self.people, 'k1', [], state(), actor='editor')
        assert isinstance(refused, Refused)
        self.assertEqual(refused.rule, 'no_grant')

    def test_a_name_the_sheet_cannot_hold_is_refused(self) -> None:
        with self.registry._transaction() as db:
            db.execute("UPDATE vfx_plates SET timeline_name = 'A,B' WHERE timeline_id = ?", (STAMP_A,))
        refused = self.export()
        assert isinstance(refused, Refused)
        self.assertEqual(refused.rule, 'name')
        self.assertEqual(self.sheets.calls, [])


def VfxprepActivity(registry: MemoryRegistry) -> str:
    from t6.vfxprep import VfxprepReads
    return ' '.join(a['summary'] for a in VfxprepReads(registry).activity('k1') or [])


if __name__ == '__main__':
    unittest.main()
