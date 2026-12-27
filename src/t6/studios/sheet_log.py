"""Sync, Import and Refresh of the CRM Sheet's Log tab (#925), applied by the main worker as job kind `sheets.crm_log`.

The edge verifies the signed POST to `/webhook/sheets/crm` and queues its JSON body unchanged:

    {"id": "<unique per click>", "email": "<clicker's Google email>", "action": "sync" | "import" | "refresh"}

The job reads the tab itself and finds rows by the Apps Script's hidden `Row key`. Import applies the rows that carry one; each gets
its result, and a row that cannot go in stays as typed with the reason. A row edited against an outdated revision is refused only when
somebody else changed a field it changes; otherwise it goes in on top, and the row shows every field of the new version.
Refresh shows the current version of every row the person has not edited, and adds the entries that are not in the tab.
Sync is one press: Import, then Refresh on a new read. A row it refuses or leaves stays as typed; a refused row that nobody changed
is shown in its current version by the next Sync.

People keep working in the tab while the job runs, and Sheets has no write that checks first. So the job reads the tab again right before
its one write. A row that moved is found by its `Row key`; what someone typed since the first read is left alone, and the row says so.
Text typed in the moment between that read and the write can still be overwritten by a Refresh.
The `Row key` alone says which entry a row is. If the `Entry ID` beside it is another entry's, its `Revision` is not trusted either.
The actor is `sheet:<email>`. A redelivered job writes nothing twice: a `Row key` makes one entry, and an unchanged row makes no version.
"""
from __future__ import annotations

import json
import re
import uuid
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import date, datetime, timedelta
from typing import Any, Protocol

from t6.domain.events import JsonValue
from t6.drives.sheets import SheetSource
from t6.projects.registry.sqlite import SqliteProjectRegistry
from t6.studios.entries import CANCELLED, FIELDS, STALE, Entry, EntryRefused, LogEntries, Values
from t6.apps.worker.client import WorkerJob
from t6.apps.worker.runner import Handler
from t6.apps.worker.runner import Refused as JobRefused

KIND = 'sheets.crm_log'
TAB = 'Log'
ACTOR_PREFIX = 'sheet:'
SOURCE = 'sheet'
CHANGED = 'This row changed while t6 was working. Press the CRM button again'
REPLACED = 'Current version shown. Your refused edit was: '
REPEATED = 'This row repeats an entry that is already in the log. Delete the row'
COLUMNS = ('Date', 'Project', 'Kind', 'Note', 'Link', 'By', 'Remind on', 'Done', 'Result', 'Entry ID', 'Revision', 'Row key')
_DATA = COLUMNS[:8]
_PROJECT_ID = re.compile(r't6p_[0-9a-f]{24}')
_SERIAL_EPOCH = date(1899, 12, 30)


class CellWriter(Protocol):
    def sign_in(self) -> str: ...

    def write_cells(self, tab: str, cells: Mapping[tuple[int, int], object], token: str) -> None: ...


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


def _typed(cells: Mapping[str, Any]) -> str:
    """What a person typed in a row, to tell whether anybody changed it since."""
    return json.dumps([cells[name] for name in _DATA], default=str)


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
        self.places: dict[str, list[int]] = {}  # the rows that carry each Row key; more than one when a row was copied
        blank: dict[str, list[int]] = {}
        for number, cells in self.rows.items():
            if key := _text(cells['Row key']):
                (self.places if self.filled(number) else blank).setdefault(key, []).append(number)
        self.places = {**blank, **self.places}  # a cleared row keeps its key, but does not count beside a filled one
        self.changes: dict[int, dict[str, object]] = {}  # what to write, by the row number of this read
        self.merged: dict[int, set[str]] = {}  # rows Import put on top of others' changes, with the columns those changed

    def set(self, number: int, name: str, value: object) -> None:
        self.changes.setdefault(number, {})[name] = value

    def copied(self, number: int) -> bool:
        return len(self.places.get(_text(self.rows[number]['Row key']) or '', ())) > 1

    def filled(self, number: int) -> bool:
        return any(_text(self.rows[number][name]) for name in _DATA if name != 'Done')

    def last_filled(self) -> int:
        return max((number for number in self.rows if self.filled(number) or _text(self.rows[number]['Row key'])), default=1)


