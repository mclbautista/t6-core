"""`vfxprep export` and the rename read-back (#789, spec #771).

`export` writes the full CSV, the rename sheet CSV and a new Google Sheet with two tabs: `rename` (name parts in cells, then the name with `_`
written as `,`, then the stable key as the last cell) and the fixed `tracker` tab. `rename` reads an edited sheet or CSV back and matches by the
stable key only (`plan_renames`).

T6 never writes into a show's own tracker. The sheet port has no write method for an existing sheet: it can create a new sheet and read a tab,
nothing else, so a sheet T6 did not create cannot be changed through it. `export` records the id of the sheet it created in the Package's audit,
and `rename` reads only a sheet recorded there for the same Package (a show's own tracker is refused with rule `sheet`). The real Google adapter
is not written yet; it must implement `SheetPort` with a create call and a values read, and no update call.
"""
from __future__ import annotations

import csv
import io
import json
from collections.abc import Mapping, Sequence
from typing import Any, Protocol

from t6.domain.vfxprep_rules import VfxprepRuleError, encode_row, parse_key
from t6.package import gate_refusal
from t6.person import People
from t6.verbs import Done, Outcome, Refused
from t6.vfxprep import VfxprepReads
from t6.vfxprep_plan import Plan, ResolveState, plan_renames

RENAME_TAB = 'rename'
TRACKER_TAB = 'tracker'
RENAME_HEADER = ('shot', 'category', 'task', 'track', 'name', 'stable key')
TRACKER_HEADER = ('shot code', 'category', 'task', 'plate', 'record in', 'record out', 'OCF', 'source in', 'source out', 'timeline name')
FULL_HEADER = (*TRACKER_HEADER, 'resolution', 'camera', 'stable key')


class SheetError(Exception):
    """The sheet could not be created or read."""


class SheetPort(Protocol):
    """Creates new sheets and reads tabs. Deliberately no way to write to an existing sheet."""

    def create(self, title: str, tabs: Mapping[str, Sequence[Sequence[str]]]) -> tuple[str, str]:
        """A new sheet holding `tabs` (name to rows); returns its id and its URL."""
        ...

    def read_tab(self, sheet_id: str, tab: str) -> Sequence[Sequence[str]]: ...


class CsvStore(Protocol):
    def put(self, package: str, name: str, text: str) -> str:
        """Keep `text` as `name` for the Package; returns where it is."""
        ...


def _csv(rows: Sequence[Sequence[str]]) -> str:
    out = io.StringIO()
    csv.writer(out, lineterminator='\n').writerows(rows)
    return out.getvalue()


def parse_csv(text: str) -> list[list[str]]:
    return [row for row in csv.reader(io.StringIO(text)) if row]


def _rows(shots: Sequence[Mapping[str, Any]]) -> tuple[list[list[str]], list[list[str]], list[list[str]]]:
    """(rename rows, tracker rows, full rows), each with its header, one row per plate and one per shot with no plate."""
    rename, tracker, full = [list(RENAME_HEADER)], [list(TRACKER_HEADER)], [list(FULL_HEADER)]
    for shot in shots:
        head = [shot['shot_code'], shot['category'], shot['task']]
        plates = shot['plates'] or [None]
        for plate in plates:
            if plate is None:
                row = [*head, '', shot['record_in'], shot['record_out'], '', '', '', '']
                tracker.append(row)
                full.append([*row, '', '', ''])
                continue
            key = parse_key(plate['stable_key'])
            rename.append(encode_row(plate['timeline_name'], key, [*head, plate['track_name']]))
            row = [*head, plate['track_name'], shot['record_in'], shot['record_out'], plate['ocf'] or '', plate['source_in'] or '', plate['source_out'] or '', plate['timeline_name']]
            tracker.append(row)
            full.append([*row, plate['resolution'] or '', plate['camera'] or '', plate['stable_key']])
    return rename, tracker, full


