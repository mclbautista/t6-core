"""Panel tokens of ad-hoc lists (spec #739, #749): the only source of where a panel tap acts.

Telegram sends no chat id and its `chat_type` is unreliable, so a link carries a short random token and the token maps, here,
to the copy, chat, topic, list and item. A token is made for every item of a copy each time the copy is posted or edited,
lives for `ttl` seconds (7 days by default) and is replaced when the copy next shows a newer revision.

`kind` leaves room for #750: a `/lists` line is a token of kind `lists`, with `list_id` the list to wake, `chat_id` and
`topic_id` the chat the `/lists` message is in, `copy_id` and `item_number` empty. Use `issue` for it. `resolve` returns any
kind; the panel decides what each kind does.
"""
from __future__ import annotations

import secrets
from dataclasses import dataclass

from t6.projects.registry.sqlite import SqliteProjectRegistry

DEFAULT_TTL_SECONDS = 7 * 24 * 3600.0


@dataclass(frozen=True, slots=True)
class Target:
    token: str
    kind: str
    copy_id: int | None
    chat_id: int
    topic_id: int | None
    list_id: str
    item_number: int | None


class ListTokens:
    def __init__(self, registry: SqliteProjectRegistry, ttl: float = DEFAULT_TTL_SECONDS) -> None:
        self.registry, self.ttl = registry, ttl

    def issue(self, *, kind: str, chat_id: int, topic_id: int | None, list_id: str, item_number: int | None = None,
              copy_id: int | None = None, revision: int = 0) -> str:
        """One new token (24 random bytes, 32 base64url characters)."""
        token = secrets.token_urlsafe(24)
        now = self.registry._clock()
        with self.registry._transaction() as db:
            db.execute('INSERT INTO list_tokens (token, kind, copy_id, chat_id, topic_id, list_id, item_number, revision, created_at, expires_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                       (token, kind, copy_id, chat_id, topic_id, list_id, item_number, revision, now, now + self.ttl))
        return token

    def for_items(self, copy_id: int, revision: int, numbers: list[int]) -> dict[int, str]:
        """A token for each item number of the copy at this revision. Asking again for the same revision gives the same tokens,
        so a retried post or edit sends the same links."""
        now = self.registry._clock()
        with self.registry._transaction() as db:
            copy = db.execute('SELECT list_id, chat_id, topic_id FROM list_copies WHERE id = ?', (copy_id,)).fetchone()
            if copy is None:
                return {}
            tokens = {number: token for number, token in db.execute(
                "SELECT item_number, token FROM list_tokens WHERE kind = 'item' AND copy_id = ? AND revision = ? AND replaced_at IS NULL", (copy_id, revision))}
            for number in numbers:
                if number not in tokens:
                    tokens[number] = secrets.token_urlsafe(24)
                    db.execute('INSERT INTO list_tokens (token, kind, copy_id, chat_id, topic_id, list_id, item_number, revision, created_at, expires_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                               (tokens[number], 'item', copy_id, copy[1], copy[2], copy[0], number, revision, now, now + self.ttl))
        return {number: tokens[number] for number in numbers}

    def retire_older(self, copy_id: int, revision: int) -> None:
        """The copy now shows `revision`: the links of every older revision stop working."""
        with self.registry._transaction() as db:
            db.execute('UPDATE list_tokens SET replaced_at = ? WHERE copy_id = ? AND revision < ? AND replaced_at IS NULL', (self.registry._clock(), copy_id, revision))

    def retire_all(self, copy_id: int) -> None:
        """The copy shows no item links any more (moved, unsynced or closed): every link of it stops working."""
        with self.registry._transaction() as db:
            db.execute('UPDATE list_tokens SET replaced_at = ? WHERE copy_id = ? AND replaced_at IS NULL', (self.registry._clock(), copy_id))

    def resolve(self, token: str) -> Target | None:
        """What the token points to, or None when it is unknown, expired or replaced."""
        now = self.registry._clock()
        with self.registry._transaction() as db:
            row = db.execute('SELECT token, kind, copy_id, chat_id, topic_id, list_id, item_number FROM list_tokens WHERE token = ? AND replaced_at IS NULL AND expires_at > ?', (token, now)).fetchone()
        return Target(*row) if row else None
