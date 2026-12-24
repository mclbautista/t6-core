"""The verb-call table (#859, spec #856 D18): one row per API verb call, kept 90 days, read by `agent usage`.

A row is `(day, verb, identity, agent, outcome)`: the studio (Manila) day, the verb as the request line names it (`noun.verb`), the
authenticated Person ID or service (`-` when the secret is unknown), the AI agent's name when it called for the Person and the request line's outcome (`done`, `preview`,
`refused:<rule>`, `error:<status>`). It holds no input or result. Every insert deletes the rows older than `KEEP_DAYS`.
"""
from __future__ import annotations

import sqlite3
from collections import Counter
from datetime import date, datetime, timedelta

from t6.apps.server.agent_changes import expire_changes
from t6.domain.studio_time import MANILA
from t6.projects.registry.sqlite import SqliteProjectRegistry

KEEP_DAYS = 90
USAGE_WEEKS = 12


def _prune(db: sqlite3.Connection, today: date) -> None:
    db.execute('DELETE FROM verb_calls WHERE day < ?', ((today - timedelta(days=KEEP_DAYS)).isoformat(),))


class VerbCalls:
    def __init__(self, registry: SqliteProjectRegistry) -> None:
        self.registry = registry

    def _today(self) -> date:
        return datetime.fromtimestamp(self.registry._clock(), MANILA).date()

    def record(self, verb: str, outcome: str, *, identity: str | None, agent: str | None = None) -> None:
        """Add one call on today's studio day and delete the rows older than `KEEP_DAYS`."""
        today = self._today()
        with self.registry._transaction() as db:
            db.execute('INSERT INTO verb_calls (day, verb, identity, agent, outcome) VALUES (?, ?, ?, ?, ?)', (today.isoformat(), verb, identity or '-', agent, outcome))
            _prune(db, today)
            expire_changes(db, self.registry._clock())  # an unconfirmed Agent change loses its inputs with the next call of any verb

    def prune(self) -> None:
        """Delete the rows older than `KEEP_DAYS`."""
        with self.registry._transaction() as db:
            _prune(db, self._today())

    def weekly(self, *, by_outcome: bool = False) -> list[dict[str, str | int]]:
        """Calls per week (its Monday), verb and identity, and per outcome with `by_outcome`, for this week and the 11 before it,
        newest week first. An AI agent's calls are counted apart and carry `agent`."""
        today = self._today()
        first = today - timedelta(days=today.weekday(), weeks=USAGE_WEEKS - 1)
        names = ('verb', 'identity', 'agent', 'outcome') if by_outcome else ('verb', 'identity', 'agent')
        columns = ', '.join("COALESCE(agent, '')" if name == 'agent' else name for name in names)  # fixed column names, never caller input
        with self.registry._transaction() as db:
            rows = db.execute(f'SELECT day, {columns}, COUNT(*) FROM verb_calls WHERE day >= ? GROUP BY day, {columns}',
                              (first.isoformat(),)).fetchall()
        counts: Counter[tuple[str, ...]] = Counter()
        for day, *key, count in rows:
            monday = date.fromisoformat(day) - timedelta(days=date.fromisoformat(day).weekday())
            counts[(monday.isoformat(), *key)] += count
        ordered = sorted(sorted(counts.items()), key=lambda item: item[0][0], reverse=True)  # newest week first, then the rest of the key
        return [{**{name: value for name, value in zip(('week', *names), key) if value or name != 'agent'}, 'count': count} for key, count in ordered]