def _guard(people: People, package: str, actor: str) -> tuple[dict[str, Any], VfxprepReads] | Refused:
    reads = VfxprepReads(people.registry)
    found = reads.get(package)
    if not found:
        return Refused(rule='package', reason='vfx_prep Package not found')
    if refusal := people.vfxprep_write_refusal(actor, package):
        return refusal
    if refusal := gate_refusal(found['checklist'], 'pipeline'):
        return refusal
    return found, reads


def export_cut(people: People, package: str, *, actor: str, sheets: SheetPort, files: CsvStore) -> Outcome:
    """Write the CSVs and a new Google Sheet for the Package's shots, and record the sheet as this Package's."""
    guarded = _guard(people, package, actor)
    if isinstance(guarded, Refused):
        return guarded
    found, reads = guarded
    shots = reads.shots(package)
    if not shots or not any(s['plates'] for s in shots):
        return Refused(rule='state', reason='This Package has no plates to export')
    try:
        rename, tracker, full = _rows(shots)
    except VfxprepRuleError as error:
        return Refused(rule='name', reason=str(error))
    try:
        sheet_id, url = sheets.create(f'{package} vfxprep', {RENAME_TAB: rename, TRACKER_TAB: tracker})
        paths = {'full': files.put(package, 'vfxprep-full.csv', _csv(full)), 'rename': files.put(package, 'vfxprep-rename.csv', _csv(rename))}
    except SheetError as error:
        return Refused(rule='sheet', reason=str(error))
    result = {'package': package, 'sheet_id': sheet_id, 'sheet_url': url, 'csv': paths, 'plates': len(rename) - 1}
    with people.registry._transaction() as db:
        now = people.registry._clock()
        cursor = db.execute('INSERT INTO audit (project_id, action, actor, at, before, after) VALUES (?, ?, ?, ?, ?, ?)', (package, 'vfxprep_export', actor, now, json.dumps(None), json.dumps(result)))
        db.execute('INSERT INTO activity (project_id, subject_id, at, actor, action, summary, audit_id) VALUES (?, ?, ?, ?, ?, ?, ?)',
                   (found['project_id'], package, now, actor, 'vfxprep_export', f'Exported {result["plates"]} plates to sheet {sheet_id} and {paths["full"]}, {paths["rename"]}', cursor.lastrowid))
    return Done(result=result)


def _exported_sheets(people: People, package: str) -> set[str]:
    with people.registry._transaction() as db:
        rows = db.execute("SELECT after FROM audit WHERE project_id = ? AND action = 'vfxprep_export'", (package,)).fetchall()
    return {json.loads(after)['sheet_id'] for (after,) in rows}


def read_rename_sheet(people: People, package: str, sheet_id: str, *, actor: str, sheets: SheetPort) -> list[list[str]] | Refused:
    """The rows of the `rename` tab, header dropped, of a sheet `export` made for this Package; any other sheet is refused."""
    guarded = _guard(people, package, actor)
    if isinstance(guarded, Refused):
        return guarded
    if sheet_id not in _exported_sheets(people, package):
        return Refused(rule='sheet', reason='Not a sheet T6 exported for this Package; T6 reads back only its own export')
    try:
        return [list(row) for row in sheets.read_tab(sheet_id, RENAME_TAB)][1:]
    except SheetError as error:
        return Refused(rule='sheet', reason=str(error))


def rename_plan(people: People, package: str, rows: Sequence[Sequence[str]], state: ResolveState, *, actor: str) -> Plan | Refused:
    """Plan the renames of the edited rows (from the sheet or the CSV, header dropped) against the Package's plates, by stable key only."""
    guarded = _guard(people, package, actor)
    if isinstance(guarded, Refused):
        return guarded
    _, reads = guarded
    plates = [plate for shot in reads.shots(package) or [] for plate in shot['plates']]
    return plan_renames(rows, plates, state)


__all__ = ['CsvStore', 'SheetError', 'SheetPort', 'export_cut', 'parse_csv', 'read_rename_sheet', 'rename_plan']
