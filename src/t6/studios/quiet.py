"""Quiet Leads (#987): which five the Monday message names, `lead defer`, and the review card that goes through them.

A deferral hides a Lead from that message until a day; a contact or a stage change recorded after it ends it. `crm_shown` keeps
when each Person was last sent each Lead, written only for a message the gateway accepted.
"""
from __future__ import annotations

import html
import json
import sqlite3
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

from t6.domain import CrmStage
from t6.domain.studio_time import MANILA
from t6.projects.registry.sqlite import SqliteProjectRegistry, _audit
from t6.studios.cards import Buttons
from t6.studios.moves import NEXT, TARGETS

MESSAGE = 'quiet-message'
"""Marks the state of a Monday message."""
REVIEW = 'quiet'
"""Marks the state of its review card."""
MOST, MOST_LATER = 5, 3
DEFER_WEEKS = (2, 6)
_LATER = (CrmStage.NEGOTIATIONS, CrmStage.PROPOSAL_MADE, CrmStage.ONBOARDING)
"""The later stages, the latest last."""
CONCERNS_SHOWN = 3
STAGE_CHANGES = ("event NOT LIKE 'undo:%' AND event NOT LIKE 'move-reverted:%' "
                 "AND event NOT IN (SELECT 'move:' || id FROM crm_actions WHERE kind = 'move' AND undone_at IS NOT NULL "
                 "UNION SELECT 'move:' || action_id FROM crm_status_intents WHERE replaced = 1)")
"""The stage history rows that are a change: a move taken back, by Undo or because Notion's Status was kept, is none (#982)."""


@dataclass(frozen=True)
class Candidate:
    project_id: str
    stage: CrmStage
    days: int | None  # since the last contact
    name: str


def choose(leads: Sequence[Candidate], shown: Mapping[str, float]) -> list[Candidate]:
    """At most five: up to three from the later stages, the rest from the stage Leads; a place one group can't fill goes to the other.

    Inside a group, never shown comes first, then shown longest ago; ties go to the later stage, then to the quietest.
    """
    def order(lead: Candidate) -> tuple[float, int, float, str, str]:
        stage = _LATER.index(lead.stage) if lead.stage in _LATER else -1
        days = float('inf') if lead.days is None else lead.days
        return (shown.get(lead.project_id, float('-inf')), -stage, -days, lead.name, lead.project_id)

    later = sorted((lead for lead in leads if lead.stage in _LATER), key=order)
    early = sorted((lead for lead in leads if lead.stage not in _LATER), key=order)
    places = min(len(later), max(MOST_LATER, MOST - len(early)))
    return later[:places] + early[:MOST - places]


def last_shown(registry: SqliteProjectRegistry, person_id: str) -> dict[str, float]:
    with registry._transaction() as db:
        return {str(project): float(at) for project, at in
                db.execute('SELECT project_id, at FROM crm_shown WHERE person_id = ?', (person_id,))}


def accepted(registry: SqliteProjectRegistry, token: str, message_ref: int, person_id: str, project_ids: Sequence[str]) -> None:
    """The gateway took the message of card `token`: keep its ref, and count its Leads as shown."""
    now = registry._clock()  # one time for the message, so that its Leads stay tied
    with registry._transaction() as db:
        db.execute('UPDATE crm_cards SET message_ref = ? WHERE token = ?', (message_ref, token))
        db.executemany('INSERT OR REPLACE INTO crm_shown (person_id, project_id, at) VALUES (?, ?, ?)',
                       [(person_id, project_id, now) for project_id in project_ids])


class DeferRefused(Exception):
    def __init__(self, rule: str, reason: str) -> None:
        super().__init__(reason)
        self.rule, self.reason = rule, reason


@dataclass(frozen=True)
class Deferral:
    action_id: str
    project_id: str
    until: date


def replayed(db: sqlite3.Connection, key: str, actor: str, project_id: str, weeks: int) -> Deferral | None:
    """The deferral this key already made, None for a new key; refused when the key was used for something else."""
    row = db.execute('SELECT id, kind, actor, after FROM crm_actions WHERE idempotency_key = ?', (key,)).fetchone()
    if row is None:
        return None
    after = json.loads(row[3])
    if row[1] != 'defer' or row[2] != actor or (after['project_id'], after['weeks']) != (project_id, weeks):
        raise DeferRefused('idempotency_key', 'Idempotency key was used for a different request')
    return Deferral(row[0], project_id, date.fromisoformat(after['until']))


def defer(registry: SqliteProjectRegistry, project_id: str, weeks: int, *, actor: str, source: str, key: str) -> Deferral:
    """Hide the Lead from the Monday message for `weeks` weeks. It is not a contact and the stage stays."""
    if weeks not in DEFER_WEEKS:
        raise DeferRefused('weeks', 'Ask again in 2 or 6 weeks.')
    with registry._transaction() as db:
        made = replayed(db, key, actor, project_id, weeks)
        if made is not None:
            return made
        now = registry._clock()
        until = datetime.fromtimestamp(now, MANILA).date() + timedelta(weeks=weeks)
        action_id = 'act_' + uuid.uuid4().hex
        after = {'project_id': project_id, 'weeks': weeks, 'until': until.isoformat()}
        db.execute("INSERT INTO crm_actions (id, idempotency_key, kind, actor, at, before, after) VALUES (?, ?, 'defer', ?, ?, 'null', ?)",
                   (action_id, key, actor, now, json.dumps(after)))
        db.execute('INSERT INTO crm_deferrals (action_id, project_id, until, log_seen, stage_seen) VALUES (?, ?, ?, '
                   '(SELECT COALESCE(MAX(rowid), 0) FROM crm_log_versions), (SELECT COALESCE(MAX(id), 0) FROM project_stage_history))',
                   (action_id, project_id, until.isoformat()))
        _audit(db, project_id, 'crm_deferred', actor, now, None, {'until': until.isoformat()},
               summary=f'CRM: ask again from {until.isoformat()} ({source})')
        return Deferral(action_id, project_id, until)


