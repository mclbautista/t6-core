"""Ad-hoc lists (spec #739): a Package of kind `list` on one Deliverable, with numbered items and append-only history.

This module owns the tables `lists`, `list_items`, `list_history`, `list_copies`, `list_acks` and `list_drafts` (migration 68).
The rules that need no database (parsing a body, numbering ranges, the text of a copy) are in `t6.domain.list_rules`; the
worker that posts and edits the copies is `t6.worker.lists`; the chat commands that call these verbs are in
`t6.server.list_commands`.

A list is a `packages` row with `kind = 'list'` and its own states, `open` and `closed`, so `PackageStore.list` and the floor
reads (which read `delivery` Packages only) never see it. Its `revision` goes up on every change, and a copy is up to date
when its `rendered_revision` equals it.

Item text from `/list` and `/add` is verb input (ADR 0007): it is stored here, in the list's own tables, and nothing else
from the chat is.
"""
from __future__ import annotations

import hashlib
import json
import secrets
from collections.abc import Callable
from typing import Any

from t6.domain.list_index import ListRow, day_start
from t6.domain.list_ledger import LedgerItem, LedgerList
from t6.domain.list_rules import ListItemView, ListView, MarkerOrigin, ParsedItem, marker_item, match_markers, parse_items, parse_make, split_code
from t6.ids import EntityKind, T6Id
from t6.registry.sqlite import SqliteProjectRegistry
from t6.verbs import Ambiguous, Done, Outcome, Refused

ACK_EMOJI = '👍'
KIND = 'list'

_Apply = Callable[[Any, float, str], 'Refused | Ambiguous | dict[str, Any]']


