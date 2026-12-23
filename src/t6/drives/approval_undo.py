"""Undo of one Item Approval (#829): what an Approval keeps, what counts as newer, and the way back.

Each settling Approval keeps the state it found (`drive_match_approvals.earlier`). The Movement log and custody events are
never deleted: an undo appends a correction and the custody there was before. It is refused once anything newer was recorded
on a Drive the Approval touched, and a later Approval on a Drive counts even when it was undone, so a Reference photo kept for
an earlier Approval can be dropped once a later Approval replaces it.
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from typing import Any
from uuid import uuid4

from t6 import verbflow
from t6.drives import Ref
from t6.drives.movements import _movement, append, reset_custody, _append_event
from t6.drives.sqlite import SqliteDriveStore, _event, audit_json
from t6.projects.registry.sqlite import SqliteProjectRegistry
from t6.verbs import DriveApproveUndoInput, Done, Outcome, Refused

_MARKED = {'movement': ('drive_movements', 'rowid'), 'event': ('drive_events', 'id'), 'audit': ('audit', 'id')}


def marks(db: sqlite3.Connection) -> dict[str, int]:
    """The newest row of each log, to tell what was recorded after this moment."""
    return {name: db.execute(f'SELECT COALESCE(MAX({column}), 0) FROM {table}').fetchone()[0]
            for name, (table, column) in _MARKED.items()}


def custody_before(db: sqlite3.Connection, drives: list[str]) -> dict[str, dict[str, Any]]:
    """Each Drive's effective custody and office location, read before the Approval changes them."""
    found = {}
    for drive in drives:
        event = db.execute('SELECT data FROM drive_effective_events WHERE drive_id=? ORDER BY id DESC LIMIT 1', (drive,)).fetchone()
        data = json.loads(db.execute('SELECT data FROM drives WHERE id=?', (drive,)).fetchone()[0])
        found[drive] = {'event': event[0] if event else None, 'office_location': data.get('office_location')}
    return found


def _row(db: sqlite3.Connection, table: str, where: str, values: tuple[str, ...]) -> list[Any] | None:
    row = db.execute(f'SELECT * FROM {table} WHERE {where}', values).fetchone()
    return list(row) if row else None


def learned_before(db: sqlite3.Connection, drive: str, text: str) -> dict[str, Any]:
    """The Short name and Reference photo rows the Approval is about to change."""
    return {'drive': drive, 'text': text,
            'short_name': _row(db, 'drive_short_names', 'text=? AND drive_id=?', (text, drive)),
            'photo': _row(db, 'drive_reference_photos', 'drive_id=?', (drive,))}


def dropped_photos(db: sqlite3.Connection, learned: dict[str, Any]) -> list[str]:
    """Photo files that only Approvals before this one kept for an undo, when this one replaced the Reference photo."""
    now = _row(db, 'drive_reference_photos', 'drive_id=?', (learned['drive'],))
    before = learned['photo']
    if now is None or (before and before[1] == now[1]):
        return []
    needed = {now[1], before[1] if before else None}
    kept = db.execute("SELECT json_extract(earlier, '$.learned.photo[1]') FROM drive_match_approvals "
                      "WHERE json_extract(earlier, '$.learned.drive')=?", (learned['drive'],))
    return [path for (path,) in kept if path and path not in needed]


def _facts(db: sqlite3.Connection, drive: str) -> dict[str, Any]:
    """What can change on a Drive without a Movement, custody event or audit row naming it."""
    return {'data': db.execute('SELECT data FROM drives WHERE id=?', (drive,)).fetchone()[0],
            'assignments': [list(row) for row in db.execute('SELECT id, data FROM drive_assignments WHERE drive_id=? ORDER BY id', (drive,))],
            'scans': db.execute('SELECT COUNT(*) FROM drive_catalog_snapshots WHERE drive_id=?', (drive,)).fetchone()[0]}


