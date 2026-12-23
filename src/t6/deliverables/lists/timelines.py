"""`/tl`, `/tlsync` and `/tloff` of ad-hoc lists (spec #739, #751, #752): the Timeline half of `t6.deliverables.lists.lists`.

A Timeline is attached to a list while some item has its stamp in `source_timeline` and has not been detached. `/tl` reads the
markers of a stamped Timeline of the Project (a `resolve.markers` job that only reads) and imports one color of them as items.
The read is queued to the T6 agent on the Mac with the Project open in Resolve, picked from the agents' heartbeats (#870, #862): with
none the read refuses at once (rule `project_not_open`); with several `/tl` asks which Mac and `list sync` answers `NeedsPerson`, which
its `host` input answers (#876). `/tlsync` asks which Mac and calls it again with the one tapped.
`/tlsync` reads again on demand only; it matches by marker name, then frame, never by the item text. `/tloff` lets go.
`Lists` hands its `import_markers`, `sync`, `detach`, `finish_sync`, `start_tl`, `pick_timeline`, `read_color` and the `/tlsync` Mac question to this class.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any

from t6.domain.list_rules import MarkerOrigin, marker_item, match_markers
from t6.deliverables.lists.store import ack, bump, history, insert_items, open_list, revision, run
from t6.projects.registry.sqlite import SqliteProjectRegistry
from t6.integrations.resolve.agent_heartbeats import UNOBSERVED_SECONDS, AgentHeartbeats
from t6.integrations.resolve.agent_hosts import pick_host
from t6.integrations.resolve.agent_jobs import ResolveAgentJobs
from t6.bays.timeline import NO_HOST
from t6.verbs import Ambiguous, NeedsPerson, Outcome, Refused
from t6.verbflow import fingerprint, keep, retry_of

NOT_OPEN = 'project_not_open'
NO_MAC = 'No observed Mac has this Project open in Resolve. Open it in Resolve, then try again.'


class ListTimelines:
    def __init__(self, registry: SqliteProjectRegistry) -> None:
        self.registry = registry

    def import_markers(self, values: dict[str, Any], *, actor: str, idempotency_key: str | None) -> Outcome:
        """`list import`: the markers of one color of the timeline a `/tl` read (`read`) came back with become items."""
        return run(self.registry, 'import', values, actor, idempotency_key, lambda db, now, key: self._import(db, now, actor, values))

    def sync(self, values: dict[str, Any], *, actor: str, idempotency_key: str | None) -> Outcome:
        """`list sync` (`/tlsync`): queue a read of every Timeline attached to the list. The items change when the T6 agent has
        answered (`finish_sync`), not here."""
        return run(self.registry, 'sync', values, actor, idempotency_key, lambda db, now, key: self.read_start(db, actor, values, key))

    def detach(self, values: dict[str, Any], *, actor: str, idempotency_key: str | None) -> Outcome:
        """`list detach` (`/tloff`): the Timelines stop being synced and every item stays."""
        return run(self.registry, 'detach', values, actor, idempotency_key, lambda db, now, key: self._detach(db, now, actor, values, key))

    def _import(self, db: Any, now: float, actor: str, values: dict[str, Any]) -> Refused | Ambiguous | dict[str, Any]:
        found = open_list(db, values['list_id'])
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
        have = {(row[0], row[1], row[2]) for row in db.execute(
            'SELECT source_timeline, marker_name, marker_frame FROM list_items '
            'WHERE list_id = ? AND source_timeline IS NOT NULL AND dropped_at IS NULL AND timeline_detached_at IS NULL', (values['list_id'],))}
        new = [marker for marker in chosen if (read[2], marker['name'], marker['frame']) not in have]
        items = [marker_item(MarkerOrigin(read[2], m['frame'], m['color'], m['name'], m['note'], m['duration'], m['timecode'] or None)) for m in new]
        added = insert_items(db, values['list_id'], items, actor, now)
        skipped = len(chosen) - len(new)
        summary = f"Imported {len(added)} {chosen[0]['color']} marker{'' if len(added) == 1 else 's'} from {read[3]}" + (f' ({skipped} already on the list)' if skipped else '') + '.'
        db.execute("UPDATE list_tl_reads SET state = 'imported', summary = ? WHERE id = ?", (summary, values['read']))
        return {'list_id': values['list_id'], 'revision': bump(db, values['list_id']) if added else revision(db, values['list_id']), 'changed': added, 'deliverable_id': found[0]}

    # `/tlsync` and `/tloff` (#752). A Timeline is attached to a list while some item has its stamp in `source_timeline` and has not
    # been detached. A sync reads again on demand only; it matches by marker name, then frame, never by the item text.

    _ATTACHED = 'list_id = ? AND source_timeline IS NOT NULL AND timeline_detached_at IS NULL'

    def attached(self, db: Any, list_id: str) -> list[str]:
        return [row[0] for row in db.execute(f'SELECT DISTINCT source_timeline FROM list_items WHERE {self._ATTACHED} ORDER BY source_timeline', (list_id,))]

    def read_start(self, db: Any, actor: str, values: dict[str, Any], key: str) -> Refused | Ambiguous | NeedsPerson | dict[str, Any]:
        """Queue a read of every attached Timeline to the Mac with the Project open (one Mac for every Timeline of the Project). No Mac
        with it open refuses at once; several are `NeedsPerson` with the Macs as `choices`. A `host` in `values` is the only Mac asked,
        and is refused when it cannot read. Nothing is left reading, and nothing is written, unless the read is queued."""
        found = open_list(db, values['list_id'])
        if isinstance(found, Refused):
            return found
        stamps = self.attached(db, values['list_id'])
        if not stamps:
            return Refused(rule='timeline', reason='This list has no Timeline attached. Reply /tl to it to import one.')
        project = db.execute('SELECT project_id FROM deliverables WHERE id = ?', (found[0],)).fetchone()[0]
        sync = 'ls' + hashlib.sha256(key.encode()).hexdigest()[:12]
        jobs: dict[str, int | None] = {}
        labels: dict[str, str] = {}
        refs: dict[str, str] = {}
        for stamp in stamps:
            row = db.execute("SELECT t.label, m.ref FROM timelines t LEFT JOIN media_locations m ON m.id = t.resolve_media_id AND m.active = 1 "
                             "WHERE t.id = ? AND t.stamp_state = 'stamped'", (stamp,)).fetchone()
            labels[stamp] = str(row[0]) if row else stamp
            jobs[stamp] = None
            if row and row[1]:
                refs[stamp] = str(row[1])
        if not refs:
            return Refused(rule='timeline', reason='The attached Timeline is not stamped any more, so it cannot be read.')
        host = pick_host(self.registry, project, None, open_only=True, db=db)
        named = values.get('host')
        if named is not None:
            refused = self._cannot_read(db, named, [host] if isinstance(host, str) else [choice['host'] for choice in host])
            if refused is not None:
                return refused
            host = named
        if not host:
            return Refused(rule=NOT_OPEN, reason=NO_MAC)
        if isinstance(host, list):
            return NeedsPerson(reason=NO_HOST, choices=host)
        for stamp, ref in refs.items():
            jobs[stamp] = ResolveAgentJobs(self.registry).enqueue_markers(db, host=host, project=project, resolve_project=ref, stamp=stamp, read=sync)
        chat = values.get('chat') if type(values.get('chat')) is int else None
        db.execute("INSERT INTO list_tl_syncs (id, list_id, actor, chat_id, topic_id, state, jobs, labels) VALUES (?, ?, ?, ?, ?, 'reading', ?, ?)",
                   (sync, values['list_id'], actor, chat, values.get('topic') if type(values.get('topic')) is int else None, json.dumps(jobs), json.dumps(labels)))
        ack(db, key, values)
        return {'list_id': values['list_id'], 'revision': revision(db, values['list_id']), 'changed': [], 'deliverable_id': found[0]}

    def _cannot_read(self, db: Any, host: str, open_here: list[str]) -> Refused | None:
        """Why the Mac `host` a person named cannot read, or None when it is one of the Macs with the Project open."""
        if host in open_here:
            return None
        beat = next((row for row in AgentHeartbeats(self.registry).latest(db) if row['host'] == host), None)
        if beat is None:
            return Refused(rule='host', reason=f'No T6 agent has reported from a Mac named {host!r}.')
        if not beat['observed']:
            return Refused(rule='host', reason=f'{host} is unobserved: its T6 agent has sent no heartbeat for more than {UNOBSERVED_SECONDS} s.')
        return Refused(rule=NOT_OPEN, reason=f'{host} does not have this Project open in Resolve. Open it there, then try again.')

    def _detach(self, db: Any, now: float, actor: str, values: dict[str, Any], key: str) -> Refused | Ambiguous | dict[str, Any]:
        found = open_list(db, values['list_id'])
        if isinstance(found, Refused):
            return found
        stamps = self.attached(db, values['list_id'])
        if not stamps:
            return Refused(rule='timeline', reason='This list has no Timeline attached.')
        db.execute(f'UPDATE list_items SET timeline_detached_at = ? WHERE {self._ATTACHED}', (now, values['list_id']))
        history(db, values['list_id'], 'detach', actor, now, None, 'timeline ' + ', '.join(stamps))
        ack(db, key, values)
        return {'list_id': values['list_id'], 'revision': bump(db, values['list_id']), 'changed': [], 'deliverable_id': found[0]}

    def finish_sync(self, sync: str, reads: dict[str, list[dict[str, Any]] | str]) -> None:
        """Apply the answers of the T6 agent to the list a `/tlsync` was made for, once. `reads` has, per Timeline stamp, its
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
            if isinstance(open_list(db, list_id), Refused):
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
                    history(db, list_id, 'sync', actor, now, None, ' '.join(lines))
                if touched:
                    bump(db, list_id)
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
                    history(db, list_id, 'marker_removed', actor, now, number)
                    removed.append(number)
                continue
            marker = markers[pairs[number]]
            if dropped_at is not None:
                continue
            if removed_at is not None:
                db.execute('UPDATE list_items SET marker_removed_at = NULL WHERE list_id = ? AND number = ?', (list_id, number))
                history(db, list_id, 'marker_back', actor, now, number)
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
                history(db, list_id, 'marker_moved', actor, now, number, f'{timecode or f"frame {frame}"} → {origin.timecode or f"frame {origin.frame}"}')
            if origin.name != (name or ''):
                history(db, list_id, 'marker_renamed', actor, now, number, f'{name or ""} → {origin.name}')
            if origin.frame != frame or origin.name != (name or ''):
                moved.append(number)
            elif shown != text:
                bump(db, list_id)  # a note or color read again, shown in the line: no history row, but every copy must be edited
        taken = set(pairs.values())
        fresh = [marker_item(MarkerOrigin(stamp, m['frame'], m['color'], m['name'], m['note'], m['duration'], m['timecode'] or None))
                 for index, m in enumerate(markers) if index not in taken and m['color'].casefold() in colors]
        return insert_items(db, list_id, fresh, actor, now), removed, moved, back

    # `/tl`: pick a stamped Timeline of the Project, read its markers (a T6 agent job that only reads), pick a color.

    def start_tl(self, *, actor: str, chat: int, topic: int | None, list_id: str, key: str, message: int | None = None) -> str | Refused:
        """Begin a `/tl` for `list_id`: keep the Project's stamped Timelines to choose from; the worker asks which. The same command
        key gives the same read. A list with no stamped Timeline is refused."""
        with self.registry._transaction() as db:
            found = open_list(db, list_id)
            if isinstance(found, Refused):
                return found
            rows = db.execute("SELECT t.id, t.label, m.ref FROM packages p JOIN deliverables d ON d.id = p.deliverable_id JOIN timelines t ON t.project_id = d.project_id "
                              "JOIN media_locations m ON m.id = t.resolve_media_id WHERE p.id = ? AND t.stamp_state = 'stamped' AND m.active = 1 ORDER BY t.label, t.id", (list_id,)).fetchall()
            if not rows:
                return Refused(rule='timeline', reason="This Project has no stamped Timelines. Link one with `timeline link` first.")
            read = 'lt' + hashlib.sha256(key.encode()).hexdigest()[:12]
            db.execute("INSERT OR IGNORE INTO list_tl_reads (id, list_id, actor, chat_id, topic_id, state, options) VALUES (?, ?, ?, ?, ?, 'pick-timeline', ?)",
                       (read, list_id, actor, chat, topic, json.dumps([{'stamp': r[0], 'label': r[1], 'resolve_project': r[2]} for r in rows])))
            ack(db, key, {'chat': chat, 'message': message})
            return read

    def pick_timeline(self, read: str, option: int, actor: str) -> bool | Refused:
        """The Person who typed `/tl` tapped a Timeline: queue the read (once) to the Mac with the Project open and wait for it. With
        several such Macs the read waits for a Mac (`pick_mac`); with none it ends failed and is refused at once. False when the tap is
        not theirs, the read is not waiting for a Timeline, the list is closed, or there is no such button."""
        with self.registry._transaction() as db:
            row = self._waiting(db, read, actor, 'pick-timeline')
            options = json.loads(row[0]) if row else []
            if not row or not 0 <= option < len(options):
                return False
            chosen = options[option]
            host = pick_host(self.registry, row[1], None, open_only=True, db=db)
            if not host:
                db.execute("UPDATE list_tl_reads SET state = 'failed', timeline = ?, label = ?, summary = ? WHERE id = ?", (chosen['stamp'], chosen['label'], NO_MAC, read))
                return Refused(rule=NOT_OPEN, reason=NO_MAC)
            if isinstance(host, list):  # the worker asks which Mac
                macs = [{**choice, 'resolve_project': chosen['resolve_project']} for choice in host]
                db.execute("UPDATE list_tl_reads SET state = 'pick-host', timeline = ?, label = ?, options = ? WHERE id = ?", (chosen['stamp'], chosen['label'], json.dumps(macs), read))
                return True
            self._read(db, read, row[1], chosen['resolve_project'], chosen['stamp'], chosen['label'], host)
        return True

    def pick_mac(self, read: str, option: int, actor: str) -> bool:
        """The Person who typed `/tl` tapped a Mac (more than one has the Project open): queue the read there, once."""
        with self.registry._transaction() as db:
            row = self._waiting(db, read, actor, 'which-host')
            macs = json.loads(row[0]) if row else []
            if not row or not 0 <= option < len(macs):
                return False
            self._read(db, read, row[1], macs[option]['resolve_project'], row[2], row[3], macs[option]['host'])
        return True

    def read_chat(self, read: str) -> tuple[int, int | None] | None:
        """The chat and topic a `/tl` read was typed in."""
        with self.registry._transaction() as db:
            row = db.execute('SELECT chat_id, topic_id FROM list_tl_reads WHERE id = ?', (read,)).fetchone()
        return None if row is None else (int(row[0]), row[1])

    # `/tlsync` and `/sync` with more than one Mac (#876): the Mac is asked in the chat before the verb is called again with it.

    # The command key and the tap key are each kept in `verb_requests`, as for every list write, so neither can also be used for
    # another request (ADR 0005). The tap's row keeps its answer once the verb has given one.

    def sync_mac_asked(self, *, actor: str, chat: int, topic: int | None, list_id: str, key: str, command: str, message: int | None) -> Refused | bool:
        """Whether this command key already asked which Mac, so a retry must not call the verb again whatever Macs are open now.
        Refused when the key asked for another request."""
        with self.registry._transaction() as db:
            if db.execute('SELECT 1 FROM list_tl_reads WHERE id = ?', (self._sync_ask(key),)).fetchone() is None:
                return False
            saved = retry_of(db, key, self._sync_question(actor, chat, topic, list_id, command, message))
        return saved if isinstance(saved, Refused) else True

    def ask_sync_mac(self, *, actor: str, chat: int, topic: int | None, list_id: str, key: str, command: str, message: int | None,
                     choices: list[dict[str, str]]) -> Refused | None:
        """Keep the Macs `list sync` answered with, for the worker to ask which, and reserve the command key. Refused when the key
        was used for another request."""
        options = [{**choice, 'command': command, 'message': message} for choice in choices]
        question = self._sync_question(actor, chat, topic, list_id, command, message)
        with self.registry._transaction() as db:
            saved = retry_of(db, key, question)
            if saved is not None:
                return saved if isinstance(saved, Refused) else None
            keep(db, key, question, {})
            db.execute("INSERT INTO list_tl_reads (id, list_id, actor, chat_id, topic_id, state, options) VALUES (?, ?, ?, ?, ?, 'sync-pick-host', ?)",
                       (self._sync_ask(key), list_id, actor, chat, topic, json.dumps(options)))
        return None

    @staticmethod
    def _sync_ask(key: str) -> str:
        return 'sm' + hashlib.sha256(key.encode()).hexdigest()[:12]

    @staticmethod
    def _sync_question(actor: str, chat: int, topic: int | None, list_id: str, command: str, message: int | None) -> str:
        return fingerprint('list mac question', actor, {'list_id': list_id, 'chat': chat, 'topic': topic, 'command': command, 'message': message})

    def claim_sync_mac(self, ask: str, option: int, actor: str, key: str) -> dict[str, Any] | bool | None:
        """The Person who typed `/tlsync` or `/sync` tapped a Mac. Claims the question for the tap `key` (kept in `timeline`) and
        returns that button with the list, chat and topic. The same tap may claim again until `finish_sync_mac`; after it, a retry
        gets only the answer it got: whether a read was queued. For a key used for another request the answer has the reason in
        `refused` and nothing is claimed. None when the tap is not theirs, another tap has the question, the list is closed, or
        there is no such button."""
        with self.registry._transaction() as db:
            row = db.execute("SELECT r.state, r.options, r.list_id, r.chat_id, r.topic_id, r.timeline, p.state FROM list_tl_reads r "
                             "JOIN packages p ON p.id = r.list_id WHERE r.id = ? AND r.actor = ?", (ask, actor)).fetchone()
            if row is None or not ask.startswith('sm'):
                return None
            state, options, list_id, chat, topic, holder, list_state = row
            macs = json.loads(options)
            if not 0 <= option < len(macs):
                return None
            picked = {**macs[option], 'list_id': list_id, 'chat': chat, 'topic': topic}
            tap = fingerprint('list mac tap', actor, {'ask': ask, 'option': option})
            saved = retry_of(db, key, tap)
            if isinstance(saved, Refused):
                return {**picked, 'refused': saved.reason}
            if saved is not None and 'accepted' in saved.result:
                return bool(saved.result['accepted'])
            free = state == 'sync-which-host' and (saved is not None or list_state == 'open')
            if not free and not (state == 'sync-picking' and holder == key):
                if saved is None:
                    keep(db, key, tap, {'accepted': False})
                return None
            if saved is None:
                keep(db, key, tap, {})
            db.execute("UPDATE list_tl_reads SET state = 'sync-picking', timeline = ? WHERE id = ?", (key, ask))
        return picked

    def finish_sync_mac(self, ask: str, key: str, mac: str, accepted: bool) -> None:
        """The verb answered the claimed tap: its answer is kept, the question is over, and the worker shows the Mac tapped."""
        with self.registry._transaction() as db:
            db.execute('UPDATE verb_requests SET result = ? WHERE idempotency_key = ?', (json.dumps({'accepted': accepted}), key))
            db.execute("UPDATE list_tl_reads SET state = 'sync-picked', summary = ? WHERE id = ? AND state = 'sync-picking' AND timeline = ?",
                       (f'Mac: {mac}', ask, key))

    def release_sync_mac(self, ask: str, key: str) -> None:
        """The verb did not answer the claimed tap: any button may be tapped again."""
        with self.registry._transaction() as db:
            db.execute("UPDATE list_tl_reads SET state = 'sync-which-host', timeline = NULL WHERE id = ? AND state = 'sync-picking' AND timeline = ?",
                       (ask, key))

    @staticmethod
    def _waiting(db: Any, read: str, actor: str, state: str) -> Any:
        return db.execute("SELECT r.options, d.project_id, r.timeline, r.label FROM list_tl_reads r JOIN packages p ON p.id = r.list_id "
                          "JOIN deliverables d ON d.id = p.deliverable_id WHERE r.id = ? AND r.actor = ? AND r.state = ? AND p.state = 'open'",
                          (read, actor, state)).fetchone()

    def _read(self, db: Any, read: str, project: str, resolve_project: str, stamp: str, label: str, host: str) -> None:
        job = ResolveAgentJobs(self.registry).enqueue_markers(db, host=host, project=project, resolve_project=resolve_project, stamp=stamp, read=read)
        db.execute("UPDATE list_tl_reads SET state = 'reading', timeline = ?, label = ?, job_id = ? WHERE id = ?", (stamp, label, job, read))

    def read_color(self, read: str, option: int, actor: str) -> tuple[str, str] | None:
        """`(list id, color)` of the color button `option` of a read, for the Person who typed `/tl`. An imported read still answers, so a
        tap sent again with its key gets the first answer; the `list import` verb refuses a new key for it."""
        with self.registry._transaction() as db:
            row = db.execute("SELECT list_id, colors FROM list_tl_reads WHERE id = ? AND actor = ? AND state IN ('pick-color', 'imported', 'closed')", (read, actor)).fetchone()
        colors = json.loads(row[1]) if row else []
        return (str(row[0]), str(colors[option][0])) if row and 0 <= option < len(colors) else None
