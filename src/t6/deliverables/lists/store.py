"""The rows every ad-hoc list verb writes the same way (spec #739): the idempotent run, history, the 👍 queue, revisions, items.

`t6.deliverables.lists.lists` (the verbs and reads) and `t6.deliverables.lists.timelines` (`/tl`, `/tlsync`, `/tloff`) both call these functions inside a
transaction they already hold, so a verb's change, its history row and its 👍 are one commit. Nothing here opens a
transaction except `run`.
"""
from __future__ import annotations

import json
import secrets
from collections.abc import Callable, Sequence
from typing import Any

from t6.domain.list_rules import ParsedItem
from t6.projects.registry.sqlite import SqliteProjectRegistry
from t6.verbs import Ambiguous, Done, NeedsPerson, Outcome, Refused

ACK_EMOJI = '👍'
KIND = 'list'

Apply = Callable[[Any, float, str], 'Refused | Ambiguous | NeedsPerson | dict[str, Any]']


def placeholders(values: Sequence[object]) -> str:
    """`?,?,?` for an `IN (...)` list of these values."""
    return ','.join('?' * len(values))


def label(code: str, episode: str | None) -> str:
    return f'{code} · {episode}' if episode else code


def run(registry: SqliteProjectRegistry, verb: str, values: dict[str, Any], actor: str, idempotency_key: str | None, apply: Apply) -> Outcome:
    """One `list` write: refuse a blank key or an unknown Person, answer a repeated key with the first result, else apply and keep the result."""
    if idempotency_key is not None and not idempotency_key.strip():
        return Refused(rule='idempotency_key', reason='A nonblank idempotency key is required')
    key = idempotency_key or secrets.token_hex(16)
    fingerprint = json.dumps({'verb': 'list ' + verb, 'actor': actor, **values, 'idempotency_key': key}, sort_keys=True, separators=(',', ':'))
    with registry._transaction() as db:
        previous = db.execute('SELECT fingerprint, result FROM verb_requests WHERE idempotency_key = ?', (key,)).fetchone()
        if previous:
            if previous[0] != fingerprint:
                return Refused(rule='idempotency_key', reason='Idempotency key was used for a different request')
            return Done(result=json.loads(previous[1]))
        if not db.execute('SELECT 1 FROM persons WHERE id = ? AND active = 1', (actor,)).fetchone():
            return Refused(rule='person', reason='An active Person is required')
        outcome = apply(db, registry._clock(), key)
        if isinstance(outcome, (Refused, Ambiguous, NeedsPerson)):
            return outcome
        db.execute('INSERT INTO verb_requests VALUES (?, ?, ?)', (key, fingerprint, json.dumps(outcome)))
        return Done(result=outcome)


def history(db: Any, list_id: str, action: str, actor: str, at: float, number: int | None = None, detail: str | None = None) -> None:
    db.execute('INSERT INTO list_history (list_id, action, actor, at, item_number, detail) VALUES (?, ?, ?, ?, ?, ?)', (list_id, action, actor, at, number, detail))


def queue_ack(db: Any, key: str, chat: object, message: object) -> None:
    """Queue the 👍 on a command message (`list_acks`); the worker sends it once. Nothing is queued without a chat and a message id."""
    if type(chat) is int and type(message) is int:
        db.execute('INSERT OR IGNORE INTO list_acks (key, chat_id, message_id, emoji) VALUES (?, ?, ?, ?)', (f'list:ack:{key}', chat, message, ACK_EMOJI))


def ack(db: Any, key: str, values: dict[str, Any]) -> None:
    queue_ack(db, key, values.get('chat'), values.get('message'))


def revision(db: Any, list_id: str) -> int:
    return int(db.execute('SELECT revision FROM packages WHERE id = ?', (list_id,)).fetchone()[0])


def bump(db: Any, list_id: str) -> int:
    db.execute('UPDATE packages SET revision = revision + 1 WHERE id = ?', (list_id,))
    return revision(db, list_id)


def insert_package(db: Any, list_id: str, deliverable: str, actor: str) -> None:
    """The `packages` row of a new open list: no Package Spec, no checklist, revision 1."""
    db.execute("INSERT INTO packages (id, deliverable_id, kind, from_person, destination, recipient, spec, checklist, state, revision) "
               "VALUES (?, ?, ?, ?, '', '', '{}', '[]', 'open', 1)", (list_id, deliverable, KIND, actor))


def open_list(db: Any, list_id: object) -> tuple[str, str] | Refused:
    """`(Deliverable id, state)` of an open list, or the refusal."""
    row = db.execute("SELECT deliverable_id, state FROM packages WHERE id = ? AND kind = 'list'", (list_id,)).fetchone() if isinstance(list_id, str) else None
    if row is None:
        return Refused(rule='list', reason='List not found')
    if row[1] != 'open':
        return Refused(rule='state', reason='This list is closed')
    return str(row[0]), str(row[1])


def insert_items(db: Any, list_id: str, items: list[ParsedItem], actor: str, now: float) -> list[int]:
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
        history(db, list_id, 'add', actor, now, number, None if origin is None else f'timeline {origin.timeline}')
        if item.ticked:
            history(db, list_id, 'tick', actor, now, number)
        added.append(number)
    return added