def superseded(db: sqlite3.Connection, action_id: str) -> bool:
    """Whether the Lead was deferred again after `action_id`, so undoing it would not put anything back."""
    return db.execute('SELECT 1 FROM crm_deferrals d JOIN crm_deferrals later ON later.project_id = d.project_id AND later.id > d.id '
                      'JOIN crm_actions a ON a.id = later.action_id WHERE d.action_id = ? AND a.undone_at IS NULL',
                      (action_id,)).fetchone() is not None


def deferred(registry: SqliteProjectRegistry, today: date) -> set[str]:
    """The Projects a deferral hides on `today`."""
    with registry._transaction() as db:
        newest = {str(row[0]): row[1:] for row in db.execute(
            'SELECT d.project_id, d.until, d.log_seen, d.stage_seen FROM crm_deferrals d JOIN crm_actions a ON a.id = d.action_id '
            'WHERE a.undone_at IS NULL ORDER BY d.id')}
        hidden = set()
        for project_id, (until, log_seen, stage_seen) in newest.items():
            if date.fromisoformat(until) <= today:
                continue
            contacted = db.execute(
                'SELECT 1 FROM crm_log_versions v WHERE v.project_id = ? AND v.cancelled = 0 '
                'AND v.revision = (SELECT MAX(revision) FROM crm_log_versions WHERE entry_id = v.entry_id) '
                'AND (SELECT MIN(rowid) FROM crm_log_versions WHERE entry_id = v.entry_id) > ?', (project_id, log_seen)).fetchone()
            moved = db.execute(f'SELECT 1 FROM project_stage_history WHERE project_id = ? AND id > ? AND {STAGE_CHANGES}',
                               (project_id, stage_seen)).fetchone()
            if not contacted and not moved:
                hidden.add(project_id)
        return hidden


@dataclass(frozen=True)
class Facts:
    """What the review card shows of a Lead, read when the card is drawn."""
    name: str
    stage: CrmStage
    days: int | None
    concerns: Sequence[str]
    missing: Sequence[str]


def review_state(message: Mapping[str, Any]) -> dict[str, Any]:
    """The first view of the review card of a Monday message's state."""
    return {'card': REVIEW, 'ids': message['ids'], 'notes': message['notes'], 'roles': message['roles'], 'at': 0, 'done': [], 'undo': False}


def current(state: Mapping[str, Any]) -> str | None:
    """The Project the review card asks about, or None after the last."""
    return str(state['ids'][state['at']]) if state['at'] < len(state['ids']) else None


def _escape(text: str) -> str:
    return html.escape(text, quote=False)


def review(state: Mapping[str, Any], lead: Facts | None) -> tuple[str, Buttons]:
    """The text and buttons of the review card. `lead` is None when the current one is no open Lead any more."""
    lines = ['<b>Quiet Leads</b>', *(f'✓ {_escape(done["name"])}: {done["label"]}' for done in state['done'])]
    undo = [('Undo last', 'u')] if state['undo'] else []
    project_id = current(state)
    if project_id is None:
        lines.extend(['', 'That was the last one.' if state['done'] else 'Nothing changed.'])
        return '\n'.join(lines), [undo] if undo else []
    lines.extend(['', f'{state["at"] + 1} of {len(state["ids"])}'])
    if lead is None:
        lines.append('This is no longer an open Lead.')
        return '\n'.join(lines), [[*undo, ('Next', 'n')]]
    since = 'no contact recorded' if lead.days is None else f'{lead.days} day{"" if lead.days == 1 else "s"} since last contact'
    lines.extend([f'<b>{_escape(lead.name)}</b>', f'{lead.stage.value}, {since}'])
    lines.extend(f'Concern: {_escape(text[:500])}' for text in lead.concerns[:CONCERNS_SHOWN])
    if len(lead.concerns) > CONCERNS_SHOWN:
        lines.append(f'and {len(lead.concerns) - CONCERNS_SHOWN} more open Concerns')
    if lead.missing:
        lines.append(f'Missing: {", ".join(lead.missing)}')
    lines.extend(_escape(note.strip()) for note in state['notes'].get(project_id, ()))
    step = NEXT[lead.stage.value]
    return '\n'.join(lines), [[('Call', 'kc'), ('Message', 'km'), ('Meeting', 'kt')],
                              [(f'Ask in {weeks} weeks', f'd{weeks}') for weeks in DEFER_WEEKS],
                              [(f'Move to {step}', f'v{TARGETS.index(step)}')], [*undo, ('Next', 'n')]]
