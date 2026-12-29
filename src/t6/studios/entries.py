"""CRM log entries in the t6 database (#925): every contact, quote, bill and reminder.

`crm_log_versions` is append-only: every change adds a version with who, when and from where, and the newest version of an
entry is the entry. An entry is cancelled, never deleted.
"""
from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date, datetime
from typing import Any

from t6.domain.studio_time import MANILA
from t6.projects.registry.sqlite import SqliteProjectRegistry, _audit
from t6.studios.log import CrmLog, LogRow

BILLING = 'billing'
KINDS = ('call', 'message', 'meeting', 'proposal', 'quote', BILLING, 'other')
STALE = 'Changed since your last refresh'
CHANGED = "Changed after this, so I can't undo it."
NOT_YOURS = 'Only the Person who made the change can undo it.'
CANCELLED = 'This entry was cancelled'
USE_BILLS = 'Use /bills for this'
# The fields a person edits, `Values` name to the name shown, in the order a clash lists them.
FIELDS = {'day': 'Date', 'project_id': 'Project', 'kind': 'Kind', 'note': 'Note', 'link': 'Link', 'by': 'By', 'remind_on': 'Remind on', 'done': 'Done'}
_COLUMNS = 'entry_id, revision, project_id, day, kind, note, link, by_name, remind_on, done, cancelled'


@dataclass(frozen=True)
class Values:
    project_id: str
    day: date
    kind: str
    note: str | None = None
    link: str | None = None
    by: str | None = None
    remind_on: date | None = None
    done: bool = False


@dataclass(frozen=True)
class Entry:
    entry_id: str
    revision: int
    values: Values
    cancelled: bool = False

    def as_json(self, *, notes: bool = True) -> dict[str, Any]:
        """Without `notes` the note is left out, and `note_hidden` says whether there is one."""
        v = self.values
        return {'entry_id': self.entry_id, 'revision': self.revision, 'project_id': v.project_id, 'date': v.day.isoformat(), 'kind': v.kind,
                'note': v.note if notes else None, 'note_hidden': not notes and v.note is not None,
                'link': v.link, 'by': v.by, 'remind_on': v.remind_on.isoformat() if v.remind_on else None,
                'done': v.done, 'cancelled': self.cancelled}


@dataclass(frozen=True)
class Request:
    """A write's idempotency key and what it asked for, kept in `verb_requests` (ADR 0005)."""
    key: str
    fingerprint: str


class EntryRefused(Exception):
    def __init__(self, rule: str, reason: str) -> None:
        super().__init__(reason)
        self.rule, self.reason = rule, reason


def _entry(row: tuple[Any, ...]) -> Entry:
    entry_id, revision, project_id, day, kind, note, link, by, remind_on, done, cancelled = row
    values = Values(project_id, date.fromisoformat(day), kind, note, link, by, date.fromisoformat(remind_on) if remind_on else None, bool(done))
    return Entry(entry_id, revision, values, bool(cancelled))


