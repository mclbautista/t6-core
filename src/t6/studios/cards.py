"""The CRM card (#980), on the pattern of `docs/operator-actions.md`: its state and token are in the t6 database.

A button's payload is `crm:<token>:<version>.<choice>`, at most 53 bytes. The version makes an old button do nothing.
"""
from __future__ import annotations

import json
import secrets
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from t6.projects.registry.sqlite import SqliteProjectRegistry

PREFIX = 'crm:'

Buttons = list[list[tuple[str, str]]]
"""Rows of (text, choice)."""


@dataclass(frozen=True)
class Card:
    token: str
    person_id: str
    chat_id: int
    state: dict[str, Any]
    text: str
    buttons: list[list[dict[str, str]]]
    version: int
    tap_key: str | None
    message_ref: int | None
    message_id: int | None


def _payloads(token: str, version: int, buttons: Buttons) -> str:
    return json.dumps([[{'text': text, 'payload': f'{PREFIX}{token}:{version}.{choice}'} for text, choice in row] for row in buttons])


class CrmCards:
    def __init__(self, registry: SqliteProjectRegistry) -> None:
        self.registry = registry

    def _one(self, column: str, value: str) -> Card | None:
        with self.registry._transaction() as db:
            row = db.execute('SELECT token, person_id, chat_id, state, text, buttons, version, tap_key, message_ref, message_id '
                             f'FROM crm_cards WHERE {column} = ?', (value,)).fetchone()
        if row is None:
            return None
        return Card(row[0], row[1], row[2], json.loads(row[3]), row[4], json.loads(row[5]), row[6], row[7], row[8], row[9])

    def get(self, token: str) -> Card | None:
        return self._one('token', token)

    def by_command(self, key: str) -> Card | None:
        return self._one('command_key', key)

    def by_ref(self, chat_id: int, message_ref: object) -> Card | None:
        """The card sent in `chat_id` as the gateway message `message_ref`."""
        if type(message_ref) is not int:
            return None
        with self.registry._transaction() as db:
            row = db.execute('SELECT token FROM crm_cards WHERE chat_id = ? AND message_ref = ?', (chat_id, message_ref)).fetchone()
        return None if row is None else self.get(str(row[0]))

    def by_action(self, action_id: str) -> Sequence[Card]:
        """The cards that show the Undo of `action_id`."""
        with self.registry._transaction() as db:
            rows = db.execute("SELECT token FROM crm_cards WHERE json_extract(state, '$.action') = ?1 OR EXISTS "
                              "(SELECT 1 FROM json_each(state, '$.done') WHERE json_extract(value, '$.action') = ?1)", (action_id,)).fetchall()
        return [card for (token,) in rows if (card := self.get(str(token))) is not None]

    def close_questions(self, chat_id: int, *, token: str | None = None) -> None:
        """Stop waiting for a typed answer on the cards of `chat_id`, or only on the card `token`."""
        with self.registry._transaction() as db:
            db.execute("UPDATE crm_cards SET state = json_remove(state, '$.ask') WHERE chat_id = ? AND (? IS NULL OR token = ?)",
                       (chat_id, token, token))

    def wait(self, db: sqlite3.Connection, card: Card, pending: dict[str, Any]) -> bool:
        """Keep the answer being written on its card, so that one cut off by a crash is still settled when the card moves on.

        It joins the transaction that records the answer. False when the card changed since `card` was read: then nothing may be written.
        """
        return bool(db.execute("UPDATE crm_cards SET state = json_set(state, '$.pending', json(?)) WHERE token = ? AND version = ?",
                               (json.dumps(pending), card.token, card.version)).rowcount)

    def create(self, key: str, person_id: str, chat_id: int, state: dict[str, Any], text: str, buttons: Buttons) -> Card:
        """A new card. The same command key gives the card it already made."""
        token = secrets.token_urlsafe(12)
        with self.registry._transaction() as db:
            db.execute('INSERT INTO crm_cards (token, command_key, person_id, chat_id, state, text, buttons, version, created_at) '
                       'VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?) ON CONFLICT (command_key) DO NOTHING',
                       (token, key, person_id, chat_id, json.dumps(state), text, _payloads(token, 1, buttons), self.registry._clock()))
        card = self.by_command(key)
        assert card is not None
        return card

    def reserve(self, card: Card, choice: str) -> bool:
        """Keep this version of the card for `choice`, before anything is saved. False when another button of it has it, or the card changed."""
        key = f'crm-tap:{card.token}:{card.version}'
        with self.registry._transaction() as db:
            if not db.execute('SELECT 1 FROM crm_cards WHERE token = ? AND version = ?', (card.token, card.version)).fetchone():
                return False
            db.execute("INSERT OR IGNORE INTO verb_requests VALUES (?, ?, '{}')", (key, choice))
            return bool(db.execute('SELECT fingerprint FROM verb_requests WHERE idempotency_key = ?', (key,)).fetchone()[0] == choice)

    def show(self, card: Card, state: dict[str, Any], text: str, buttons: Buttons, tap_key: str,
             unchanged: str | None = 'done') -> int | None:
        """Put a new view on the card. The new version, or None when the card changed since `card` was read.

        A change that keeps the version counts too when it is in the part `unchanged` of the state.
        """
        with self.registry._transaction() as db:
            return self._show(db, card, state, text, buttons, tap_key, unchanged)

    def replaced(self, card: Card, state: dict[str, Any], text: str, buttons: Buttons) -> int | None:
        """`show` for a change that is no tap. While a tap of this version is saving, only `state` is kept: that tap draws the card.

        0 then, and None when the card changed since `card` was read."""
        with self.registry._transaction() as db:
            if not db.execute('SELECT 1 FROM verb_requests WHERE idempotency_key = ?', (f'crm-tap:{card.token}:{card.version}',)).fetchone():
                return self._show(db, card, state, text, buttons, card.tap_key or '')
            kept = db.execute("UPDATE crm_cards SET state = ?1 WHERE token = ?2 AND version = ?3 AND "
                              "json_extract(state, '$.done') IS json_extract(?4, '$.done')",
                              (json.dumps(state), card.token, card.version, json.dumps(card.state))).rowcount
        return 0 if kept else None

    def _show(self, db: sqlite3.Connection, card: Card, state: dict[str, Any], text: str, buttons: Buttons, tap_key: str,
              unchanged: str | None = 'done') -> int | None:
        version = card.version + 1
        changed = db.execute('UPDATE crm_cards SET state = ?1, text = ?2, buttons = ?3, version = ?4, tap_key = ?5 WHERE token = ?6 AND version = ?7 '
                             "AND (?9 IS NULL OR json_extract(state, '$.' || ?9) IS json_extract(?8, '$.' || ?9))",
                             (json.dumps(state), text, _payloads(card.token, version, buttons), version, tap_key, card.token, card.version,
                              json.dumps(card.state), unchanged)).rowcount
        return version if changed else None

    def take_reply(self, token: str, key: str) -> bool:
        """Keep the gateway key of a typed reply, before anything is written for it. False when the card already took it."""
        with self.registry._transaction() as db:
            return bool(db.execute('INSERT OR IGNORE INTO crm_card_replies (token, reply_key) VALUES (?, ?)', (token, key)).rowcount)

    def queued(self, token: str, message_ref: int) -> None:
        """Keep the gateway's ref as soon as it has one, so a typed answer finds its card."""
        with self.registry._transaction() as db:
            db.execute('UPDATE crm_cards SET message_ref = ? WHERE token = ?', (message_ref, token))

    def delivered(self, token: str, message_ref: int, message_id: int) -> None:
        with self.registry._transaction() as db:
            db.execute('UPDATE crm_cards SET message_ref = ?, message_id = ? WHERE token = ?', (message_ref, message_id, token))


def choices(data: str) -> Sequence[str] | None:
    """`(token, version, choice)` of a `crm:` payload, else None."""
    _, _, rest = data.partition(':')
    token, _, chosen = rest.partition(':')
    version, _, choice = chosen.partition('.')
    return (token, version, choice) if token and version.isdecimal() and choice else None