class CrmSheetLog:
    """`source` opens a fresh read of the CRM Sheet each time it is called."""

    def __init__(self, registry: SqliteProjectRegistry, source: Callable[[], SheetSource], writer: CellWriter, *,
                 bills_on: bool = False) -> None:
        self._registry, self._source, self._writer = registry, source, writer
        self._entries = LogEntries(registry, bills_on=bills_on)

    def handlers(self) -> dict[str, Handler]:
        return {KIND: self.handle}

    def handle(self, job: WorkerJob) -> JsonValue:
        email, action = job.payload.get('email'), job.payload.get('action')
        if not isinstance(email, str) or '@' not in email or action not in ('sync', 'import', 'refresh'):
            raise JobRefused('A CRM Sheet request needs the clicker email and the action sync, import or refresh')
        tab = _Tab(self._source())
        if action == 'refresh':
            return self._refresh(tab)
        actor, click = ACTOR_PREFIX + email.strip().lower(), str(job.payload.get('id'))
        if action == 'import':
            failed, _ = self._import(tab, actor, click)
            return {'failed': failed}
        failed, held = self._import(tab, actor, click, redelivered=job.attempt > 1)
        return {'failed': failed, **self._refresh(_Tab(self._source()), held)}

    def _write(self, tab: _Tab, new: list[tuple[str, Entry]]) -> tuple[set[str], int]:
        """Write what `tab` collected, and the `new` rows by Row key. Returns the Row keys whose row was left as typed, and the rows added."""
        token = self._writer.sign_in()
        now = _Tab(self._source())
        cells: dict[tuple[int, int], object] = {}
        left: set[str] = set()
        for number, changes in tab.changes.items():
            before = tab.rows[number]
            key = _text(before['Row key']) or ''
            places = now.places.get(key, [])
            typed = set() if len(places) != 1 else {name for name in _DATA if now.rows[places[0]][name] != before[name]}
            if number in tab.merged and typed and not typed & tab.merged[number]:
                # The others' changes still reach the cells nobody typed in, so the next Import does not take the old ones for an edit.
                left.add(key)
                changes = {name: value for name, value in changes.items() if name not in typed} | {'Result': CHANGED}
            elif len(places) != 1 or typed:
                left.add(key)
                # An imported row still learns its Entry ID and Revision, because the newer text was typed over the text that went in.
                learned = {} if len(places) != 1 or 'Date' in changes else {name: changes[name] for name in ('Entry ID', 'Revision') if name in changes}
                changes = {**learned, 'Result': CHANGED}
            for place in places:
                cells.update({(place, now.columns[name] + 1): value for name, value in changes.items()})
        present = {self._entries.for_key(key) for key in now.places}
        new = [(key, entry) for key, entry in new if entry.entry_id not in present]
        for place, (key, entry) in enumerate(new, start=now.last_filled() + 1):
            shown = {**self._shown(tab, entry, 'Added by Refresh', None), 'Row key': key}
            cells.update({(place, now.columns[name] + 1): value for name, value in shown.items()})
        self._writer.write_cells(TAB, cells, token)  # a failed write is raised, so the queue retries it
        return left, len(new)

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
        """The entry the row's key made, and the revision the row was written from: 1 if the Entry ID never arrived, 0 if unknown."""
        entry_id = self._entries.for_key(_text(cells['Row key']) or '')
        if entry_id is None:
            return None, 0
        written = _text(cells['Entry ID'])
        if written is None:
            seen = 1
        else:
            seen = int(cells['Revision']) if written == entry_id and isinstance(cells['Revision'], (int, float)) else 0
        return self._entries.get(entry_id), seen

    def _repeats(self, cells: Mapping[str, Any], values: Values) -> bool:
        """Whether a row whose key made no entry shows the entry its Entry ID names: a Refresh wrote it one row off."""
        entry_id, revision = _text(cells['Entry ID']), cells['Revision']
        shown = self._entries.get(entry_id, int(revision)) if entry_id and isinstance(revision, (int, float)) else None
        return shown is not None and shown.values == values

    def _known(self) -> set[str]:
        with self._registry._transaction() as db:
            return {str(row[0]) for row in db.execute('SELECT id FROM projects')}

    def _import(self, tab: _Tab, actor: str, click: str, *, redelivered: bool = False) -> tuple[int, dict[str, str | None]]:
        """Returns how many rows were refused, and by Row key the rows this press must not show another version of: what was typed in a
        row whose refusal the person had already seen, which may be replaced while it stays typed that way, else None."""
        known = self._known()
        failures: list[tuple[int, dict[str, Any], str]] = []
        held: dict[str, str | None] = {}
        for number, cells in tab.rows.items():
            key = _text(cells['Row key'])
            if key is None or not tab.filled(number):
                continue
            entry, seen = self._entry_of(cells)
            try:
                if tab.copied(number):  # the next press gives the copy a key of its own
                    raise ValueError(CHANGED)
                values = self._values(cells, known)
                if entry is None and self._repeats(cells, values):
                    raise ValueError(REPEATED)
                entry, result = self._apply(entry, seen, values, actor, key)
            except (ValueError, EntryRefused) as error:
                reason = str(error)
                tab.set(number, 'Result', reason)
                failures.append((number, cells, reason))
                continue
            if entry.revision != seen and entry.values != values:  # put on top of others' changes: the row's old values would undo them
                tab.changes[number] = self._shown(tab, entry, result, cells['Project'])
                tab.merged[number] = {label for name, label in FIELDS.items() if getattr(entry.values, name) != getattr(values, name)}
            else:
                if not (redelivered and result == 'Unchanged' and str(cells['Result']).startswith(REPLACED)):  # the only copy of the refused text
                    tab.set(number, 'Result', result)
                tab.set(number, 'Entry ID', entry.entry_id)
                tab.set(number, 'Revision', entry.revision)
        now = self._registry._clock()
        with self._registry._transaction() as db:
            refused = {str(key): (typed, str(first)) for key, typed, first in db.execute('SELECT row_key, typed, click FROM crm_import_failures')}
            db.execute('DELETE FROM crm_import_failures')  # every Import judges every row in the tab, so this is the whole list
            for number, cells, reason in failures:
                day, key, typed = _day(cells['Date']), _text(cells['Row key']) or '', _typed(cells)
                before = refused.get(key)
                first = before[1] if before and before[0] == typed else click  # the press that first refused this text
                held[key] = typed if first != click and str(cells['Result']).startswith(STALE) else None
                db.execute('INSERT INTO crm_import_failures (row, row_key, day, project, kind, note, reason, actor, at, typed, click) '
                           'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                           (number, key, day.isoformat() if day else _text(cells['Date']), _text(cells['Project']), _text(cells['Kind']),
                            _text(cells['Note']), reason, actor, now, typed, first))
        left, _ = self._write(tab, [])
        return len(failures), {**held, **dict.fromkeys(left)}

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
        changed = self._entries.change(entry.entry_id, actor=actor, source=SOURCE, seen=seen, merge=True, **changes)
        return changed, 'Unchanged' if changed.revision == entry.revision else 'Updated'

    def _refresh(self, tab: _Tab, held: Mapping[str, str | None] | None = None) -> dict[str, JsonValue]:
        held = held or {}
        known = self._known()
        shown: set[str] = set()
        updated: set[str] = set()  # Row keys
        for number, cells in tab.rows.items():
            entry, seen = self._entry_of(cells)
            if entry is None:
                continue
            shown.add(entry.entry_id)
            key = _text(cells['Row key']) or ''
            if key in held and held[key] != _typed(cells):
                continue
            if seen == entry.revision or tab.copied(number) or number not in tab.places[key]:
                continue
            base = self._entries.get(entry.entry_id, seen)
            try:
                typed: Values | None = self._values(cells, known)
            except ValueError:
                typed = None
            if base is not None and typed == base.values:
                result = 'Cancelled' if entry.cancelled else 'Updated'
            elif str(cells['Result']).startswith(STALE):  # the person has seen the refusal: show the current version and keep what they typed in view
                result = REPLACED + '; '.join(
                    f'{name}: {(name in ("Date", "Remind on") and _day(cells[name])) or cells[name]}'
                    for name in _DATA if cells[name] not in (None, ''))
            else:
                continue  # an edit not imported yet stays; Import judges it
            tab.changes[number] = self._shown(tab, entry, result, cells['Project'])
            updated.add(key)
        new = [(str(uuid.uuid4()), entry) for entry in self._entries.current() if entry.entry_id not in shown and not entry.cancelled]
        with self._registry._transaction() as db:
            db.executemany('INSERT INTO crm_log_row_keys (row_key, entry_id) VALUES (?, ?)', [(key, entry.entry_id) for key, entry in new])
        left, added = self._write(tab, new)
        updated -= left
        with self._registry._transaction() as db:  # these rows no longer show what Import refused
            db.executemany('DELETE FROM crm_import_failures WHERE row_key = ?', [(key,) for key in updated])
        return {'updated': len(updated), 'added': added}

    def _shown(self, tab: _Tab, entry: Entry, result: str, label: Any) -> dict[str, object]:
        """The cells of a row that shows `entry`."""
        v = entry.values
        if v.project_id not in str(label or ''):
            label = tab.labels.get(v.project_id, v.project_id)
        return dict(zip(COLUMNS, (_serial(v.day), label, v.kind, v.note or '', v.link or '', v.by or '', _serial(v.remind_on), v.done,
                                  result, entry.entry_id, entry.revision)))