def keep(db: sqlite3.Connection, approval: int, *, item: dict[str, Any], before: dict[str, dict[str, Any]], touched: list[str],
         created: str | None, start: dict[str, int], learned: dict[str, Any] | None) -> None:
    """Keep what an undo of this Approval needs. Call after every change the Approval made."""
    end = marks(db)
    made = db.execute('SELECT id FROM drive_movements WHERE rowid>?', (start['movement'],)).fetchone()
    drives = {}
    for drive in touched:
        moved = db.execute('SELECT 1 FROM drive_events WHERE drive_id=? AND id>?', (drive, start['event'])).fetchone()
        drives[drive] = {**before.get(drive, {}), **_facts(db, drive), 'moved': bool(moved)}
    db.execute('UPDATE drive_match_approvals SET earlier=? WHERE id=?',
               (json.dumps({'item': item, 'drives': drives, 'created': created, 'movement': made[0] if made else None,
                            'marks': end, 'learned': learned}), approval))


def _newer(db: sqlite3.Connection, approval: int, earlier: dict[str, Any]) -> str | None:
    """What was recorded after the Approval on a Drive it touched, in words; None when nothing was."""
    since = earlier['marks']
    movements = [(json.loads(data), corrects) for data, corrects in
                 db.execute('SELECT data, corrects FROM drive_movements WHERE rowid>?', (since['movement'],))]
    later = [json.loads(data) for (data,) in
             db.execute('SELECT earlier FROM drive_match_approvals WHERE id>? AND earlier IS NOT NULL', (approval,))]
    for drive, kept in earlier['drives'].items():
        found = []
        for movement, corrects in movements:
            corrected = db.execute("SELECT json_extract(data, '$.drive') FROM drive_movements WHERE id=?", (corrects,)).fetchone()
            if drive == movement['drive'] or corrected and drive == corrected[0]:
                found.append('Movement')
        if any(drive in other['drives'] for other in later):
            found.append('Approval')
        found += [action.replace('_', ' ') for (action,) in
                  db.execute('SELECT action FROM audit WHERE project_id=? AND id>?', (drive, since['audit']))]
        if db.execute('SELECT 1 FROM drive_events WHERE drive_id=? AND id>?', (drive, since['event'])).fetchone():
            found.append('custody event')
        now = _facts(db, drive)
        found += [word for key, word in (('assignments', 'Assignment'), ('data', 'edit'), ('scans', 'scan')) if now[key] != kept[key]]
        if found:
            data = json.loads(now['data'])
            name = data.get('label') or data.get('serial') or drive
            return f'{name} has a later ' + ', '.join(dict.fromkeys(found))
    return None


def _take_back(db: sqlite3.Connection, item: dict[str, Any], made: str) -> str:
    """Correct the Approval's Movement; guess 1's Movement, when there was one, is stated again, to review."""
    def read(movement: str) -> Any:
        return _movement(json.loads(db.execute('SELECT data FROM drive_movements WHERE id=?', (movement,)).fetchone()[0]))

    new = 't6m_' + uuid4().hex
    if item.get('drive'):
        movement = replace(read(item['movement']), id=new, corrects=made, to_review=True)
    else:
        movement = replace(read(made), id=new, corrects=made, drive=None, project=None, coordinators=(), to_review=False,
                           remarks='Approval undone')
    append(db, movement)
    return new


def _unlearn(db: sqlite3.Connection, learned: dict[str, Any]) -> list[str]:
    """Put the Short name and Reference photo back; return the photo file nothing uses any more."""
    drive, text = learned['drive'], learned['text']
    now = _row(db, 'drive_reference_photos', 'drive_id=?', (drive,))
    db.execute('DELETE FROM drive_short_names WHERE text=? AND drive_id=?', (text, drive))
    db.execute('DELETE FROM drive_reference_photos WHERE drive_id=?', (drive,))
    for table, row in (('drive_short_names', learned['short_name']), ('drive_reference_photos', learned['photo'])):
        if row:
            db.execute(f'INSERT INTO {table} VALUES ({",".join("?" * len(row))})', row)
    return [now[1]] if now and (not learned['photo'] or learned['photo'][1] != now[1]) else []


def _remove(db: sqlite3.Connection, store: SqliteDriveStore, drive_id: str, actor: str, at: float) -> None:
    """Remove the Drive a `new` Approval created. Its custody events stay; the audit log records the removal."""
    drive = store.get_drive(drive_id)
    assert drive is not None
    db.execute('DELETE FROM drives WHERE id=?', (drive_id,))
    audit = db.execute('INSERT INTO audit (project_id, action, actor, at, before, after) VALUES (?, ?, ?, ?, ?, ?)',
                       (drive_id, 'drive_remove', actor, at, json.dumps(audit_json(drive)), json.dumps(None)))
    db.execute('INSERT INTO activity (project_id, subject_id, at, actor, action, summary, audit_id) VALUES (?, ?, ?, ?, ?, ?, ?)',
               (drive_id, drive_id, at, actor, 'drive_remove', 'drive approve undo', audit.lastrowid))