class Lists:
    def __init__(self, registry: SqliteProjectRegistry) -> None:
        self.registry = registry

    # Writes. Each one is idempotent by key, like the other studio verbs, and needs only an active Person.

    def make(self, values: dict[str, Any], *, actor: str, idempotency_key: str | None) -> Outcome:
        return self._run('make', values, actor, idempotency_key, lambda db, now, key: self._make(db, now, actor, values, key))

    def add(self, values: dict[str, Any], *, actor: str, idempotency_key: str | None) -> Outcome:
        return self._run('add', values, actor, idempotency_key, lambda db, now, key: self._add(db, now, actor, values, key))

    def tick(self, values: dict[str, Any], *, actor: str, idempotency_key: str | None, ticked: bool = True) -> Outcome:
        verb = 'tick' if ticked else 'untick'
        return self._run(verb, values, actor, idempotency_key, lambda db, now, key: self._tick(db, now, actor, values, ticked, key))

    def drop(self, values: dict[str, Any], *, actor: str, idempotency_key: str | None) -> Outcome:
        return self._run('drop', values, actor, idempotency_key, lambda db, now, key: self._drop(db, now, actor, values, key))

    def owner(self, values: dict[str, Any], *, actor: str, idempotency_key: str | None) -> Outcome:
        return self._run('owner', values, actor, idempotency_key, lambda db, now, key: self._owner(db, now, actor, values, key))

    def close(self, values: dict[str, Any], *, actor: str, idempotency_key: str | None) -> Outcome:
        return self._run('close', values, actor, idempotency_key, lambda db, now, key: self._close(db, now, actor, values, key))

    def copy(self, values: dict[str, Any], *, actor: str, idempotency_key: str | None) -> Outcome:
        return self._run('copy', values, actor, idempotency_key, lambda db, now, key: self._copy(db, now, actor, values, key))

    def wake(self, list_id: str, chat: int, topic: int | None, actor: str, *, idempotency_key: str | None = None, message: int | None = None) -> Outcome:
        """Bring an open list back to the bottom of `chat` (and `topic`): the `/up` command and, later, a tap on a `/lists` line.

        Posts a new copy there (the worker pins it, and it becomes the copy that chat's edits go to) and marks the live
        copy there as `moved`: the worker unpins it and edits it to "Moved ↓" with a link to the new one. Copies in other
        chats and topics stay as they are. `chat` must be linked to the list's Project. Pass `message` (the command
        message) to get the 👍; leave it out when there is none. Without a key every call wakes the list again.
        """
        values: dict[str, Any] = {'list_id': list_id, 'chat': chat, 'topic': topic, 'message': message}
        return self._run('up', values, actor, idempotency_key, lambda db, now, key: self._wake(db, now, actor, values, key))

    def _wake(self, db: Any, now: float, actor: str, values: dict[str, Any], key: str) -> Refused | Ambiguous | dict[str, Any]:
        found = self._open_list(db, values['list_id'])
        if isinstance(found, Refused):
            return found
        list_id, chat, topic = values['list_id'], values['chat'], values['topic']
        linked = db.execute(
            "SELECT 1 FROM chat_links k JOIN deliverables d ON d.project_id = k.project_id WHERE d.id = ? AND k.state = 'active' AND k.chat_id = ? AND (k.topic_id IS NULL OR k.topic_id = ?)",
            (found[0], chat, topic)).fetchone()
        if linked is None:
            return Refused(rule='chat', reason="This chat isn't linked to the list's Project")
        old = [row[0] for row in db.execute("SELECT id FROM list_copies WHERE list_id = ? AND chat_id = ? AND topic_id IS ? AND state = 'live' ORDER BY id", (list_id, chat, topic))]
        new = int(db.execute('INSERT INTO list_copies (list_id, chat_id, topic_id) VALUES (?, ?, ?)', (list_id, chat, topic)).lastrowid)
        for copy in old:
            # A copy that was never posted has nothing to edit, so it is done at once.
            db.execute("UPDATE list_copies SET state = 'moved', moved_to = ?, moved_done = (notify_ref IS NULL) WHERE id = ?", (new, copy))
            db.execute("UPDATE list_copies SET moved_to = ? WHERE moved_to = ? AND state = 'moved'", (new, copy))
        self._history(db, list_id, 'up', actor, now)
        self._ack(db, key, values)
        revision = int(db.execute('SELECT revision FROM packages WHERE id = ?', (list_id,)).fetchone()[0])
        return {'list_id': list_id, 'revision': revision, 'changed': [], 'deliverable_id': found[0], 'copy_id': new, 'moved': old}

    def import_markers(self, values: dict[str, Any], *, actor: str, idempotency_key: str | None) -> Outcome:
        """`list import`: the markers of one color of the timeline a `/tl` read (`read`) came back with become items."""
        return self._run('import', values, actor, idempotency_key, lambda db, now, key: self._import(db, now, actor, values))

    def sync(self, values: dict[str, Any], *, actor: str, idempotency_key: str | None) -> Outcome:
        """`list sync` (`/tlsync`): queue a read of every Timeline attached to the list. The items change when the Resolve worker has
        answered (`finish_sync`), not here."""
        return self._run('sync', values, actor, idempotency_key, lambda db, now, key: self._sync_start(db, actor, values, key))

    def detach(self, values: dict[str, Any], *, actor: str, idempotency_key: str | None) -> Outcome:
        """`list detach` (`/tloff`): the Timelines stop being synced and every item stays."""
        return self._run('detach', values, actor, idempotency_key, lambda db, now, key: self._detach(db, now, actor, values, key))

    def _run(self, verb: str, values: dict[str, Any], actor: str, idempotency_key: str | None, apply: _Apply) -> Outcome:
        if idempotency_key is not None and not idempotency_key.strip():
            return Refused(rule='idempotency_key', reason='A nonblank idempotency key is required')
        key = idempotency_key or secrets.token_hex(16)
        fingerprint = json.dumps({'verb': 'list ' + verb, 'actor': actor, **values, 'idempotency_key': key}, sort_keys=True, separators=(',', ':'))
        with self.registry._transaction() as db:
            previous = db.execute('SELECT fingerprint, result FROM verb_requests WHERE idempotency_key = ?', (key,)).fetchone()
            if previous:
                if previous[0] != fingerprint:
                    return Refused(rule='idempotency_key', reason='Idempotency key was used for a different request')
                return Done(result=json.loads(previous[1]))
            if not db.execute('SELECT 1 FROM persons WHERE id = ? AND active = 1', (actor,)).fetchone():
                return Refused(rule='person', reason='An active Person is required')
            outcome = apply(db, self.registry._clock(), key)
            if isinstance(outcome, (Refused, Ambiguous)):
                return outcome
            db.execute('INSERT INTO verb_requests VALUES (?, ?, ?)', (key, fingerprint, json.dumps(outcome)))
            return Done(result=outcome)

    @staticmethod
    def _history(db: Any, list_id: str, action: str, actor: str, at: float, number: int | None = None, detail: str | None = None) -> None:
        db.execute('INSERT INTO list_history (list_id, action, actor, at, item_number, detail) VALUES (?, ?, ?, ?, ?, ?)', (list_id, action, actor, at, number, detail))

    @staticmethod
    def _ack(db: Any, key: str, values: dict[str, Any]) -> None:
        """Queue the 👍 on the command message; the worker sends it once."""
        if type(values.get('chat')) is int and type(values.get('message')) is int:
            db.execute('INSERT OR IGNORE INTO list_acks (key, chat_id, message_id, emoji) VALUES (?, ?, ?, ?)', (f'list:ack:{key}', values['chat'], values['message'], ACK_EMOJI))

    @staticmethod
    def _bump(db: Any, list_id: str) -> int:
        db.execute('UPDATE packages SET revision = revision + 1 WHERE id = ?', (list_id,))
        return int(db.execute('SELECT revision FROM packages WHERE id = ?', (list_id,)).fetchone()[0])

    @staticmethod
    def _open_list(db: Any, list_id: object) -> tuple[str, str] | Refused:
        """`(Deliverable id, state)` of an open list, or the refusal."""
        row = db.execute("SELECT deliverable_id, state FROM packages WHERE id = ? AND kind = 'list'", (list_id,)).fetchone() if isinstance(list_id, str) else None
        if row is None:
            return Refused(rule='list', reason='List not found')
        if row[1] != 'open':
            return Refused(rule='state', reason='This list is closed')
        return str(row[0]), str(row[1])

    @staticmethod
    def _insert_items(db: Any, list_id: str, items: list[ParsedItem], actor: str, now: float) -> list[int]:
        """Number and store `items`. An item with an `origin` is a marker (`source='timeline'`): its timecode and the marker
        fields are kept in their own columns, and its `add` history row says which timeline it came from."""
        number = db.execute('SELECT COALESCE(MAX(number), 0) FROM list_items WHERE list_id = ?', (list_id,)).fetchone()[0]
        added: list[int] = []
        for item in items:
            number += 1
            origin = item.origin
            db.execute('INSERT INTO list_items (list_id, number, text, source, timecode, added_by, added_at, ticked_by, ticked_at, source_timeline, '
                       'marker_frame, marker_color, marker_name, marker_note, marker_duration) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                       (list_id, number, item.text, 'typed' if origin is None else 'timeline', origin.timecode if origin else None, actor, now,
                        actor if item.ticked else None, now if item.ticked else None,
                        *((None,) * 6 if origin is None else (origin.timeline, origin.frame, origin.color, origin.name, origin.note, origin.duration))))
            Lists._history(db, list_id, 'add', actor, now, number, None if origin is None else f'timeline {origin.timeline}')
            if item.ticked:
                Lists._history(db, list_id, 'tick', actor, now, number)
            added.append(number)
        return added

    def _projects(self, db: Any, values: dict[str, Any]) -> list[str] | Refused:
        if values.get('project'):
            from t6.chat_link import ChatLinks
            row = ChatLinks._resolve_project(db, values['project'])
            return [row[0]] if row else Refused(rule='project', reason='Project not found')
        if type(values.get('chat')) is int:
            topic = values.get('topic')
            projects = [row[0] for row in db.execute(
                "SELECT project_id FROM chat_links WHERE chat_id = ? AND state = 'active' AND (topic_id IS NULL OR topic_id = ?) "
                "GROUP BY project_id ORDER BY MIN(rowid)", (values['chat'], topic))]
            return projects or Refused(rule='chat', reason="This chat isn't linked to a Project")
        return Refused(rule='input', reason='Name a project, or make the list in a linked chat')

    @staticmethod
    def _label(code: str, episode: str | None) -> str:
        return f'{code} · {episode}' if episode else code

    def _make(self, db: Any, now: float, actor: str, values: dict[str, Any], key: str) -> Refused | Ambiguous | dict[str, Any]:
        parsed = parse_make(values['text'])
        if not parsed.heading:
            return Refused(rule='input', reason='Say what the list is: /list CODE name, then one item per line')
        if values.get('deliverable'):
            rows = db.execute('SELECT id, code, episode FROM deliverables WHERE id = ?', (values['deliverable'],)).fetchall()
            if not rows:
                return Refused(rule='deliverable', reason='Deliverable not found')
            code, name = split_code(parsed.heading, [rows[0][1]])
            chosen = rows[0]
        else:
            projects = self._projects(db, values)
            if isinstance(projects, Refused):
                return projects
            rows = db.execute(f"SELECT id, code, episode FROM deliverables WHERE project_id IN ({','.join('?' * len(projects))}) ORDER BY rowid", projects).fetchall()
            if not rows:
                return Refused(rule='deliverable', reason='This Project has no Deliverables yet')
            code, name = split_code(parsed.heading, {row[1] for row in rows})
            matches = [row for row in rows if code is not None and row[1].casefold() == code.casefold()]
            if len(matches) != 1:
                shown = matches or rows
                return Ambiguous(candidates=[{'deliverable': row[0], 'label': self._label(row[1], row[2])} for row in shown])
            chosen = matches[0]
        deliverable, deliverable_code = chosen[0], chosen[1]
        list_id = str(T6Id.mint(EntityKind.PACKAGE))
        db.execute("INSERT INTO packages VALUES (?, ?, ?, ?, '', '', NULL, '{}', '[]', 'open', NULL, 1)", (list_id, deliverable, KIND, actor))
        db.execute('INSERT INTO lists (package_id, name, owner, opened_at) VALUES (?, ?, ?, ?)', (list_id, name, actor, now))
        self._history(db, list_id, 'make', actor, now)
        self._insert_items(db, list_id, list(parsed.items), actor, now)
        if type(values.get('chat')) is int:
            db.execute('INSERT INTO list_copies (list_id, chat_id, topic_id) VALUES (?, ?, ?)', (list_id, values['chat'], values.get('topic')))
        self._ack(db, key, values)
        count = db.execute('SELECT COUNT(*) FROM list_items WHERE list_id = ?', (list_id,)).fetchone()[0]
        return {'list_id': list_id, 'revision': 1, 'changed': list(range(1, count + 1)), 'deliverable_id': deliverable, 'code': deliverable_code}

    def _add(self, db: Any, now: float, actor: str, values: dict[str, Any], key: str) -> Refused | Ambiguous | dict[str, Any]:
        found = self._open_list(db, values['list_id'])
        if isinstance(found, Refused):
            return found
        items = parse_items(values['text'])
        if not items:
            return Refused(rule='input', reason='Nothing to add. Put one item per line after /add')
        added = self._insert_items(db, values['list_id'], items, actor, now)
        self._ack(db, key, values)
        return {'list_id': values['list_id'], 'revision': self._bump(db, values['list_id']), 'changed': added, 'deliverable_id': found[0]}

    def _tick(self, db: Any, now: float, actor: str, values: dict[str, Any], ticked: bool, key: str) -> Refused | Ambiguous | dict[str, Any]:
        found = self._open_list(db, values['list_id'])
        if isinstance(found, Refused):
            return found
        list_id, numbers = values['list_id'], list(dict.fromkeys(values['numbers']))
        if not numbers:
            return Refused(rule='input', reason='Give the item numbers, like /done 3 5 or /done 3-7')
        rows = {row[0]: row for row in db.execute(f"SELECT number, ticked_at, dropped_at FROM list_items WHERE list_id = ? AND number IN ({','.join('?' * len(numbers))})", [list_id, *numbers])}
        missing = [number for number in numbers if number not in rows or rows[number][2] is not None]
        if missing:
            return Refused(rule='item', reason=('There is no item ' if len(missing) == 1 else 'There are no items ') + ', '.join(str(number) for number in missing))
        changed = [number for number in numbers if (rows[number][1] is None) == ticked]
        for number in changed:
            if ticked:
                db.execute('UPDATE list_items SET ticked_by = ?, ticked_at = ? WHERE list_id = ? AND number = ?', (actor, now, list_id, number))
            else:
                db.execute('UPDATE list_items SET ticked_by = NULL, ticked_at = NULL WHERE list_id = ? AND number = ?', (list_id, number))
            self._history(db, list_id, 'tick' if ticked else 'untick', actor, now, number)
        self._ack(db, key, values)
        revision = self._bump(db, list_id) if changed else int(db.execute('SELECT revision FROM packages WHERE id = ?', (list_id,)).fetchone()[0])
        return {'list_id': list_id, 'revision': revision, 'changed': changed, 'deliverable_id': found[0]}

    # Owner verbs (#744). Only the owner may run them; anyone else gets the one-line refusal.

    @staticmethod
    def _owned(db: Any, list_id: object, actor: str, *, closed: bool) -> tuple[str, str] | Refused:
        """`(Deliverable id, state)` of a list the actor owns and that is open (or, with `closed`, closed), or the refusal."""
        row = db.execute("SELECT p.deliverable_id, p.state, l.owner FROM packages p JOIN lists l ON l.package_id = p.id WHERE p.id = ? AND p.kind = 'list'",
                         (list_id,)).fetchone() if isinstance(list_id, str) else None
        if row is None:
            return Refused(rule='list', reason='List not found')
        if row[2] != actor:
            return Refused(rule='owner', reason='Only the owner of this list can do that')
        if closed and row[1] != 'closed':
            return Refused(rule='state', reason='This list is still open. Close it first, then /copy it')
        if not closed and row[1] != 'open':
            return Refused(rule='state', reason='This list is closed')
        return str(row[0]), str(row[1])

    def _drop(self, db: Any, now: float, actor: str, values: dict[str, Any], key: str) -> Refused | Ambiguous | dict[str, Any]:
        found = self._owned(db, values['list_id'], actor, closed=False)
        if isinstance(found, Refused):
            return found
        list_id, numbers = values['list_id'], list(dict.fromkeys(values['numbers']))
        if not numbers:
            return Refused(rule='input', reason='Give the item numbers, like /drop 4 or /drop 3-7')
        rows = {row[0]: row[1] for row in db.execute(f"SELECT number, dropped_at FROM list_items WHERE list_id = ? AND number IN ({','.join('?' * len(numbers))})", [list_id, *numbers])}
        missing = [number for number in numbers if number not in rows or rows[number] is not None]
        if missing:
            return Refused(rule='item', reason=('There is no item ' if len(missing) == 1 else 'There are no items ') + ', '.join(str(number) for number in missing))
        for number in numbers:
            db.execute('UPDATE list_items SET dropped_at = ? WHERE list_id = ? AND number = ?', (now, list_id, number))
            self._history(db, list_id, 'drop', actor, now, number)
        self._ack(db, key, values)
        return {'list_id': list_id, 'revision': self._bump(db, list_id), 'changed': numbers, 'deliverable_id': found[0]}

    def _owner(self, db: Any, now: float, actor: str, values: dict[str, Any], key: str) -> Refused | Ambiguous | dict[str, Any]:
        found = self._owned(db, values['list_id'], actor, closed=False)
        if isinstance(found, Refused):
            return found
        list_id, new = values['list_id'], values['owner']
        if not db.execute('SELECT 1 FROM persons WHERE id = ? AND active = 1', (new,)).fetchone():
            return Refused(rule='owner', reason='The new owner must be a known Person')
        if new != actor:
            db.execute('UPDATE lists SET owner = ? WHERE package_id = ?', (new, list_id))
            self._history(db, list_id, 'owner', actor, now, None, new)
        self._ack(db, key, values)
        revision = int(db.execute('SELECT revision FROM packages WHERE id = ?', (list_id,)).fetchone()[0])
        return {'list_id': list_id, 'revision': revision, 'changed': [], 'deliverable_id': found[0]}

    def _close(self, db: Any, now: float, actor: str, values: dict[str, Any], key: str) -> Refused | Ambiguous | dict[str, Any]:
        found = self._owned(db, values['list_id'], actor, closed=False)
        if isinstance(found, Refused):
            return found
        list_id = values['list_id']
        db.execute("UPDATE packages SET state = 'closed' WHERE id = ?", (list_id,))
        db.execute('UPDATE lists SET closed_at = ?, closed_by = ? WHERE package_id = ?', (now, actor, list_id))
        self._history(db, list_id, 'close', actor, now)
        revision = self._bump(db, list_id)
        self._on_close(db, list_id, actor, now)
        self._ack(db, key, values)
        return {'list_id': list_id, 'revision': revision, 'changed': [], 'deliverable_id': found[0]}

    LEDGER_KIND = 'list.ledger'
    """The internal job that writes the Notion ledger of a closed list (#745); its handler is `t6.worker.list_ledger`."""

    def _on_close(self, db: Any, list_id: str, actor: str, now: float) -> None:
        """The close hook: runs once, inside the transaction that closes the list, after the `close` history row is written.

        It queues the ledger job in that same transaction, so the job exists exactly when the list is closed and never
        for a list that stays open. The key is the list id: one job per list. The worker closes the copies on its own
        (edit to "Closed · see Notion", unpin) from `packages.state`.
        """
        from t6.worker.internal_queue import InternalJobQueue

        InternalJobQueue(self.registry, clock=self.registry._clock).submit('main', self.LEDGER_KIND, list_id, {'list_id': list_id}, db=db)

    def _copy(self, db: Any, now: float, actor: str, values: dict[str, Any], key: str) -> Refused | Ambiguous | dict[str, Any]:
        found = self._owned(db, values['list_id'], actor, closed=True)
        if isinstance(found, Refused):
            return found
        old = values['list_id']
        items = db.execute('SELECT text, source, timecode FROM list_items WHERE list_id = ? AND ticked_at IS NULL AND dropped_at IS NULL AND marker_removed_at IS NULL ORDER BY number', (old,)).fetchall()
        if not items:
            return Refused(rule='items', reason='Nothing to copy: every item is ticked or dropped')
        name = db.execute('SELECT name FROM lists WHERE package_id = ?', (old,)).fetchone()[0]
        new = str(T6Id.mint(EntityKind.PACKAGE))
        db.execute("INSERT INTO packages VALUES (?, ?, ?, ?, '', '', NULL, '{}', '[]', 'open', NULL, 1)", (new, found[0], KIND, actor))
        db.execute('INSERT INTO lists (package_id, name, owner, opened_at, copied_from) VALUES (?, ?, ?, ?, ?)', (new, name, actor, now, old))
        self._history(db, new, 'make', actor, now, None, f'copy of {old}')
        for number, (text, source, timecode) in enumerate(items, 1):
            db.execute('INSERT INTO list_items (list_id, number, text, source, timecode, added_by, added_at) VALUES (?, ?, ?, ?, ?, ?, ?)', (new, number, text, source, timecode, actor, now))
            self._history(db, new, 'add', actor, now, number)
        self._history(db, old, 'copy', actor, now, None, new)
        if type(values.get('chat')) is int:
            db.execute('INSERT INTO list_copies (list_id, chat_id, topic_id) VALUES (?, ?, ?)', (new, values['chat'], values.get('topic')))
        self._ack(db, key, values)
        return {'list_id': new, 'revision': 1, 'changed': list(range(1, len(items) + 1)), 'deliverable_id': found[0]}

    def _import(self, db: Any, now: float, actor: str, values: dict[str, Any]) -> Refused | Ambiguous | dict[str, Any]:
        found = self._open_list(db, values['list_id'])
        if isinstance(found, Refused):
            return found
        read = db.execute('SELECT state, actor, timeline, label, markers FROM list_tl_reads WHERE id = ? AND list_id = ?', (values['read'], values['list_id'])).fetchone()
        if read is None or read[1] != actor:
            return Refused(rule='read', reason='No /tl read of yours for this list')
        if read[0] != 'pick-color':
            return Refused(rule='state', reason='That /tl read is already imported' if read[0] in ('imported', 'closed') else 'That /tl read has no markers to import')
        color = str(values['color'])
        chosen = [m for m in json.loads(read[4]) if m['color'].casefold() == color.casefold()]
        if not chosen:
            return Refused(rule='color', reason=f'The timeline has no {color} markers')
        # A marker that is already an item (same timeline, name and frame) is not added twice; a dropped item is gone, so it can come back.
        have = {(row[0], row[1], row[2]) for row in db.execute('SELECT source_timeline, marker_name, marker_frame FROM list_items WHERE list_id = ? AND source_timeline IS NOT NULL AND dropped_at IS NULL AND timeline_detached_at IS NULL', (values['list_id'],))}
        new = [marker for marker in chosen if (read[2], marker['name'], marker['frame']) not in have]
        items = [marker_item(MarkerOrigin(read[2], m['frame'], m['color'], m['name'], m['note'], m['duration'], m['timecode'] or None)) for m in new]
        added = self._insert_items(db, values['list_id'], items, actor, now)
        skipped = len(chosen) - len(new)
        summary = f"Imported {len(added)} {chosen[0]['color']} marker{'' if len(added) == 1 else 's'} from {read[3]}" + (f' ({skipped} already on the list)' if skipped else '') + '.'
        db.execute("UPDATE list_tl_reads SET state = 'imported', summary = ? WHERE id = ?", (summary, values['read']))
        revision = self._bump(db, values['list_id']) if added else int(db.execute('SELECT revision FROM packages WHERE id = ?', (values['list_id'],)).fetchone()[0])
        return {'list_id': values['list_id'], 'revision': revision, 'changed': added, 'deliverable_id': found[0]}

    # `/tlsync` and `/tloff` (#752). A Timeline is attached to a list while some item has its stamp in `source_timeline` and has not
    # been detached. A sync reads again on demand only; it matches by marker name, then frame, never by the item text.

    _ATTACHED = 'list_id = ? AND source_timeline IS NOT NULL AND timeline_detached_at IS NULL'

    def _attached(self, db: Any, list_id: str) -> list[str]:
        return [row[0] for row in db.execute(f'SELECT DISTINCT source_timeline FROM list_items WHERE {self._ATTACHED} ORDER BY source_timeline', (list_id,))]

    def _sync_start(self, db: Any, actor: str, values: dict[str, Any], key: str) -> Refused | Ambiguous | dict[str, Any]:
        from t6.resolve.stamp_jobs import ResolveStampJobs
        found = self._open_list(db, values['list_id'])
        if isinstance(found, Refused):
            return found
        stamps = self._attached(db, values['list_id'])
        if not stamps:
            return Refused(rule='timeline', reason='This list has no Timeline attached. Reply /tl to it to import one.')
        project = db.execute('SELECT project_id FROM deliverables WHERE id = ?', (found[0],)).fetchone()[0]
        sync = 'ls' + hashlib.sha256(key.encode()).hexdigest()[:12]
        jobs: dict[str, int | None] = {}
        labels: dict[str, str] = {}
        for stamp in stamps:
            row = db.execute("SELECT t.label, m.ref FROM timelines t LEFT JOIN media_locations m ON m.id = t.resolve_media_id AND m.active = 1 "
                             "WHERE t.id = ? AND t.stamp_state = 'stamped'", (stamp,)).fetchone()
            labels[stamp] = str(row[0]) if row else stamp
            jobs[stamp] = ResolveStampJobs(self.registry).enqueue_markers(db, project=project, resolve_project=row[1], stamp=stamp, read=sync) if row and row[1] else None
        if all(job is None for job in jobs.values()):
            return Refused(rule='timeline', reason='The attached Timeline is not stamped any more, so it cannot be read.')
        chat = values.get('chat') if type(values.get('chat')) is int else None
        db.execute("INSERT INTO list_tl_syncs (id, list_id, actor, chat_id, topic_id, state, jobs, labels) VALUES (?, ?, ?, ?, ?, 'reading', ?, ?)",
                   (sync, values['list_id'], actor, chat, values.get('topic') if type(values.get('topic')) is int else None, json.dumps(jobs), json.dumps(labels)))
        self._ack(db, key, values)
        revision = int(db.execute('SELECT revision FROM packages WHERE id = ?', (values['list_id'],)).fetchone()[0])
        return {'list_id': values['list_id'], 'revision': revision, 'changed': [], 'deliverable_id': found[0]}

    def _detach(self, db: Any, now: float, actor: str, values: dict[str, Any], key: str) -> Refused | Ambiguous | dict[str, Any]:
        found = self._open_list(db, values['list_id'])
        if isinstance(found, Refused):
            return found
        stamps = self._attached(db, values['list_id'])
        if not stamps:
            return Refused(rule='timeline', reason='This list has no Timeline attached.')
        db.execute(f'UPDATE list_items SET timeline_detached_at = ? WHERE {self._ATTACHED}', (now, values['list_id']))
        self._history(db, values['list_id'], 'detach', actor, now, None, 'timeline ' + ', '.join(stamps))
        self._ack(db, key, values)
        return {'list_id': values['list_id'], 'revision': self._bump(db, values['list_id']), 'changed': [], 'deliverable_id': found[0]}

    def finish_sync(self, sync: str, reads: dict[str, list[dict[str, Any]] | str]) -> None:
        """Apply the answers of the Resolve worker to the list a `/tlsync` was made for, once. `reads` has, per Timeline stamp, its
        markers as read now, or the reason it could not be read. The change is written as the Person who typed `/tlsync`. A list that was
        closed meanwhile is left as it is."""
        with self.registry._transaction() as db:
            row = db.execute("SELECT list_id, actor, chat_id, labels FROM list_tl_syncs WHERE id = ? AND state = 'reading'", (sync,)).fetchone()
            if row is None:
                return
            list_id, actor, chat, labels = row[0], row[1], row[2], json.loads(row[3])
            now = self.registry._clock()
            lines: list[str] = []
            touched = False
            if isinstance(self._open_list(db, list_id), Refused):
                lines.append('This list is closed, so nothing changed.')
            else:
                for stamp, read in reads.items():
                    label = labels.get(stamp, stamp)
                    if isinstance(read, str):
                        lines.append(f'Could not read {label}: {read}')
                        continue
                    added, removed, moved, back = self._sync_one(db, list_id, stamp, read, actor, now)
                    counts = [f'{len(numbers)} {word}' for numbers, word in ((added, 'added'), (removed, 'removed'), (moved, 'changed'), (back, 'back')) if numbers]
                    lines.append(f"Synced {label}: {', '.join(counts)}." if counts else f'{label} is up to date.')
                    touched = touched or bool(counts)
                if any(not isinstance(read, str) for read in reads.values()):
                    self._history(db, list_id, 'sync', actor, now, None, ' '.join(lines))
                if touched:
                    self._bump(db, list_id)
            db.execute('UPDATE list_tl_syncs SET state = ?, summary = ? WHERE id = ?', ('applied' if chat is not None else 'closed', '\n'.join(lines), sync))

    def _sync_one(self, db: Any, list_id: str, stamp: str, markers: list[dict[str, Any]], actor: str, now: float) -> tuple[list[int], list[int], list[int], list[int]]:
        """Match one Timeline's items to its markers as read now. Returns the item numbers added, removed (struck through), changed
        (moved or renamed) and brought back (a struck item whose marker is on the timeline again). A dropped item takes its marker
        and is left alone, so a sync never brings a dropped item back. A new marker is added only in a color the Timeline already
        has on the list."""
        rows = db.execute('SELECT number, text, marker_frame, marker_color, marker_name, marker_note, marker_duration, timecode, marker_removed_at, dropped_at '
                          'FROM list_items WHERE list_id = ? AND source_timeline = ? AND timeline_detached_at IS NULL ORDER BY number', (list_id, stamp)).fetchall()
        if not rows:
            return [], [], [], []
        by_number = {row[0]: row for row in rows}
        pairs = match_markers([(row[0], row[4] or '', row[2], row[8] is not None) for row in rows], [(m['name'], m['frame']) for m in markers])
        colors = {str(row[3]).casefold() for row in rows}
        removed, moved, back = [], [], []
        for number, (_, text, frame, color, name, note, duration, timecode, removed_at, dropped_at) in by_number.items():
            if number not in pairs:
                if removed_at is None and dropped_at is None:
                    db.execute('UPDATE list_items SET marker_removed_at = ? WHERE list_id = ? AND number = ?', (now, list_id, number))
                    self._history(db, list_id, 'marker_removed', actor, now, number)
                    removed.append(number)
                continue
            marker = markers[pairs[number]]
            if dropped_at is not None:
                continue
            if removed_at is not None:
                db.execute('UPDATE list_items SET marker_removed_at = NULL WHERE list_id = ? AND number = ?', (list_id, number))
                self._history(db, list_id, 'marker_back', actor, now, number)
                back.append(number)
            origin = MarkerOrigin(stamp, marker['frame'], marker['color'], marker['name'], marker['note'], marker['duration'], marker['timecode'] or None)
            if (origin.frame, origin.color, origin.name, origin.note, origin.duration, origin.timecode) == (frame, color, name or '', note or '', duration, timecode):
                continue
            # The line is rewritten only while it is still the one the import made; a text someone changed is theirs.
            was = marker_item(MarkerOrigin(stamp, frame, color, name or '', note or '', duration or 0, timecode)).text
            shown = marker_item(origin).text if text == was else text
            db.execute('UPDATE list_items SET text = ?, timecode = ?, marker_frame = ?, marker_color = ?, marker_name = ?, marker_note = ?, marker_duration = ? '
                       'WHERE list_id = ? AND number = ?', (shown, origin.timecode, origin.frame, origin.color, origin.name, origin.note, origin.duration, list_id, number))
            if origin.frame != frame:
                self._history(db, list_id, 'marker_moved', actor, now, number, f'{timecode or f"frame {frame}"} → {origin.timecode or f"frame {origin.frame}"}')
            if origin.name != (name or ''):
                self._history(db, list_id, 'marker_renamed', actor, now, number, f'{name or ""} → {origin.name}')
            if origin.frame != frame or origin.name != (name or ''):
                moved.append(number)
            elif shown != text:
                self._bump(db, list_id)  # a note or color read again, shown in the line: no history row, but every copy must be edited
        taken = set(pairs.values())
        fresh = [marker_item(MarkerOrigin(stamp, m['frame'], m['color'], m['name'], m['note'], m['duration'], m['timecode'] or None))
                 for index, m in enumerate(markers) if index not in taken and m['color'].casefold() in colors]
        return self._insert_items(db, list_id, fresh, actor, now), removed, moved, back

    # `/tl`: pick a stamped Timeline of the Project, read its markers (a Resolve worker job that only reads), pick a color.

    def start_tl(self, *, actor: str, chat: int, topic: int | None, list_id: str, key: str, message: int | None = None) -> str | Refused:
        """Begin a `/tl` for `list_id`: keep the Project's stamped Timelines to choose from; the worker asks which. The same command
        key gives the same read. A list with no stamped Timeline is refused."""
        with self.registry._transaction() as db:
            found = self._open_list(db, list_id)
            if isinstance(found, Refused):
                return found
            rows = db.execute("SELECT t.id, t.label, m.ref FROM packages p JOIN deliverables d ON d.id = p.deliverable_id JOIN timelines t ON t.project_id = d.project_id "
                              "JOIN media_locations m ON m.id = t.resolve_media_id WHERE p.id = ? AND t.stamp_state = 'stamped' AND m.active = 1 ORDER BY t.label, t.id", (list_id,)).fetchall()
            if not rows:
                return Refused(rule='timeline', reason="This Project has no stamped Timelines. Link one with `timeline link` first.")
            read = 'lt' + hashlib.sha256(key.encode()).hexdigest()[:12]
            db.execute("INSERT OR IGNORE INTO list_tl_reads (id, list_id, actor, chat_id, topic_id, state, options) VALUES (?, ?, ?, ?, ?, 'pick-timeline', ?)",
                       (read, list_id, actor, chat, topic, json.dumps([{'stamp': r[0], 'label': r[1], 'resolve_project': r[2]} for r in rows])))
            self._ack(db, key, {'chat': chat, 'message': message})
            return read

    def pick_timeline(self, read: str, option: int, actor: str) -> bool:
        """The Person who typed `/tl` tapped a Timeline: queue the Resolve read (once) and wait for it. False when the tap is not theirs,
        the read is not waiting for a Timeline, the list is closed, or there is no such button."""
        from t6.resolve.stamp_jobs import ResolveStampJobs
        with self.registry._transaction() as db:
            row = db.execute("SELECT r.options, d.project_id FROM list_tl_reads r JOIN packages p ON p.id = r.list_id JOIN deliverables d ON d.id = p.deliverable_id "
                             "WHERE r.id = ? AND r.actor = ? AND r.state = 'pick-timeline' AND p.state = 'open'", (read, actor)).fetchone()
            options = json.loads(row[0]) if row else []
            if not row or not 0 <= option < len(options):
                return False
            chosen = options[option]
            job = ResolveStampJobs(self.registry).enqueue_markers(db, project=row[1], resolve_project=chosen['resolve_project'], stamp=chosen['stamp'], read=read)
            db.execute("UPDATE list_tl_reads SET state = 'reading', timeline = ?, label = ?, job_id = ? WHERE id = ?", (chosen['stamp'], chosen['label'], job, read))
        return True

    def read_color(self, read: str, option: int, actor: str) -> tuple[str, str] | None:
        """`(list id, color)` of the color button `option` of a read, for the Person who typed `/tl`. An imported read still answers, so a
        tap sent again with its key gets the first answer; the `list import` verb refuses a new key for it."""
        with self.registry._transaction() as db:
            row = db.execute("SELECT list_id, colors FROM list_tl_reads WHERE id = ? AND actor = ? AND state IN ('pick-color', 'imported', 'closed')", (read, actor)).fetchone()
        colors = json.loads(row[1]) if row else []
        return (str(row[0]), str(colors[option][0])) if row and 0 <= option < len(colors) else None

    # Reads.

    def ledger(self, list_id: str) -> LedgerList | None:
        """What the Notion ledger shows of a closed list, with Person ids for the people, or None when there is no such closed list."""
        with self.registry._transaction() as db:
            row = db.execute("SELECT l.name, d.code, d.episode, l.owner, l.opened_at, l.closed_at, l.closed_by, d.id, d.project_id "
                             "FROM packages p JOIN lists l ON l.package_id = p.id JOIN deliverables d ON d.id = p.deliverable_id "
                             "WHERE p.id = ? AND p.kind = 'list' AND p.state = 'closed' AND l.closed_at IS NOT NULL", (list_id,)).fetchone()
            if row is None:
                return None
            items = tuple(LedgerItem(*item) for item in db.execute(
                'SELECT number, text, ticked_by, ticked_at, timecode FROM list_items WHERE list_id = ? AND dropped_at IS NULL AND marker_removed_at IS NULL ORDER BY number', (list_id,)))
        return LedgerList(list_id, row[0], self._label(row[1], row[2]), row[3], row[4], row[5], row[6], items, row[7], row[8])

    def view(self, list_id: str) -> tuple[ListView, int] | None:
        """What a copy shows now, with the revision it shows."""
        with self.registry._transaction() as db:
            return self._view(db, list_id)

    @staticmethod
    def _view(db: Any, list_id: str) -> tuple[ListView, int] | None:
        row = db.execute("SELECT l.name, d.code, p.state, p.revision FROM packages p JOIN lists l ON l.package_id = p.id JOIN deliverables d ON d.id = p.deliverable_id WHERE p.id = ? AND p.kind = 'list'", (list_id,)).fetchone()
        if row is None:
            return None
        items = tuple(ListItemView(number, text, ticked_at is not None, dropped_at is not None, removed=removed_at is not None)
                      for number, text, ticked_at, dropped_at, removed_at in db.execute('SELECT number, text, ticked_at, dropped_at, marker_removed_at FROM list_items WHERE list_id = ? ORDER BY number', (list_id,)))
        return ListView(row[1], row[0], items, closed=row[2] == 'closed'), int(row[3])

    def item(self, list_id: str, number: int) -> dict[str, Any] | None:
        """One item as the panel shows it: the list's code, name and state, the item's text and whether it is ticked or dropped. None when there is no such item."""
        with self.registry._transaction() as db:
            row = db.execute("SELECT d.code, l.name, p.state, i.text, i.ticked_at, i.dropped_at, i.marker_removed_at FROM list_items i JOIN packages p ON p.id = i.list_id JOIN lists l ON l.package_id = p.id "
                             "JOIN deliverables d ON d.id = p.deliverable_id WHERE i.list_id = ? AND i.number = ?", (list_id, number)).fetchone()
        if row is None:
            return None
        return {'code': row[0], 'name': row[1], 'closed': row[2] == 'closed', 'number': number, 'text': row[3], 'ticked': row[4] is not None, 'dropped': row[5] is not None, 'removed': row[6] is not None}

    def index_rows(self, now: float, *, projects: list[str] | None = None, person: str | None = None) -> list[ListRow]:
        """Every open list of `projects`, or every open list `person` owns or ticked an item in, as the `/lists` index shows it."""
        start = day_start(now)
        where, args = ['p.kind = \'list\'', 'p.state = \'open\''], []
        if projects is not None:
            where.append(f"d.project_id IN ({','.join('?' * len(projects))})")
            args += projects
        if person is not None:
            where.append("(l.owner = ? OR EXISTS (SELECT 1 FROM list_history t WHERE t.list_id = p.id AND t.action = 'tick' AND t.actor = ?))")
            args += [person, person]
        with self.registry._transaction() as db:
            rows = db.execute(
                "SELECT p.id, d.code, d.episode, l.name, l.opened_at, "
                "(SELECT COUNT(*) FROM list_items i WHERE i.list_id = p.id AND i.dropped_at IS NULL AND i.marker_removed_at IS NULL AND i.ticked_at IS NOT NULL), "
                "(SELECT COUNT(*) FROM list_items i WHERE i.list_id = p.id AND i.dropped_at IS NULL AND i.marker_removed_at IS NULL), "
                "(SELECT MAX(h.at) FROM list_history h WHERE h.list_id = p.id), "
                "(SELECT COUNT(*) FROM list_history h WHERE h.list_id = p.id AND h.action = 'tick' AND h.at >= ?), "
                "(SELECT COUNT(*) FROM list_history h WHERE h.list_id = p.id AND h.action = 'untick' AND h.at >= ?), "
                "(SELECT MAX(h.at) FROM list_history h WHERE h.list_id = p.id AND h.action = 'tick') "
                f"FROM packages p JOIN lists l ON l.package_id = p.id JOIN deliverables d ON d.id = p.deliverable_id WHERE {' AND '.join(where)} ORDER BY p.rowid",
                [start, start, *args]).fetchall()
        return [ListRow(row[0], row[1], row[2], row[3], row[5], row[6], row[7] if row[7] is not None else row[4], max(0, row[8] - row[9]), row[10]) for row in rows]

    def find_by_copy(self, chat: int, message_id: int, *, moved: bool = False) -> str | None:
        """The list a Telegram message in `chat` is a copy of, or None. `moved=True` also finds a copy that now says "Moved ↓" (for `/up`)."""
        states = ('live', 'moved') if moved else ('live',)
        with self.registry._transaction() as db:
            row = db.execute(f"SELECT list_id FROM list_copies WHERE chat_id = ? AND message_id = ? AND state IN ({','.join('?' * len(states))}) ORDER BY id DESC", (chat, message_id, *states)).fetchone()
        return str(row[0]) if row else None

    def history(self, list_id: str) -> list[dict[str, Any]]:
        """Every action on the list, oldest first, with the item's text where the action names an item."""
        with self.registry._transaction() as db:
            rows = db.execute("SELECT h.id, h.action, h.actor, h.at, h.item_number, h.detail, i.text, i.source FROM list_history h "
                              "LEFT JOIN list_items i ON i.list_id = h.list_id AND i.number = h.item_number WHERE h.list_id = ? ORDER BY h.id", (list_id,)).fetchall()
        return [dict(zip(('id', 'action', 'actor', 'at', 'item_number', 'detail', 'item_text', 'source'), row)) for row in rows]

    # Deliverable buttons: a `/list` whose code matches none or several Deliverables waits for a tap.

    def start_draft(self, *, actor: str, chat: int, topic: int | None, request: dict[str, Any], options: list[dict[str, Any]], key: str) -> str:
        """Keep the `/list` input and the Deliverables to choose from. The same command key gives the same draft."""
        draft = 'ld' + hashlib.sha256(key.encode()).hexdigest()[:12]
        with self.registry._transaction() as db:
            db.execute("INSERT OR IGNORE INTO list_drafts (id, actor, chat_id, topic_id, request, options, state) VALUES (?, ?, ?, ?, ?, ?, 'open')",
                       (draft, actor, chat, topic, json.dumps(request), json.dumps(options)))
        return draft

    def take_draft(self, draft: str, option: int, actor: str) -> tuple[dict[str, Any], dict[str, Any]] | None:
        """The stored request and the chosen option, for the Person who typed the command and only while the draft is open."""
        with self.registry._transaction() as db:
            row = db.execute("SELECT request, options FROM list_drafts WHERE id = ? AND actor = ? AND state = 'open'", (draft, actor)).fetchone()
        if row is None:
            return None
        options = json.loads(row[1])
        return (json.loads(row[0]), options[option]) if 0 <= option < len(options) else None

    def finish_draft(self, draft: str) -> None:
        with self.registry._transaction() as db:
            db.execute("UPDATE list_drafts SET state = 'used' WHERE id = ?", (draft,))
