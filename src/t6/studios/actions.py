"""The CRM's shared Undo record (#981): one row for each action, with who, when and the values before and after.

`lead undo` takes an action back. Undoing a logged contact cancels its entry, and nothing is deleted. Undoing a move (#982,
`t6.studios.moves`) puts back the stage and the Status, and undoing a deferral (#987, `t6.studios.quiet`) ends it.
The values never hold a note: a typed note is kept only on its log entry (ADR 0007).
"""
from __future__ import annotations

import json
import sqlite3
import uuid
from dataclasses import dataclass, replace

from t6.projects.registry.sqlite import SqliteProjectRegistry
from t6.studios.entries import CANCELLED, CHANGED, NOT_YOURS, Entry, EntryRefused, LogEntries, Request, Values
from t6.studios.bills import Bills
from t6.studios.moves import undo_move
from t6.studios.quiet import superseded


@dataclass(frozen=True)
class Action:
    action_id: str
    actor: str
    entry_id: str | None
    revision: int  # of the entry, as this action left it; 0 for a move or a deferral
    undone: bool
    kind: str = 'log'


def _values(entry: Entry) -> str:
    return json.dumps({name: value for name, value in entry.as_json(notes=False).items() if name not in ('note', 'note_hidden')})


class Actions:
    def __init__(self, registry: SqliteProjectRegistry) -> None:
        self.registry = registry
        self.entries = LogEntries(registry)

    @staticmethod
    def _read(db: sqlite3.Connection, column: str, value: str) -> Action | None:
        row = db.execute(f"SELECT id, actor, after, undone_at, kind FROM crm_actions WHERE {column} = ? AND kind IN ('log', 'move', 'defer')", (value,)).fetchone()
        if row is None:
            return None
        after = json.loads(row[2])
        return Action(row[0], row[1], after.get('entry_id'), after.get('revision', 0), row[3] is not None, row[4])

    def made(self, key: str) -> Action | None:
        """The action that this idempotency key already made."""
        with self.registry._transaction() as db:
            return self._read(db, 'idempotency_key', key)

    def log(self, values: Values, *, actor: str, source: str, key: str) -> Action:
        """Add a log entry and its Undo record. The same key writes nothing more; with other values it is refused."""
        with self.registry._transaction() as db:
            made = self._read(db, 'idempotency_key', key)
            if made is not None:
                if made.entry_id is None:
                    raise EntryRefused('idempotency_key', 'Idempotency key was used for a different request')
                before = self.entries.read_in(db, made.entry_id).values
                if (before.project_id, before.kind) != (values.project_id, values.kind):
                    raise EntryRefused('idempotency_key', 'Idempotency key was used for a different request')
                return made
            entry = self.entries.add_in(db, values, actor=actor, source=source)
            action_id = 'act_' + uuid.uuid4().hex
            db.execute("INSERT INTO crm_actions (id, idempotency_key, kind, actor, at, before, after) VALUES (?, ?, 'log', ?, ?, 'null', ?)",
                       (action_id, key, actor, self.registry._clock(), _values(entry)))
            return Action(action_id, actor, entry.entry_id, entry.revision, False)

    def add_answer(self, action_id: str, *, note: str | None, link: str | None = None, what: str = 'the note',
                   actor: str, source: str) -> Entry:
        """Put a typed answer on the action's entry, as part of the same action, so Undo still takes it back.

        `what` names the answer in a refusal.
        """
        with self.registry._transaction() as db:
            action = self._read(db, 'id', action_id)
            assert action is not None and action.entry_id is not None
            entry = self.entries.read_in(db, action.entry_id)
            if entry.cancelled:
                raise EntryRefused('cancelled', CANCELLED)
            values = replace(entry.values, note=note, link=link)
            if values == entry.values:
                return entry
            if entry.revision != action.revision:
                raise EntryRefused('stale', f'This entry changed after you logged it, so I did not add {what}.')
            answered = Entry(entry.entry_id, entry.revision + 1, values)
            self.entries.write_in(db, answered, actor=actor, source=source)
            db.execute('UPDATE crm_actions SET after = ? WHERE id = ?', (_values(answered), action_id))
            return answered

    def undo(self, action_id: str, *, actor: str, source: str, request: Request, status_now: str | None = None,
             editor: str | None = None) -> Action:
        """Take an action back. An action already undone, or a repeated key, writes nothing more.

        Undoing a move needs `status_now`, the Status option its Notion page shows.
        """
        with self.registry._transaction() as db:
            previous = db.execute('SELECT fingerprint FROM verb_requests WHERE idempotency_key = ?', (request.key,)).fetchone()
            if previous is not None and previous[0] != request.fingerprint:
                raise EntryRefused('idempotency_key', 'Idempotency key was used for a different request')
            action = self._read(db, 'id', action_id)
            if action is None:
                raise EntryRefused('action', 'There is no such change to undo.')
            if action.actor != actor:
                raise EntryRefused('person', NOT_YOURS)
            if not action.undone and action.kind == 'defer':
                if superseded(db, action_id):
                    raise EntryRefused('changed', CHANGED)
                db.execute('UPDATE crm_actions SET undone_at = ? WHERE id = ?', (self.registry._clock(), action_id))
                action = replace(action, undone=True)
            elif not action.undone and action.kind == 'move':
                before, after = db.execute('SELECT before, after FROM crm_actions WHERE id = ?', (action_id,)).fetchone()
                now = self.registry._clock()
                if not undo_move(db, action_id, json.loads(before), json.loads(after), status_now, actor=actor,
                                 editor=editor or actor, source=source, now=now, bills=Bills(self.registry)):
                    raise EntryRefused('changed', CHANGED)
                db.execute('UPDATE crm_actions SET undone_at = ? WHERE id = ?', (now, action_id))
                action = replace(action, undone=True)
            elif not action.undone:
                assert action.entry_id is not None
                entry = self.entries.read_in(db, action.entry_id)
                if entry.revision != action.revision:
                    raise EntryRefused('changed', CHANGED)
                cancelled = Entry(entry.entry_id, entry.revision + 1, entry.values, True)
                self.entries.write_in(db, cancelled, actor=actor, source=source)
                db.execute('UPDATE crm_actions SET after = ?, undone_at = ? WHERE id = ?', (_values(cancelled), self.registry._clock(), action_id))
                action = replace(action, revision=cancelled.revision, undone=True)
            db.execute('INSERT OR IGNORE INTO verb_requests VALUES (?, ?, ?)', (request.key, request.fingerprint, json.dumps({'action': action_id})))
            return action