def undo(registry: SqliteProjectRegistry, inputs: DriveApproveUndoInput, actor: str) -> Outcome:
    key = inputs.idempotency_key
    if key is not None and not key.strip():
        return Refused(rule='idempotency_key', reason=verbflow.KEY_REQUIRED)
    print_ = verbflow.fingerprint('drive approve undo', actor, inputs.model_dump(exclude={'idempotency_key'}))
    stale: list[str] = []
    with registry._transaction() as db:
        if key and (kept := verbflow.retry_of(db, key, print_)):
            return kept
        row = db.execute('SELECT data FROM drive_captures WHERE id=?', (inputs.capture,)).fetchone()
        if row is None:
            return Refused(rule='capture', reason='Capture not found')
        data = json.loads(row[0])
        if not 0 <= inputs.item < len(data.get('items', [])):
            return Refused(rule='item', reason='Capture has no such Item')
        if data['state'] == 'undone':
            return Refused(rule='capture_undone', reason='The Capture was undone, so its Approvals cannot be undone separately')
        item = data['items'][inputs.item]
        approval = db.execute('SELECT id, outcome, earlier, undone_at FROM drive_match_approvals WHERE capture=? AND item=? ORDER BY id DESC LIMIT 1',
                              (inputs.capture, inputs.item)).fetchone()
        if approval is None:
            return Refused(rule='approval', reason='This Item has no Approval to undo')
        number, outcome, earlier_json, undone_at = approval
        if inputs.approval is not None and inputs.approval != number:
            return Refused(rule='stale', reason='This Item has a newer Approval than the one to undo')
        if outcome == 'none':
            return Refused(rule='approval', reason='None settles nothing, so it has no undo')
        if undone_at is None:
            if earlier_json is None:
                return Refused(rule='approval', reason='This Approval was made before undo, so the earlier state was not kept')
            earlier = json.loads(earlier_json)
            newer = _newer(db, number, earlier)
            if newer:
                return Refused(rule='newer', reason='Cannot undo since this Approval: ' + newer)
            at = registry._clock()
            store = SqliteDriveStore(registry, within=db)
            restored = dict(earlier['item'])
            correction = _take_back(db, restored, earlier['movement']) if earlier['movement'] else None
            if correction:
                restored['movement'] = correction
            for drive, kept_drive in earlier['drives'].items():
                if drive == earlier['created'] or not kept_drive['moved']:
                    continue
                assert correction is not None
                if kept_drive['event']:
                    _append_event(db, store, drive, _event(kept_drive['event']), correction)
                else:
                    reset_custody(db, store, drive, correction, Ref(text='approval undo'))
                store.set_facts(drive, {'office_location': kept_drive['office_location']})
            if earlier['learned']:
                stale = _unlearn(db, earlier['learned'])
            if earlier['created']:
                _remove(db, store, earlier['created'], actor, at)
            # delivery state is the Item's own, not the Approval's
            restored.update({name: item[name] for name in ('dm_message_ref', 'dm_digest') if name in item})
            restored.update(undos=item.get('undos', 0) + 1, undone=True)
            data['items'][inputs.item] = item = restored
            db.execute('UPDATE drive_captures SET data=? WHERE id=?', (json.dumps(data), inputs.capture))
            db.execute('UPDATE drive_match_approvals SET undone_at=?, undone_by=? WHERE id=?', (at, actor, number))
            if item.get('dm_message_ref') is not None:
                from t6.drives.notifications import queue_item
                queue_item(registry, inputs.capture, inputs.item, f'undo-{number}', db=db)
        result = {'capture': inputs.capture, 'item': inputs.item, 'state': item['state'], 'drive': item.get('drive'),
                  'movement': item.get('movement')}
        if key:
            verbflow.keep(db, key, print_, result)
    from t6.drives.photos import photo_dir, remove_files
    remove_files(stale, photo_dir())  # after commit: a failed undo keeps the photo
    return Done(result=result)
