"""Import and Refresh of the CRM Sheet's Log tab (#925), applied by the main worker as job kind `sheets.crm_log`.

The edge verifies the signed POST to `/webhook/sheets/crm` and queues its JSON body unchanged:

    {"id": "<unique per click>", "email": "<clicker's Google email>", "action": "import" | "refresh"}

The job reads the tab itself and finds rows by the Apps Script's hidden `Row key`. Import applies the rows that carry one; each gets
its result, and a row that cannot go in stays as typed with the reason. A row edited against an outdated revision is refused.
Refresh shows the current version of every row the person has not edited, and adds the entries that are not in the tab.
The actor is `sheet:<email>`. A redelivered job writes nothing twice: a `Row key` makes one entry, and an unchanged row makes no version.
"""
from __future__ import annotations

import re
import uuid
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import date, datetime, timedelta
from typing import Any, Protocol

from t6.domain.events import JsonValue
from t6.drives.sheets import SheetSource
from t6.projects.registry.sqlite import SqliteProjectRegistry
from t6.studios.entries import CANCELLED, STALE, Entry, EntryRefused, LogEntries, Values
from t6.apps.worker.client import WorkerJob
from t6.apps.worker.runner import Handler
from t6.apps.worker.runner import Refused as JobRefused

KIND = 'sheets.crm_log'
TAB = 'Log'
ACTOR_PREFIX = 'sheet:'
SOURCE = 'sheet'
COLUMNS = ('Date', 'Project', 'Kind', 'Note', 'Link', 'By', 'Remind on', 'Done', 'Result', 'Entry ID', 'Revision', 'Row key')
_DATA = COLUMNS[:8]
_PROJECT_ID = re.compile(r't6p_[0-9a-f]{24}')
_SERIAL_EPOCH = date(1899, 12, 30)


class CellWriter(Protocol):
    def write_cells(self, tab: str, cells: Mapping[tuple[int, int], object]) -> None: ...