class LogEntries:
    """The log as one reader sees it. Without `billing`, a billing entry is as if it did not exist.

    With `bills_on`, `/bills` follows up bills (#990), so no write may make a new billing reminder.
    """

    def __init__(self, registry: SqliteProjectRegistry, *, billing: bool = True, bills_on: bool = False) -> None:
        self.registry, self.billing, self.bills_on = registry, billing, bills_on

    def _hidden(self, entry: Entry) -> bool:
        return entry.values.kind == BILLING and not self.billing

    def today(self) -> date:
        return datetime.fromtimestamp(self.registry._clock(), MANILA).date()

    def current(self, project_id: str | None = None) -> list[Entry]:
        """The newest version of every entry, cancelled ones included, in the order the entries were made."""
        with self.registry._transaction() as db:
            rows = db.execute(f'SELECT {_COLUMNS} FROM crm_log_versions v '
                              'WHERE revision = (SELECT MAX(revision) FROM crm_log_versions n WHERE n.entry_id = v.entry_id) '
                              'AND (? IS NULL OR project_id = ?) '
                              'ORDER BY (SELECT MIN(rowid) FROM crm_log_versions f WHERE f.entry_id = v.entry_id)', (project_id, project_id)).fetchall()
        return [entry for entry in map(_entry, rows) if not self._hidden(entry)]

    def get(self, entry_id: str, revision: int | None = None) -> Entry | None:
        with self.registry._transaction() as db:
            entry = self._read(db, entry_id, revision)
        return None if entry is None or self._hidden(entry) else entry

    def for_key(self, row_key: str) -> str | None:
        """The entry a Sheet row already made."""
        with self.registry._transaction() as db:
            found = db.execute('SELECT entry_id FROM crm_log_row_keys WHERE row_key = ?', (row_key,)).fetchone()
        return None if found is None else str(found[0])

    def add(self, values: Values, *, actor: str, source: str, row_key: str | None = None, request: Request | None = None) -> Entry:
        """A new entry. With a `row_key` already used, the entry it made is returned and nothing is written."""
        self._check(values)

        def write(db: sqlite3.Connection) -> tuple[Entry, bool]:
            if row_key is not None:
                found = db.execute('SELECT entry_id FROM crm_log_row_keys WHERE row_key = ?', (row_key,)).fetchone()
                if found:
                    first = self._read(db, str(found[0]), 1)
                    assert first is not None
                    return first, False
            self._no_new_bill_reminder(values)
            entry = Entry('crm_' + uuid.uuid4().hex, 1, values)
            if row_key is not None:
                db.execute('INSERT INTO crm_log_row_keys (row_key, entry_id) VALUES (?, ?)', (row_key, entry.entry_id))
            self._write(db, entry, actor, source)
            return entry, False

        return self._once(request, write)

    def add_in(self, db: sqlite3.Connection, values: Values, *, actor: str, source: str) -> Entry:
        """A new entry, written in the caller's transaction."""
        self._check(values)
        entry = Entry('crm_' + uuid.uuid4().hex, 1, values)
        self._write(db, entry, actor, source)
        return entry

    def read_in(self, db: sqlite3.Connection, entry_id: str) -> Entry:
        entry = self._read(db, entry_id)
        assert entry is not None
        return entry

    def write_in(self, db: sqlite3.Connection, entry: Entry, *, actor: str, source: str) -> None:
        """The next version of an entry read in the caller's transaction."""
        self._write(db, entry, actor, source)

    def change(self, entry_id: str, *, actor: str, source: str, seen: int | None = None, request: Request | None = None,
               button: bool = False, merge: bool = False, **changes: Any) -> Entry:
        """Add a version with `changes`. `seen` is the revision the editor read; an outdated one is refused, with the exceptions below.

        With `merge`, an outdated edit goes in on top of the current version unless somebody else changed one of its fields.

        A `button` of the DM is not outdated by the actor's own earlier ticks, so the Undo button sent with a Done button still
        works after it, and a second tap is harmless. A change that leaves the entry as it is writes no version.
        """
        def write(db: sqlite3.Connection) -> tuple[Entry, bool]:
            current = self._read(db, entry_id)
            if current is None or self._hidden(current):
                raise EntryRefused('entry', 'Entry not found')
            if current.cancelled:
                raise EntryRefused('cancelled', CANCELLED)
            edits = changes
            if seen is not None and seen != current.revision and not (button and self._only_own_ticks(db, current, seen, actor)):
                if not merge:
                    raise EntryRefused('stale', STALE)
                edits = self._merge(db, current, seen, changes)
            values = replace(current.values, **edits)
            if values == current.values:
                return current, current.values.kind == BILLING
            self._check(values)
            self._no_new_bill_reminder(values, current.values)
            entry = Entry(entry_id, current.revision + 1, values)
            self._write(db, entry, actor, source)
            return entry, current.values.kind == BILLING

        return self._once(request, write)

    def cancel(self, entry_id: str, *, actor: str, source: str, seen: int, request: Request | None = None) -> Entry:
        def write(db: sqlite3.Connection) -> tuple[Entry, bool]:
            current = self._read(db, entry_id)
            if current is None or self._hidden(current):
                raise EntryRefused('entry', 'Entry not found')
            if seen != current.revision:
                raise EntryRefused('stale', STALE)
            if current.cancelled:
                return current, current.values.kind == BILLING
            entry = Entry(entry_id, current.revision + 1, current.values, True)
            self._write(db, entry, actor, source)
            return entry, current.values.kind == BILLING

        return self._once(request, write)

    def _merge(self, db: sqlite3.Connection, current: Entry, seen: int, changes: dict[str, Any]) -> dict[str, Any]:
        """The `changes` that differ from revision `seen`, which is what the editor edited.

        Refused when `seen` is unknown, or one of those fields now holds a third value.
        """
        base = self._read(db, current.entry_id, seen)
        if base is None:
            raise EntryRefused('stale', STALE)
        edits = {name: value for name, value in changes.items() if value != getattr(base.values, name)}
        clashes = [label for name, label in FIELDS.items()
                   if name in edits and getattr(current.values, name) not in (getattr(base.values, name), edits[name])]
        if clashes:
            raise EntryRefused('stale', f'{STALE}: {", ".join(clashes)}.')
        return edits

    def _only_own_ticks(self, db: sqlite3.Connection, current: Entry, seen: int, actor: str) -> bool:
        """Whether all that happened after revision `seen` is `actor` ticking or unticking `done`."""
        base = self._read(db, current.entry_id, seen)
        if base is None:
            return False
        later = db.execute(f'SELECT {_COLUMNS}, actor FROM crm_log_versions WHERE entry_id = ? AND revision > ?', (current.entry_id, seen)).fetchall()
        return all(by == actor and replace(_entry(tuple(row)).values, done=base.values.done) == base.values for *row, by in later)

    def _once(self, request: Request | None, write: Callable[[sqlite3.Connection], tuple[Entry, bool]]) -> Entry:
        """Run `write` in one transaction. A repeated key returns what the first call returned and writes nothing.

        `write` also says whether the entry was billing before it; the repeat is then refused to a reader without `billing`.
        """
        with self.registry._transaction() as db:
            if request is None:
                return write(db)[0]
            made = self._made(db, request)
            if made is not None:
                return made
            entry, was_billing = write(db)
            db.execute('INSERT INTO verb_requests VALUES (?, ?, ?)',
                       (request.key, request.fingerprint, json.dumps({'entry_id': entry.entry_id, 'revision': entry.revision, 'was_billing': was_billing})))
            return entry

    def repeated(self, request: Request) -> Entry | None:
        """What the first call with this key returned, or None for a new request."""
        with self.registry._transaction() as db:
            return self._made(db, request)

    def _made(self, db: sqlite3.Connection, request: Request) -> Entry | None:
        previous = db.execute('SELECT fingerprint, result FROM verb_requests WHERE idempotency_key = ?', (request.key,)).fetchone()
        if previous is None:
            return None
        if previous[0] != request.fingerprint:
            raise EntryRefused('idempotency_key', 'Idempotency key was used for a different request')
        made = json.loads(previous[1])
        if made['was_billing'] and not self.billing:  # the write itself would be refused now
            raise EntryRefused('entry', 'Entry not found')
        return self._read(db, made['entry_id'], made['revision'])

    def _no_new_bill_reminder(self, values: Values, before: Values | None = None) -> None:
        """A billing entry that had a reminder keeps it; no other entry gets one while `/bills` is on."""
        def reminds(v: Values) -> bool:
            return v.kind == BILLING and v.remind_on is not None

        if self.bills_on and reminds(values) and (before is None or not reminds(before)):
            raise EntryRefused('bills', USE_BILLS)

    @staticmethod
    def _check(values: Values) -> None:
        if values.kind not in KINDS:
            raise EntryRefused('kind', f'The kind must be {", ".join(KINDS[:-1])} or {KINDS[-1]}')

    @staticmethod
    def _read(db: sqlite3.Connection, entry_id: str, revision: int | None = None) -> Entry | None:
        row = db.execute(f'SELECT {_COLUMNS} FROM crm_log_versions WHERE entry_id = ? AND (? IS NULL OR revision = ?) ORDER BY revision DESC LIMIT 1',
                         (entry_id, revision, revision)).fetchone()
        return None if row is None else _entry(row)

    def _write(self, db: sqlite3.Connection, entry: Entry, actor: str, source: str) -> None:
        v, now = entry.values, self.registry._clock()
        db.execute(f'INSERT INTO crm_log_versions ({_COLUMNS}, actor, at, source) VALUES ({", ".join("?" * 14)})',
                   (entry.entry_id, entry.revision, v.project_id, v.day.isoformat(), v.kind, v.note, v.link, v.by,
                    v.remind_on.isoformat() if v.remind_on else None, v.done, entry.cancelled, actor, now, source))
        what = 'cancelled' if entry.cancelled else 'added' if entry.revision == 1 else 'changed'
        _audit(db, v.project_id, 'crm_log', actor, now, None, {'entry_id': entry.entry_id, 'revision': entry.revision},
               summary=f'CRM log {v.kind} entry {what}')


def database_log(registry: SqliteProjectRegistry, *, billing: bool = True) -> CrmLog:
    """The entries that count (not cancelled), by Project: what last contact, links and reminders are read from."""
    log = CrmLog()
    for entry in LogEntries(registry, billing=billing).current():
        v = entry.values
        if not entry.cancelled:
            log.by_project.setdefault(v.project_id, []).append(
                LogRow(v.project_id, v.day, v.kind, v.note, v.link, v.by, v.remind_on, v.done, entry.entry_id, entry.revision))
    return log
