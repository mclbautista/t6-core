"""`vfxprep export` and `vfxprep sheet` (spec #771, #789): the CSVs, and the Google Sheet the assistant editors rename in.

`export` is a write behind the same grant as the Resolve writes (`no_grant`, #781): it makes (or refreshes) the Google Sheet of a Package, and
returns the full CSV and the rename sheet CSV. The Sheet has two tabs: `rename` (name parts in cells, the stable key last) and `tracker` (the
fixed columns). t6 makes that Spreadsheet itself and records its id (`vfxprep_sheets`); it only ever writes a Spreadsheet it recorded, so a
show's own tracker is never touched. Export has no gate: it reads t6's own tables, not Resolve. A second export replaces both tabs of the
recorded Sheet; it asks first (preview) and says so in the plan.
`sheet` reads the `rename` tab back, as the rename sheet CSV that `vfxprep rename` takes, by stable key, and shows what changed. It writes nothing.
Google calls run outside the database transaction. The Spreadsheet is recorded the moment it is made, so a retry of a failed confirm reuses it.
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from t6 import verbflow
from t6.integrations.google.sheets import Sheets, SheetsError, configured_sheets as _configured
from t6.persons.person import People
from t6.preview import PreviewTokens
from t6.projects.registry.sqlite import SqliteProjectRegistry, _audit
from t6.verbs import Outcome, Refused
from t6.deliverables.vfxprep.vfxprep import VfxPrepStore
from t6.deliverables.vfxprep.rules import (RENAME_TAB, TRACKER_TAB, SheetError, decode_sheet, encode_sheet, full_csv, rename_csv, rename_pairs, rename_tab_rows,
                              rows_to_csv, tracker_rows)


def configured_sheets(environ: Mapping[str, str]) -> Sheets | None:
    """The Google Sheets client from the service account key file, or None when it is not set. The gateway and apps never import `t6.integrations.google`; this module does."""
    return _configured(environ)


class VfxprepExport:
    def __init__(self, registry: SqliteProjectRegistry, tokens: PreviewTokens, people: People, sheets: Sheets | None = None) -> None:
        self.registry, self.tokens, self.people, self.sheets = registry, tokens, people, sheets
        self.store = VfxPrepStore(registry, tokens)

    def _recorded(self, package: str) -> tuple[str, str] | None:
        with self.registry._transaction() as db:
            row = db.execute('SELECT spreadsheet_id, url FROM vfxprep_sheets WHERE package_id = ?', (package,)).fetchone()
        return None if row is None else (row[0], row[1])

    # -- export --------------------------------------------------------------------------------------------------------

    def export(self, values: dict[str, Any], *, actor: str, idempotency_key: str | None = None, confirm: str | None = None) -> Outcome:
        """`values`: `package`; `sheet` (default true: make or refresh the Google Sheet); `share_with` (emails given edit access to the Sheet)."""
        package = values.get('package')
        share = values.get('share_with') or []
        if not isinstance(package, str) or not package.strip():
            return Refused(rule='input', reason='A package is required')
        if not isinstance(share, list) or any(not isinstance(e, str) or '@' not in e for e in share):
            return Refused(rule='input', reason='share_with must be a list of email addresses')
        want_sheet = values.get('sheet', True) is not False
        request = verbflow.begin(self.tokens, 'vfxprep export', actor, {**values, 'package': package, 'share_with': share, 'sheet': want_sheet},
                                 idempotency_key, confirm)
        if isinstance(request, Refused):
            return request
        refusal = self.people.vfxprep_write_refusal(actor, package)
        if refusal:
            return refusal
        with self.registry._transaction() as db:
            settled = verbflow.settle(db, self.tokens, request, replay_spent=True)
        if settled:
            return settled
        found = self.store.shots(package)
        if isinstance(found, Refused):
            return found
        shots = found['shots']
        plates = sum(len(s['plates']) for s in shots)
        if not plates:
            return Refused(rule='nothing_to_export', reason='The Package has no plates yet: mark and nest the shots first')
        if want_sheet and self.sheets is None:
            return Refused(rule='config', reason='The Google Sheets credential is not set; export with sheet=false for the CSVs only')
        recorded = self._recorded(package) if want_sheet else None
        plan = {'package': package, 'shots': len(shots), 'plates': plates, 'files': ['full.csv', 'rename.csv'],
                'sheet': None if not want_sheet else {'action': 'update' if recorded else 'create', 'url': recorded[1] if recorded else None,
                                                      'tabs': [RENAME_TAB, TRACKER_TAB], 'replaces_edits': recorded is not None, 'share_with': share}}
        if request.nonce is None:
            return verbflow.issue(self.tokens, request, plan)[0]
        sheet: dict[str, Any] | None = None
        if want_sheet:
            assert self.sheets is not None
            try:
                sheet = self._write_sheet(self.sheets, package, shots, share, actor)
            except SheetsError as error:
                return Refused(rule='google', reason=str(error))
        result = {'package_id': package, 'shots': len(shots), 'plates': plates, 'full_csv': full_csv(shots), 'rename_csv': rename_csv(shots), 'sheet': sheet}
        with self.registry._transaction() as db:
            settled = verbflow.settle(db, self.tokens, request, replay_spent=True)
            if settled:
                return settled
            if sheet:
                db.execute('UPDATE vfxprep_sheets SET exported_at = ? WHERE package_id = ?', (self.registry._clock(), package))
            _audit(db, package, 'vfxprep_export', actor, self.registry._clock(), None, {'shots': len(shots), 'plates': plates, 'sheet': sheet['url'] if sheet else None},
                   summary=f'vfxprep export: {plates} plates' + (' to the Google Sheet' if sheet else ''))
            return verbflow.finish(db, request, result)

    def _write_sheet(self, sheets: Sheets, package: str, shots: list[dict[str, Any]], share: list[str], actor: str) -> dict[str, Any]:
        recorded = self._recorded(package)
        created = recorded is None
        if recorded is None:
            spreadsheet, url = sheets.create(f'VFX prep {package}', [RENAME_TAB, TRACKER_TAB])
            with self.registry._transaction() as db:
                db.execute('INSERT OR IGNORE INTO vfxprep_sheets (package_id, spreadsheet_id, url, created_by, created_at) VALUES (?, ?, ?, ?, ?)',
                           (package, spreadsheet, url, actor, self.registry._clock()))
            recorded = self._recorded(package)
            assert recorded is not None
        spreadsheet, url = recorded
        sheets.replace_tab(spreadsheet, RENAME_TAB, rename_tab_rows(shots))
        sheets.replace_tab(spreadsheet, TRACKER_TAB, tracker_rows(shots))
        for email in share:
            sheets.share(spreadsheet, email)
        return {'id': spreadsheet, 'url': url, 'created': created, 'shared': share}

    # -- sheet ---------------------------------------------------------------------------------------------------------

    def sheet(self, package: str) -> dict[str, Any] | Refused:
        """Read the rename tab of the Package's Sheet. Writes nothing."""
        found = self.store.shots(package)
        if isinstance(found, Refused):
            return found
        recorded = self._recorded(package)
        if recorded is None:
            return Refused(rule='no_sheet', reason='This Package has no Google Sheet: run vfxprep export first')
        if self.sheets is None:
            return Refused(rule='config', reason='The Google Sheets credential is not set')
        try:
            cells = self.sheets.read_tab(recorded[0], RENAME_TAB)
        except SheetsError as error:
            return Refused(rule='google', reason=str(error))
        try:
            names = decode_sheet(rows_to_csv(cells))
        except SheetError as error:
            return Refused(rule='sheet_format', reason=str(error))
        current = {key: name for name, key in rename_pairs(found['shots'])}
        rows = [{'stable_key': key, 'name': name, 'current_name': current.get(key), 'changed': key in current and current[key] != name} for key, name in names.items()]
        return {'package_id': package, 'url': recorded[1], 'rows': rows, 'changed': sum(1 for r in rows if r['changed']),
                'unknown_keys': [k for k in names if k not in current], 'missing_keys': [k for k in current if k not in names],
                'csv': encode_sheet((name, key) for key, name in names.items())}