def _day(value: Any) -> date | None:
    """A date cell: the Sheet's serial number, or text written `yyyy-mm-dd`."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return _SERIAL_EPOCH + timedelta(days=int(value))
        return date.fromisoformat(str(value).strip())
    except (ValueError, OverflowError):  # a number such as 20261201 is past the last date
        return None


def _serial(day: date | None) -> int | str:
    return '' if day is None else (day - _SERIAL_EPOCH).days


def _text(value: Any) -> str | None:
    return None if value is None else str(value).strip() or None


class _Tab:
    """One read of the Log tab: rows by header name, with their 1-based Sheet row numbers."""

    def __init__(self, source: SheetSource) -> None:
        tabs = source.tabs()
        rows = tabs.get(TAB)
        if not rows:
            raise JobRefused(f'The CRM Sheet has no {TAB} tab')
        names = [str(cell).strip().lower() if cell is not None else '' for cell in rows[0]]
        missing = [name for name in COLUMNS if name.lower() not in names]
        if missing:
            raise JobRefused(f'The CRM Sheet {TAB} tab has no {", ".join(missing)} column')
        self.columns = {name: names.index(name.lower()) for name in COLUMNS}
        self.rows = {number: {name: values[index] if index < len(values) else None for name, index in self.columns.items()}
                     for number, values in enumerate(rows[1:], start=2)}
        self.labels = {found.group(): str(line[0]) for line in tabs.get('Projects', ()) if line and line[0] is not None
                       and (found := _PROJECT_ID.search(str(line[0])))}
        self.cells: dict[tuple[int, int], object] = {}

    def set(self, number: int, name: str, value: object) -> None:
        self.cells[number, self.columns[name] + 1] = value

    def filled(self, number: int) -> bool:
        return any(_text(self.rows[number][name]) for name in _DATA if name != 'Done')

    def last_filled(self) -> int:
        return max((number for number in self.rows if self.filled(number) or _text(self.rows[number]['Row key'])), default=1)


class CrmSheetLog:
    """`source` opens a fresh read of the CRM Sheet each time it is called."""

    def __init__(self, registry: SqliteProjectRegistry, source: Callable[[], SheetSource], writer: CellWriter) -> None:
        self._registry, self._source, self._writer = registry, source, writer
        self._entries = LogEntries(registry)

    def handlers(self) -> dict[str, Handler]:
        return {KIND: self.handle}

    def handle(self, job: WorkerJob) -> JsonValue:
        email, action = job.payload.get('email'), job.payload.get('action')
        if not isinstance(email, str) or '@' not in email or action not in ('import', 'refresh'):
            raise JobRefused('A CRM Sheet request needs the clicker email and the action import or refresh')
        tab = _Tab(self._source())
        count = self._import(tab, ACTOR_PREFIX + email.strip().lower()) if action == 'import' else self._refresh(tab)
        self._writer.write_cells(TAB, tab.cells)  # a failed write is raised, so the queue retries it
        return count

    def _values(self, cells: Mapping[str, Any], known: set[str]) -> Values:
        """The entry a row describes; a `ValueError` carries the reason it cannot go in."""
        found = _PROJECT_ID.search(str(cells['Project'] or ''))
        if not found:
            raise ValueError('No project: pick one from the list')
        if found.group() not in known:
            raise ValueError('Unknown project')
        if _text(cells['Date']) is None:
            raise ValueError('No date')
        day = _day(cells['Date'])
        if day is None:
            raise ValueError('The date must be a date')
        remind_on = None if _text(cells['Remind on']) is None else _day(cells['Remind on'])
        if _text(cells['Remind on']) is not None and remind_on is None:
            raise ValueError('Remind on must be a date')
        return Values(found.group(), day, (_text(cells['Kind']) or '').lower(), _text(cells['Note']), _text(cells['Link']), _text(cells['By']),
                      remind_on, cells['Done'] is True)

    def _entry_of(self, cells: Mapping[str, Any]) -> tuple[Entry | None, int]:
        """The row's entry and the revision the row was written from. A row whose Entry ID never arrived is found by its Row key."""
        entry_id = _text(cells['Entry ID'])
        if entry_id is None:
            entry_id, seen = self._entries.for_key(_text(cells['Row key']) or ''), 1
        else:
            seen = int(cells['Revision']) if isinstance(cells['Revision'], (int, float)) else 0
        return (None, 0) if entry_id is None else (self._entries.get(entry_id), seen)

    def _known(self) -> set[str]:
        with self._registry._transaction() as db:
            return {str(row[0]) for row in db.execute('SELECT id FROM projects')}

    def _import(self, tab: _Tab, actor: str) -> JsonValue:
        known = self._known()
        failures: list[tuple[int, dict[str, Any], str]] = []
        for number, cells in tab.rows.items():
            key = _text(cells['Row key'])
            if key is None or not tab.filled(number):
                continue
            entry, seen = self._entry_of(cells)
            try:
                entry, result = self._apply(entry, seen, self._values(cells, known), actor, key)
            except (ValueError, EntryRefused) as error:
                reason = str(error)
                tab.set(number, 'Result', reason)
                failures.append((number, cells, reason))
                continue
            tab.set(number, 'Result', result)
            tab.set(number, 'Entry ID', entry.entry_id)
            tab.set(number, 'Revision', entry.revision)
        now = self._registry._clock()
        with self._registry._transaction() as db:
            db.execute('DELETE FROM crm_import_failures')  # every Import judges every row in the tab, so this is the whole list
            for number, cells, reason in failures:
                day = _day(cells['Date'])
                db.execute('INSERT INTO crm_import_failures (row, row_key, day, project, kind, note, reason, actor, at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
                           (number, _text(cells['Row key']), day.isoformat() if day else _text(cells['Date']), _text(cells['Project']), _text(cells['Kind']),
                            _text(cells['Note']), reason, actor, now))
        return {'failed': len(failures)}

    def _apply(self, entry: Entry | None, seen: int, values: Values, actor: str, key: str) -> tuple[Entry, str]:
        if entry is None:
            return self._entries.add(values, actor=actor, source=SOURCE, row_key=key), 'Imported'
        if values == entry.values:
            return entry, 'Cancelled' if entry.cancelled else 'Unchanged'
        if seen != entry.revision:
            base = self._entries.get(entry.entry_id, seen)
            if base is not None and values == base.values:  # not edited here: only behind, so Refresh will bring it up to date
                return replace(entry, revision=seen), 'Unchanged'
        if entry.cancelled:
            raise EntryRefused('cancelled', CANCELLED)
        changes = {name: getattr(values, name) for name in values.__dataclass_fields__}
        return self._entries.change(entry.entry_id, actor=actor, source=SOURCE, seen=seen, **changes), 'Updated'

    def _refresh(self, tab: _Tab) -> JsonValue:
        known = self._known()
        shown: set[str] = set()
        updated = 0
        fixed: list[tuple[str]] = []  # Row keys that no longer show what Import refused
        for number, cells in tab.rows.items():
            entry, seen = self._entry_of(cells)
            if entry is None:
                continue
            shown.add(entry.entry_id)
            if seen == entry.revision:
                continue
            base = self._entries.get(entry.entry_id, seen)
            try:
                typed: Values | None = self._values(cells, known)
            except ValueError:
                typed = None
            if base is not None and typed == base.values:
                result = 'Cancelled' if entry.cancelled else 'Updated'
            elif cells['Result'] == STALE:  # the person has seen the refusal: show the current version and keep what they typed in view
                result = 'Current version shown. Your refused edit was: ' + '; '.join(
                    f'{name}: {(name in ("Date", "Remind on") and _day(cells[name])) or cells[name]}'
                    for name in _DATA if cells[name] not in (None, ''))
            else:
                continue  # an edit not imported yet stays; Import judges it
            self._show(tab, number, entry, result, cells['Project'])
            fixed.append((_text(cells['Row key']) or '',))
            updated += 1
        number = tab.last_filled()
        added = 0
        for entry in self._entries.current():
            if entry.entry_id in shown or entry.cancelled:
                continue
            number, added = number + 1, added + 1
            self._show(tab, number, entry, 'Added by Refresh', None)
            tab.set(number, 'Row key', str(uuid.uuid4()))
        with self._registry._transaction() as db:
            db.executemany('DELETE FROM crm_import_failures WHERE row_key = ?', fixed)
        return {'updated': updated, 'added': added}

    def _show(self, tab: _Tab, number: int, entry: Entry, result: str, label: Any) -> None:
        v = entry.values
        if v.project_id not in str(label or ''):
            label = tab.labels.get(v.project_id, v.project_id)
        for name, value in zip(COLUMNS, (_serial(v.day), label, v.kind, v.note or '', v.link or '', v.by or '', _serial(v.remind_on), v.done,
                                         result, entry.entry_id, entry.revision)):
            tab.set(number, name, value)
