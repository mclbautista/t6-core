"""Ad-hoc lists (spec #739): a Package of kind `list` on one Deliverable, with numbered items and append-only history.

This module owns the tables `lists`, `list_items`, `list_history`, `list_copies`, `list_acks` and `list_drafts` (migration 72).
The rules that need no database (parsing a body, numbering ranges, the text of a copy) are in `t6.domain.list_rules`; the
rows every verb writes the same way (the idempotent run, history, the 👍, revisions, items) are in `t6.deliverables.lists.store`; the
Timeline half (`/tl`, `/tlsync`, `/tloff`) is `t6.deliverables.lists.timelines`; the worker that posts and edits the copies is
`t6.apps.worker.lists`; the chat commands that call these verbs are in `t6.apps.server.list_commands`.

A list is a `packages` row with `kind = 'list'` and its own states, `open` and `closed`, so `PackageStore.list` and the floor
reads (which read `delivery` Packages only) never see it. Its `revision` goes up on every change, and a copy is up to date
when its `rendered_revision` equals it.

Item text from `/list` and `/add` is verb input (ADR 0007): it is stored here, in the list's own tables, and nothing else
from the chat is.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any

from t6.domain.list_index import ListRow, day_start, matches
from t6.domain.list_ledger import LedgerItem, LedgerList
from t6.domain.list_rules import ListItemView, ListView, continues_text, parse_items, parse_make, split_code
from t6.ids import EntityKind, T6Id
from t6.deliverables.lists.store import ACK_EMOJI, KIND, ack, bump, history, insert_items, insert_package, label, open_list, placeholders, revision, run
from t6.deliverables.lists.timelines import ListTimelines
from t6.projects.registry.sqlite import SqliteProjectRegistry
from t6.verbs import Ambiguous, NeedsPerson, Outcome, Refused

__all__ = ['ACK_EMOJI', 'KIND', 'Lists']


class Lists:
    def __init__(self, registry: SqliteProjectRegistry) -> None:
        self.registry = registry
        self.timelines = ListTimelines(registry)

    # Writes. Each one is idempotent by key, like the other studio verbs, and needs only an active Person.

    def make(self, values: dict[str, Any], *, actor: str, idempotency_key: str | None) -> Outcome:
        return run(self.registry, 'make', values, actor, idempotency_key, lambda db, now, key: self._make(db, now, actor, values, key))

    def add(self, values: dict[str, Any], *, actor: str, idempotency_key: str | None) -> Outcome:
        return run(self.registry, 'add', values, actor, idempotency_key, lambda db, now, key: self._add(db, now, actor, values, key))

    def tick(self, values: dict[str, Any], *, actor: str, idempotency_key: str | None, ticked: bool = True) -> Outcome:
        verb = 'tick' if ticked else 'untick'
        return run(self.registry, verb, values, actor, idempotency_key, lambda db, now, key: self._tick(db, now, actor, values, ticked, key))

    def drop(self, values: dict[str, Any], *, actor: str, idempotency_key: str | None) -> Outcome:
        return run(self.registry, 'drop', values, actor, idempotency_key, lambda db, now, key: self._drop(db, now, actor, values, key))

    def owner(self, values: dict[str, Any], *, actor: str, idempotency_key: str | None) -> Outcome:
        return run(self.registry, 'owner', values, actor, idempotency_key, lambda db, now, key: self._owner(db, now, actor, values, key))

    def close(self, values: dict[str, Any], *, actor: str, idempotency_key: str | None) -> Outcome:
        return run(self.registry, 'close', values, actor, idempotency_key, lambda db, now, key: self._close(db, now, actor, values, key))

    def copy(self, values: dict[str, Any], *, actor: str, idempotency_key: str | None) -> Outcome:
        return run(self.registry, 'copy', values, actor, idempotency_key, lambda db, now, key: self._copy(db, now, actor, values, key))

    def wake(self, list_id: str, chat: int, topic: int | None, actor: str, *, idempotency_key: str | None = None, message: int | None = None) -> Outcome:
        """Bring an open list back to the bottom of `chat` (and `topic`): the `/up` command and, later, a tap on a `/lists` line.

        Posts a new copy there (the worker pins it, and it becomes the copy that chat's edits go to) and marks the live
        copy there as `moved`: the worker unpins it and edits it to "Moved ↓" with a link to the new one. Copies in other
        chats and topics stay as they are. `chat` must be linked to the list's Project. Pass `message` (the command
        message) to get the 👍; leave it out when there is none. Without a key every call wakes the list again.
        """
        values: dict[str, Any] = {'list_id': list_id, 'chat': chat, 'topic': topic, 'message': message}
        return run(self.registry, 'up', values, actor, idempotency_key, lambda db, now, key: self._wake(db, now, actor, values, key))

    def resync(self, values: dict[str, Any], *, actor: str, idempotency_key: str | None) -> Outcome:
        """`list resync` (`/sync`): every live copy of the list is edited again now, which repairs an edit that was missed, and when a
        Timeline is attached it is read again like `/tlsync`. History row `sync`."""
        return run(self.registry, 'resync', values, actor, idempotency_key, lambda db, now, key: self._resync(db, now, actor, values, key))

    # The Timeline verbs are `t6.deliverables.lists.timelines`.

    def import_markers(self, values: dict[str, Any], *, actor: str, idempotency_key: str | None) -> Outcome:
        """`list import`: the markers of one color of the timeline a `/tl` read (`read`) came back with become items."""
        return self.timelines.import_markers(values, actor=actor, idempotency_key=idempotency_key)

    def sync(self, values: dict[str, Any], *, actor: str, idempotency_key: str | None) -> Outcome:
        """`list sync` (`/tlsync`): queue a read of every Timeline attached to the list (`finish_sync` applies the answer)."""
        return self.timelines.sync(values, actor=actor, idempotency_key=idempotency_key)

    def detach(self, values: dict[str, Any], *, actor: str, idempotency_key: str | None) -> Outcome:
        """`list detach` (`/tloff`): the Timelines stop being synced and every item stays."""
        return self.timelines.detach(values, actor=actor, idempotency_key=idempotency_key)

    def finish_sync(self, sync: str, reads: dict[str, list[dict[str, Any]] | str]) -> None:
        self.timelines.finish_sync(sync, reads)

    def start_tl(self, *, actor: str, chat: int, topic: int | None, list_id: str, key: str, message: int | None = None) -> str | Refused:
        return self.timelines.start_tl(actor=actor, chat=chat, topic=topic, list_id=list_id, key=key, message=message)

    def pick_timeline(self, read: str, option: int, actor: str) -> bool | Refused:
        return self.timelines.pick_timeline(read, option, actor)

    def pick_mac(self, read: str, option: int, actor: str) -> bool:
        return self.timelines.pick_mac(read, option, actor)

    def sync_mac_asked(self, *, actor: str, chat: int, topic: int | None, list_id: str, key: str, command: str, message: int | None) -> Refused | bool:
        return self.timelines.sync_mac_asked(actor=actor, chat=chat, topic=topic, list_id=list_id, key=key, command=command, message=message)

    def ask_sync_mac(self, *, actor: str, chat: int, topic: int | None, list_id: str, key: str, command: str, message: int | None,
                     choices: list[dict[str, str]]) -> Refused | None:
        return self.timelines.ask_sync_mac(actor=actor, chat=chat, topic=topic, list_id=list_id, key=key, command=command, message=message, choices=choices)

    def claim_sync_mac(self, ask: str, option: int, actor: str, key: str) -> dict[str, Any] | bool | None:
        return self.timelines.claim_sync_mac(ask, option, actor, key)

    def finish_sync_mac(self, ask: str, key: str, mac: str, accepted: bool) -> None:
        self.timelines.finish_sync_mac(ask, key, mac, accepted)

    def release_sync_mac(self, ask: str, key: str) -> None:
        self.timelines.release_sync_mac(ask, key)

    def read_chat(self, read: str) -> tuple[int, int | None] | None:
        return self.timelines.read_chat(read)

    def read_color(self, read: str, option: int, actor: str) -> tuple[str, str] | None:
        return self.timelines.read_color(read, option, actor)

    def _resync(self, db: Any, now: float, actor: str, values: dict[str, Any], key: str) -> Refused | Ambiguous | NeedsPerson | dict[str, Any]:
        found = open_list(db, values['list_id'])
        if isinstance(found, Refused):
            return found
        list_id = values['list_id']
        if self.timelines.attached(db, list_id):
            read = self.timelines.read_start(db, actor, values, key)
            # A Timeline that cannot be read any more does not undo the repair of the copies. A Mac still to choose, or one named
            # that cannot read, changes nothing.
            if isinstance(read, NeedsPerson) or (values.get('host') is not None and isinstance(read, Refused)):
                return read
        history(db, list_id, 'sync', actor, now)
        ack(db, key, values)
        return {'list_id': list_id, 'revision': bump(db, list_id), 'changed': [], 'deliverable_id': found[0]}  # a new revision: every live copy is edited again

    def _wake(self, db: Any, now: float, actor: str, values: dict[str, Any], key: str) -> Refused | Ambiguous | dict[str, Any]:
        found = open_list(db, values['list_id'])
        if isinstance(found, Refused):
            return found
        list_id, chat, topic = values['list_id'], values['chat'], values['topic']
        if (refused := self._unlinked(db, found[0], chat, topic)) is not None:
            return refused
        old = [row[0] for row in db.execute("SELECT id FROM list_copies WHERE list_id = ? AND chat_id = ? AND topic_id IS ? AND state = 'live' ORDER BY id", (list_id, chat, topic))]
        new = int(db.execute('INSERT INTO list_copies (list_id, chat_id, topic_id) VALUES (?, ?, ?)', (list_id, chat, topic)).lastrowid)
        for copy in old:
            # A copy that was never posted has nothing to edit, so it is done at once.
            db.execute("UPDATE list_copies SET state = 'moved', moved_to = ?, moved_done = (notify_ref IS NULL) WHERE id = ?", (new, copy))
            db.execute("UPDATE list_copies SET moved_to = ? WHERE moved_to = ? AND state = 'moved'", (new, copy))
        history(db, list_id, 'up', actor, now)
        ack(db, key, values)
        return {'list_id': list_id, 'revision': revision(db, list_id), 'changed': [], 'deliverable_id': found[0], 'copy_id': new, 'moved': old}

    @staticmethod
    def _unlinked(db: Any, deliverable: str, chat: object, topic: object) -> Refused | None:
        """The refusal when `chat` (and `topic`) has no active link to the Deliverable's Project, so a copy may not go there; None when it may."""
        linked = db.execute(
            "SELECT 1 FROM chat_links k JOIN deliverables d ON d.project_id = k.project_id WHERE d.id = ? AND k.state = 'active' AND k.chat_id = ? AND (k.topic_id IS NULL OR k.topic_id = ?)",
            (deliverable, chat, topic)).fetchone()
        return None if linked else Refused(rule='chat', reason="This chat isn't linked to the list's Project")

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
            rows = db.execute(f"SELECT id, code, episode FROM deliverables WHERE project_id IN ({placeholders(projects)}) ORDER BY rowid", projects).fetchall()
            if not rows:
                return Refused(rule='deliverable', reason='This Project has no Deliverables yet')
            code, name = split_code(parsed.heading, {row[1] for row in rows})
            matches = [row for row in rows if code is not None and row[1].casefold() == code.casefold()]
            if len(matches) != 1:
                shown = matches or rows
                return Ambiguous(candidates=[{'deliverable': row[0], 'label': label(row[1], row[2])} for row in shown])
            chosen = matches[0]
        deliverable, deliverable_code = chosen[0], chosen[1]
        if type(values.get('chat')) is int and (refused := self._unlinked(db, deliverable, values['chat'], values.get('topic'))) is not None:
            return refused  # a copy goes only to a chat linked to the list's Project (#849); with no chat there is no copy
        list_id = str(T6Id.mint(EntityKind.PACKAGE))
        insert_package(db, list_id, deliverable, actor)
        db.execute('INSERT INTO lists (package_id, name, owner, opened_at) VALUES (?, ?, ?, ?)', (list_id, name, actor, now))
        history(db, list_id, 'make', actor, now)
        insert_items(db, list_id, list(parsed.items), actor, now)
        if type(values.get('chat')) is int:
            db.execute('INSERT INTO list_copies (list_id, chat_id, topic_id) VALUES (?, ?, ?)', (list_id, values['chat'], values.get('topic')))
        ack(db, key, values)
        count = db.execute('SELECT COUNT(*) FROM list_items WHERE list_id = ?', (list_id,)).fetchone()[0]
        return {'list_id': list_id, 'revision': 1, 'changed': list(range(1, count + 1)), 'deliverable_id': deliverable, 'code': deliverable_code}

    def _add(self, db: Any, now: float, actor: str, values: dict[str, Any], key: str) -> Refused | Ambiguous | dict[str, Any]:
        found = open_list(db, values['list_id'])
        if isinstance(found, Refused):
            return found
        items = parse_items(values['text'])
        if not items:
            return Refused(rule='input', reason='Nothing to add. Put one item per line after /add')
        added = insert_items(db, values['list_id'], items, actor, now)
        ack(db, key, values)
        return {'list_id': values['list_id'], 'revision': bump(db, values['list_id']), 'changed': added, 'deliverable_id': found[0]}

    def _tick(self, db: Any, now: float, actor: str, values: dict[str, Any], ticked: bool, key: str) -> Refused | Ambiguous | dict[str, Any]:
        found = open_list(db, values['list_id'])
        if isinstance(found, Refused):
            return found
        list_id, numbers = values['list_id'], list(dict.fromkeys(values['numbers']))
        if not numbers:
            return Refused(rule='input', reason='Give the item numbers, like /done 3 5 or /done 3-7')
        rows = {row[0]: row for row in db.execute(f"SELECT number, ticked_at, dropped_at, marker_removed_at FROM list_items WHERE list_id = ? AND number IN ({placeholders(numbers)})", [list_id, *numbers])}
        missing = [number for number in numbers if number not in rows or rows[number][2] is not None]
        if missing:
            return Refused(rule='item', reason=('There is no item ' if len(missing) == 1 else 'There are no items ') + ', '.join(str(number) for number in missing))
        struck = [number for number in numbers if rows[number][3] is not None]
        if struck:  # its marker is gone from the Timeline: it can't be ticked until `/tlsync` finds the marker again (#849)
            return Refused(rule='item', reason=(f'Item {struck[0]} was' if len(struck) == 1 else 'Items ' + ', '.join(str(number) for number in struck) + ' were') + ' removed from the Timeline')
        changed = [number for number in numbers if (rows[number][1] is None) == ticked]
        for number in changed:
            if ticked:
                db.execute('UPDATE list_items SET ticked_by = ?, ticked_at = ? WHERE list_id = ? AND number = ?', (actor, now, list_id, number))
            else:
                db.execute('UPDATE list_items SET ticked_by = NULL, ticked_at = NULL WHERE list_id = ? AND number = ?', (list_id, number))
            history(db, list_id, 'tick' if ticked else 'untick', actor, now, number)
        ack(db, key, values)
        return {'list_id': list_id, 'revision': bump(db, list_id) if changed else revision(db, list_id), 'changed': changed, 'deliverable_id': found[0]}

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
        rows = {row[0]: row[1] for row in db.execute(f"SELECT number, dropped_at FROM list_items WHERE list_id = ? AND number IN ({placeholders(numbers)})", [list_id, *numbers])}
        missing = [number for number in numbers if number not in rows or rows[number] is not None]
        if missing:
            return Refused(rule='item', reason=('There is no item ' if len(missing) == 1 else 'There are no items ') + ', '.join(str(number) for number in missing))
        for number in numbers:
            db.execute('UPDATE list_items SET dropped_at = ? WHERE list_id = ? AND number = ?', (now, list_id, number))
            history(db, list_id, 'drop', actor, now, number)
        ack(db, key, values)
        return {'list_id': list_id, 'revision': bump(db, list_id), 'changed': numbers, 'deliverable_id': found[0]}

    def _owner(self, db: Any, now: float, actor: str, values: dict[str, Any], key: str) -> Refused | Ambiguous | dict[str, Any]:
        found = self._owned(db, values['list_id'], actor, closed=False)
        if isinstance(found, Refused):
            return found
        list_id, new = values['list_id'], values['owner']
        if not db.execute('SELECT 1 FROM persons WHERE id = ? AND active = 1', (new,)).fetchone():
            return Refused(rule='owner', reason='The new owner must be a known Person')
        if new != actor:
            db.execute('UPDATE lists SET owner = ? WHERE package_id = ?', (new, list_id))
            history(db, list_id, 'owner', actor, now, None, new)
        ack(db, key, values)
        return {'list_id': list_id, 'revision': revision(db, list_id), 'changed': [], 'deliverable_id': found[0]}

    def _close(self, db: Any, now: float, actor: str, values: dict[str, Any], key: str) -> Refused | Ambiguous | dict[str, Any]:
        found = self._owned(db, values['list_id'], actor, closed=False)
        if isinstance(found, Refused):
            return found
        list_id = values['list_id']
        db.execute("UPDATE packages SET state = 'closed' WHERE id = ?", (list_id,))
        db.execute('UPDATE lists SET closed_at = ?, closed_by = ? WHERE package_id = ?', (now, actor, list_id))
        history(db, list_id, 'close', actor, now)
        closed_revision = bump(db, list_id)
        self._on_close(db, list_id, actor, now)
        ack(db, key, values)
        return {'list_id': list_id, 'revision': closed_revision, 'changed': [], 'deliverable_id': found[0]}

    LEDGER_KIND = 'list.ledger'
    """The internal job that writes the Notion ledger of a closed list (#745); its handler is `t6.apps.worker.list_ledger`."""

    def _on_close(self, db: Any, list_id: str, actor: str, now: float) -> None:
        """The close hook: runs once, inside the transaction that closes the list, after the `close` history row is written.

        It queues the ledger job in that same transaction, so the job exists exactly when the list is closed and never
        for a list that stays open. The key is the list id: one job per list. The worker closes the copies on its own
        (edit to "Closed · see Notion", unpin) from `packages.state`.
        """
        from t6.apps.worker.internal_queue import InternalJobQueue

        InternalJobQueue(self.registry, clock=self.registry._clock).submit('main', self.LEDGER_KIND, list_id, {'list_id': list_id}, db=db)

    def _copy(self, db: Any, now: float, actor: str, values: dict[str, Any], key: str) -> Refused | Ambiguous | dict[str, Any]:
        found = self._owned(db, values['list_id'], actor, closed=True)
        if isinstance(found, Refused):
            return found
        old = values['list_id']
        if type(values.get('chat')) is int and (refused := self._unlinked(db, found[0], values['chat'], values.get('topic'))) is not None:
            return refused
        # The timeline columns come along, so `/tlsync` and `/tloff` work on the copy. A marker that is gone from its timeline is not copied.
        items = db.execute('SELECT text, source, timecode, source_timeline, marker_frame, marker_color, marker_name, marker_note, marker_duration, timeline_detached_at '
                           'FROM list_items WHERE list_id = ? AND ticked_at IS NULL AND dropped_at IS NULL AND marker_removed_at IS NULL ORDER BY number', (old,)).fetchall()
        if not items:
            return Refused(rule='items', reason='Nothing to copy: every item is ticked or dropped')
        name = db.execute('SELECT name FROM lists WHERE package_id = ?', (old,)).fetchone()[0]
        new = str(T6Id.mint(EntityKind.PACKAGE))
        insert_package(db, new, found[0], actor)
        db.execute('INSERT INTO lists (package_id, name, owner, opened_at, copied_from) VALUES (?, ?, ?, ?, ?)', (new, name, actor, now, old))
        history(db, new, 'make', actor, now, None, f'copy of {old}')
        for number, (text, source, timecode, *timeline) in enumerate(items, 1):
            db.execute('INSERT INTO list_items (list_id, number, text, source, timecode, added_by, added_at, source_timeline, marker_frame, marker_color, marker_name, '
                       'marker_note, marker_duration, timeline_detached_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                       (new, number, text, source, timecode, actor, now, *timeline))
            history(db, new, 'add', actor, now, number, None if timeline[0] is None else f'timeline {timeline[0]}')
        history(db, old, 'copy', actor, now, None, new)
        if type(values.get('chat')) is int:
            db.execute('INSERT INTO list_copies (list_id, chat_id, topic_id) VALUES (?, ?, ?)', (new, values['chat'], values.get('topic')))
        ack(db, key, values)
        return {'list_id': new, 'revision': 1, 'changed': list(range(1, len(items) + 1)), 'deliverable_id': found[0]}

    # Reads.

    def ledger(self, list_id: str) -> LedgerList | None:
        """What the Notion ledger shows of a closed list, with Person ids for the people, or None when there is no such closed list."""
        with self.registry._transaction() as db:
            row = db.execute("SELECT l.name, d.code, d.episode, l.owner, l.opened_at, l.closed_at, l.closed_by, d.id, d.project_id, o.name, o.closed_at "
                             "FROM packages p JOIN lists l ON l.package_id = p.id JOIN deliverables d ON d.id = p.deliverable_id LEFT JOIN lists o ON o.package_id = l.copied_from "
                             "WHERE p.id = ? AND p.kind = 'list' AND p.state = 'closed' AND l.closed_at IS NOT NULL", (list_id,)).fetchone()
            if row is None:
                return None
            items = tuple(LedgerItem(*item) for item in db.execute(
                'SELECT number, text, ticked_by, ticked_at, timecode FROM list_items WHERE list_id = ? AND dropped_at IS NULL AND marker_removed_at IS NULL ORDER BY number', (list_id,)))
        return LedgerList(list_id, row[0], label(row[1], row[2]), row[3], row[4], row[5], row[6], items, row[7], row[8], row[9], row[10])

    def view(self, list_id: str) -> tuple[ListView, int] | None:
        """What a copy shows now, with the revision it shows."""
        with self.registry._transaction() as db:
            return self._view(db, list_id)

    @staticmethod
    def _view(db: Any, list_id: str) -> tuple[ListView, int] | None:
        row = db.execute("SELECT l.name, d.code, p.state, p.revision, o.name, o.closed_at FROM packages p JOIN lists l ON l.package_id = p.id JOIN deliverables d ON d.id = p.deliverable_id "
                         "LEFT JOIN lists o ON o.package_id = l.copied_from WHERE p.id = ? AND p.kind = 'list'", (list_id,)).fetchone()
        if row is None:
            return None
        items = tuple(ListItemView(number, text, ticked_at is not None, dropped_at is not None, removed=removed_at is not None)
                      for number, text, ticked_at, dropped_at, removed_at in db.execute(
                          'SELECT number, text, ticked_at, dropped_at, marker_removed_at FROM list_items WHERE list_id = ? ORDER BY number', (list_id,)))
        continues = continues_text(row[4], row[5]) if row[4] is not None and row[5] is not None else None
        return ListView(row[1], row[0], items, closed=row[2] == 'closed', continues=continues), int(row[3])

    def item(self, list_id: str, number: int) -> dict[str, Any] | None:
        """One item as the panel shows it: the list's code, name and state, the item's text and whether it is ticked or dropped. None when there is no such item."""
        with self.registry._transaction() as db:
            row = db.execute("SELECT d.code, l.name, p.state, i.text, i.ticked_at, i.dropped_at, i.marker_removed_at "
                             "FROM list_items i JOIN packages p ON p.id = i.list_id JOIN lists l ON l.package_id = p.id "
                             "JOIN deliverables d ON d.id = p.deliverable_id WHERE i.list_id = ? AND i.number = ?", (list_id, number)).fetchone()
        if row is None:
            return None
        return {'code': row[0], 'name': row[1], 'closed': row[2] == 'closed', 'number': number, 'text': row[3],
                'ticked': row[4] is not None, 'dropped': row[5] is not None, 'removed': row[6] is not None}

    def index_rows(self, now: float, *, projects: list[str] | None = None, person: str | None = None) -> list[ListRow]:
        """Every open list of `projects`, or every open list `person` owns or ticked an item in, as the `/lists` index shows it."""
        start = day_start(now)
        where, args = ['p.kind = \'list\'', 'p.state = \'open\''], []
        if projects is not None:
            where.append(f"d.project_id IN ({placeholders(projects)})")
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
            row = db.execute(f"SELECT list_id FROM list_copies WHERE chat_id = ? AND message_id = ? AND state IN ({placeholders(states)}) ORDER BY id DESC", (chat, message_id, *states)).fetchone()
        return str(row[0]) if row else None

    def history(self, list_id: str) -> list[dict[str, Any]]:
        """Every action on the list, oldest first, with the item's text where the action names an item."""
        with self.registry._transaction() as db:
            rows = db.execute("SELECT h.id, h.action, h.actor, h.at, h.item_number, h.detail, i.text, i.source FROM list_history h "
                              "LEFT JOIN list_items i ON i.list_id = h.list_id AND i.number = h.item_number WHERE h.list_id = ? ORDER BY h.id", (list_id,)).fetchall()
        return [dict(zip(('id', 'action', 'actor', 'at', 'item_number', 'detail', 'item_text', 'source'), row)) for row in rows]

    def index(self, project: str, word: str = '', *, limit: int | None = None) -> list[ListRow] | Refused:
        """`list lists`: the open lists of one Project (its T6 ID or code) whose name or Deliverable matches `word`, most recently touched first."""
        from t6.chat_link import ChatLinks

        with self.registry._transaction() as db:
            found = ChatLinks._resolve_project(db, project)
        if found is None:
            return Refused(rule='project', reason='Project not found')
        rows = sorted((row for row in self.index_rows(self.registry._clock(), projects=[found[0]]) if matches(row, word)), key=lambda row: -row.touched_at)
        return rows if limit is None else rows[:limit]

    # What the chat commands ask the registry (`t6.apps.server.list_commands`).

    def chat_linked(self, chat: int, topic: int | None) -> bool:
        """Is this chat (and topic) linked to a Project, so lists may be made and used there?"""
        with self.registry._transaction() as db:
            return db.execute("SELECT 1 FROM chat_links WHERE state = 'active' AND chat_id = ? AND (topic_id IS NULL OR topic_id = ?)", (chat, topic)).fetchone() is not None

    def is_closed(self, list_id: str) -> bool:
        with self.registry._transaction() as db:
            return db.execute("SELECT 1 FROM packages WHERE id = ? AND state = 'closed'", (list_id,)).fetchone() is not None

    def start_menu(self, *, actor: str, chat: int, topic: int | None, word: str, sender: int, key: str) -> Refused | None:
        """`/lists [word]`: keep one `list_menus` row for the worker to post (the same command key gives the same row).

        In a linked chat the lists are those of its Projects, and with several Projects the message first asks which. In a DM
        (`chat == sender`) they are the lists the Person owns or ticked in, and a word that names a Project gives that Project's lists.
        """
        from t6.chat_link import ChatLinks

        word = word.strip()
        scope, projects, state = 'projects', [], 'show'
        with self.registry._transaction() as db:
            if chat == sender:
                found = ChatLinks._resolve_project(db, word) if word else None
                if found:
                    projects, word = [[found[0], found[1] or found[0]]], ''
                else:
                    scope = 'person'
            else:
                projects = [[row[0], row[1] or row[0]] for row in db.execute(
                    "SELECT k.project_id, p.code FROM chat_links k JOIN projects p ON p.id = k.project_id "
                    "WHERE k.chat_id = ? AND k.state = 'active' AND (k.topic_id IS NULL OR k.topic_id = ?) GROUP BY k.project_id ORDER BY MIN(k.rowid)", (chat, topic))]
                if not projects:
                    return Refused(rule='chat', reason="This chat isn't linked to a Project, so there are no lists here.")
                state = 'pick' if len(projects) > 1 else 'show'
            db.execute('INSERT OR IGNORE INTO list_menus (id, actor, chat_id, topic_id, word, scope, projects, state) VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                       ('lm' + hashlib.sha256(key.encode()).hexdigest()[:12], actor, chat, topic, word, scope, json.dumps(projects), state))
        return None

    def pick_menu_project(self, menu: str, option: int, actor: str) -> bool:
        """A Project button on `/lists`: the menu shows that Project's lists from now on. False when the tap is not the asker's, the
        menu is not waiting for a Project, or there is no such button."""
        with self.registry._transaction() as db:
            row = db.execute("SELECT projects FROM list_menus WHERE id = ? AND actor = ? AND state = 'pick'", (menu, actor)).fetchone()
            options = json.loads(row[0]) if row else []
            if not 0 <= option < len(options):
                return False
            db.execute("UPDATE list_menus SET projects = ?, state = 'show' WHERE id = ?", (json.dumps([options[option]]), menu))
        return True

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
