"""Agent changes (#955, spec #873): one previewed write of an AI agent, kept in the t6 database until it is finished.

The API keeps the inputs, the idempotency key, the preview token and the plan, so a confirm names only the change. The inputs, the token
and the plan are cleared once the change is finished, declined or expired, because they can hold names and free text (ADR 0007).
"""
from __future__ import annotations

import json
import secrets
import sqlite3
from dataclasses import dataclass
from typing import Any

from t6.projects.registry.sqlite import SqliteProjectRegistry

CHANGE_SECONDS = 900
"""The life of an unconfirmed change: that of its preview token."""
TAP_SECONDS = 24 * 3600
"""How long a card waits for the Person's tap (#957). The life of the preview token does not apply then."""


def expire_changes(db: sqlite3.Connection, now: float) -> None:
    """End every change nobody confirmed or tapped in time and clear what it stored.

    A change whose Approval is decided does not expire: the Person has tapped, and it ends when it is carried out."""
    db.execute("UPDATE agent_changes SET state = 'expired', inputs = NULL, token = NULL, plan = NULL "
               "WHERE state IN ('previewed', 'waiting_for_tap') AND expires_at <= ? AND NOT (state = 'waiting_for_tap' "
               "AND verb IN ('project start', 'project link-chat', 'project unlink-chat') "
               "AND EXISTS (SELECT 1 FROM approvals WHERE approvals.id = json_extract(plan, '$.approval_id') AND approvals.state != 'requested'))",
               (now,))


def agent_of(db: sqlite3.Connection, idempotency_key: str) -> str | None:
    """The AI agent whose change made this key; None for any other key."""
    row = db.execute('SELECT agent FROM agent_changes WHERE idempotency_key = ?', (idempotency_key,)).fetchone()
    return None if row is None else str(row[0])


def finish_waiting(db: sqlite3.Connection, idempotency_key: str, result: dict[str, Any], now: float) -> None:
    """Keep the outcome of a change that waits for the work of this key, in the transaction that ends that work."""
    row = db.execute("SELECT id, person, agent, verb FROM agent_changes WHERE idempotency_key = ? AND state = 'waiting_for_tap'",
                     (idempotency_key,)).fetchone()
    if row is not None:
        change, person, agent, verb = row
        _finish(db, change, person, agent, verb, idempotency_key, result, 'tap', now)


def _finish(db: sqlite3.Connection, change: str, person: str, agent: str, verb: str, key: str, result: dict[str, Any], ai_group: str,
            now: float, declined: bool = False) -> None:
    """Keep the outcome once: a `done` one also leaves the record of the finished write."""
    done = result.get('outcome') == 'done'
    ended = db.execute('UPDATE agent_changes SET state = ?, inputs = NULL, token = NULL, plan = NULL, result = ? WHERE id = ? AND result IS NULL',
                       ('declined' if declined else 'done' if done else 'refused', json.dumps(result), change))
    if done and ended.rowcount:
        db.execute('INSERT INTO agent_writes (change_id, verb, person, agent, idempotency_key, ai_group, at) VALUES (?, ?, ?, ?, ?, ?, ?)',
                   (change, verb, person, agent, key, ai_group, now))


@dataclass(frozen=True)
class Change:
    id: str
    person: str
    agent: str
    verb: str
    state: str
    inputs: dict[str, Any] | None
    token: str | None
    job_id: int | None
    idempotency_key: str
    expires_at: float
    result: dict[str, Any] | None
    plan: Any


@dataclass(frozen=True)
class Write:
    """A finished write kept under its key. A confirmed change has no fingerprint: a one-step call never repeats it."""
    fingerprint: str | None
    result: str | None


class AgentChanges:
    def __init__(self, registry: SqliteProjectRegistry) -> None:
        self.registry = registry

    def create(self, *, person: str, agent: str, verb: str, inputs: dict[str, Any], token: str | None, job_id: int | None, created_at: float,
               plan: Any) -> str:
        change = secrets.token_hex(16)
        with self.registry._transaction() as db:
            db.execute("INSERT INTO agent_changes (id, person, agent, verb, state, inputs, token, job_id, idempotency_key, expires_at, plan) "
                       "VALUES (?, ?, ?, ?, 'previewed', ?, ?, ?, ?, ?, ?)",
                       (change, person, agent, verb, json.dumps(inputs), token, job_id, inputs.get('idempotency_key', ''), created_at + CHANGE_SECONDS,
                        json.dumps(plan)))
        return change

    def get(self, change: str) -> Change | None:
        with self.registry._transaction() as db:
            expire_changes(db, self.registry._clock())
            row = db.execute('SELECT id, person, agent, verb, state, inputs, token, job_id, idempotency_key, expires_at, result, plan '
                             'FROM agent_changes WHERE id = ?', (change,)).fetchone()
        if row is None:
            return None
        identifier, person, agent, verb, state, inputs, token, job_id, key, expires_at, result, plan = row
        return Change(identifier, person, agent, verb, state, None if inputs is None else json.loads(inputs), token, job_id, key, expires_at,
                      None if result is None else json.loads(result), None if plan is None else json.loads(plan))

    def wait_for_tap(self, change: str, expires_at: float, plan: Any = None) -> None:
        """Keep the change until the tap. `plan` replaces the kept one when the tap is on an Approval card."""
        with self.registry._transaction() as db:
            db.execute("UPDATE agent_changes SET state = 'waiting_for_tap', token = NULL, expires_at = ?, plan = COALESCE(?, plan) WHERE id = ?",
                       (expires_at, None if plan is None else json.dumps(plan), change))

    def replan(self, change: str, plan: Any) -> None:
        """The plan a card now shows, after the data changed."""
        with self.registry._transaction() as db:
            db.execute('UPDATE agent_changes SET plan = ? WHERE id = ?', (json.dumps(plan), change))

    def waiting_on(self, approval_id: str) -> list[str]:
        """The changes that wait for this Approval."""
        with self.registry._transaction() as db:
            rows = db.execute("SELECT id FROM agent_changes WHERE state = 'waiting_for_tap' AND json_extract(plan, '$.approval_id') = ?", (approval_id,))
            return [row[0] for row in rows.fetchall()]

    def is_agents(self, idempotency_key: str) -> bool:
        """Whether this key was made for an AI agent's change."""
        with self.registry._transaction() as db:
            return db.execute('SELECT 1 FROM agent_changes WHERE idempotency_key = ?', (idempotency_key,)).fetchone() is not None

    def finish(self, change: Change, result: dict[str, Any], *, ai_group: str, declined: bool = False) -> None:
        """Keep the outcome of the confirm or tap."""
        with self.registry._transaction() as db:
            _finish(db, change.id, change.person, change.agent, change.verb, change.idempotency_key, result, ai_group,
                    self.registry._clock(), declined)

    def write_of(self, person: str, key: str) -> Write | None:
        with self.registry._transaction() as db:
            row = db.execute('SELECT fingerprint, result FROM agent_writes WHERE person = ? AND idempotency_key = ?', (person, key)).fetchone()
        return None if row is None else Write(row[0], row[1])

    def record_write(self, *, verb: str, person: str, agent: str, key: str, ai_group: str, fingerprint: str | None = None,
                     result: dict[str, Any] | None = None) -> None:
        """The record of a finished one-step write. `key` is empty for a verb that takes none."""
        with self.registry._transaction() as db:
            db.execute('INSERT INTO agent_writes (verb, person, agent, idempotency_key, ai_group, at, fingerprint, result) VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                       (verb, person, agent, key, ai_group, self.registry._clock(), fingerprint, None if result is None else json.dumps(result)))
