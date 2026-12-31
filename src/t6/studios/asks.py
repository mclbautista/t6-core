"""The facts Sixto asks for when a Lead is new, gets a proposal, is won or is lost (#985): one question at a time, on one card.

A moment is recorded in `crm_asks` in the same transaction as the change that made it. The server queues a `crm.ask` job for it,
and the main worker reads Notion and opens the card. Taking the move back closes the card. What a person types is read into a
value here and is kept nowhere else (ADR 0007).
"""
from __future__ import annotations

import html
import re
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import TYPE_CHECKING, Any

from t6.domain import CrmStage, LeadType, LostReason
from t6.privacy.withhold import withhold
from t6.projects.registry.sqlite import SqliteProjectRegistry
from t6.studios.cards import Buttons

if TYPE_CHECKING:
    from t6.studios.fields import CrmFields

CARD = 'ask'
NEW = 'new'
QUESTIONS: dict[str, tuple[str, ...]] = {
    NEW: ('lead_owner', 'lead_type', 'project_type'),
    CrmStage.PROPOSAL_MADE.value: ('eps',),
    CrmStage.ONBOARDING.value: ('playdate', 'session_limits'),
    CrmStage.LOST.value: ('lost_reason',),
}
"""The questions of each moment, in the order they are asked."""
LABELS = {'lead_owner': 'Lead Owner', 'lead_type': 'Lead Type', 'project_type': 'Project Type', 'eps': 'Eps', 'playdate': 'Playdate',
          'session_limits': 'Session limits', 'lost_reason': 'Lost Reason'}
_ASK = {
    'lead_owner': 'Who is the Lead Owner? Tap a name, or reply with part of one.',
    'lead_type': 'What type of Lead is it?',
    'project_type': 'What type of Project is it?',
    'eps': 'How many episodes? Reply with a whole number, 1 or more.',
    'playdate': 'When is the Playdate? Reply with a date (5 June 2027) or a month (June 2027).',
    'session_limits': 'What are the session limits? Reply with the text. Skip means that no limit was written down.',
    'lost_reason': 'Why was it lost?',
}
TYPED = frozenset({'lead_owner', 'eps', 'playdate', 'session_limits'})
"""The questions that a typed reply answers."""
FIRST_TYPES, MORE_TYPES = 6, 8
NAMES_SHOWN = 5
NOT_SAVED = 'Not saved yet. Notion did not answer.'
UNREADABLE = "I couldn't read that."
MONTH_NOTE = 'You gave a month, so it was saved as its first day.'
CLOSED = "The move was taken back, so I've stopped asking."
TEXT_MAX = 2000
"""The longest text Notion takes in one rich text value."""


# The moments

def record(db: sqlite3.Connection, cause: str, project_id: str, moment: str, *, actor: str | None = None,
           action_id: str | None = None) -> None:
    """Note that there may be something to ask. `actor` moved the Lead in t6; None when the change was made in Notion."""
    if moment in QUESTIONS:
        db.execute('INSERT OR IGNORE INTO crm_asks (cause, project_id, moment, actor, action_id) VALUES (?, ?, ?, ?, ?)',
                   (cause, project_id, moment, actor, action_id))


def close(db: sqlite3.Connection, action_id: str) -> None:
    """The move was taken back: its questions close, and the worker is told again."""
    db.execute('UPDATE crm_asks SET closed = 1, dispatched = 0 WHERE action_id = ?', (action_id,))


@dataclass(frozen=True)
class Ask:
    ask_id: int
    project_id: str
    moment: str
    actor: str | None
    action_id: str | None
    closed: bool


def get(registry: SqliteProjectRegistry, ask_id: int) -> Ask | None:
    with registry._transaction() as db:
        row = db.execute('SELECT id, project_id, moment, actor, action_id, closed FROM crm_asks WHERE id = ?', (ask_id,)).fetchone()
    return None if row is None else Ask(row[0], row[1], row[2], row[3], row[4], bool(row[5]))


def undispatched(registry: SqliteProjectRegistry) -> list[tuple[int, int]]:
    """The (ask, closed) pairs that no job was queued for."""
    with registry._transaction() as db:
        return [(row[0], row[1]) for row in db.execute('SELECT id, closed FROM crm_asks WHERE dispatched = 0 ORDER BY id')]


def mark_dispatched(registry: SqliteProjectRegistry, asks: Sequence[tuple[int, int]]) -> None:
    with registry._transaction() as db:
        db.executemany('UPDATE crm_asks SET dispatched = 1 WHERE id = ? AND closed = ?', asks)


# Typed answers

_MONTHS = ('january', 'february', 'march', 'april', 'may', 'june', 'july', 'august', 'september', 'october', 'november', 'december')


def _month(word: str) -> int | None:
    return next((number for number, name in enumerate(_MONTHS, 1) if word in (name, name[:3]) or (number == 9 and word == 'sept')), None)


def parse_playdate(text: str) -> tuple[date, bool] | None:
    """A date, or a month as its first day with True. None when it cannot be read; a day with no year cannot."""
    words = ' '.join(text.replace(',', ' ').split()).casefold().rstrip('.')
    words = re.sub(r'\b(\d{1,2})(st|nd|rd|th)\b', r'\1', words)
    day: int | None
    month: int | None
    if found := re.fullmatch(r'(\d{4})-(\d{1,2})(?:-(\d{1,2}))?', words):
        year, month, day = int(found[1]), int(found[2]), None if found[3] is None else int(found[3])
    elif found := re.fullmatch(r'(?:(\d{1,2}) )?([a-z]+)\.? (\d{4})', words):
        day, month, year = None if found[1] is None else int(found[1]), _month(found[2]), int(found[3])
    elif found := re.fullmatch(r'([a-z]+)\.? (\d{1,2}) (\d{4})', words):
        month, day, year = _month(found[1]), int(found[2]), int(found[3])
    else:
        return None
    if month is None or not 2000 <= year <= 2100:
        return None
    try:
        return date(year, month, 1 if day is None else day), day is None
    except ValueError:
        return None


def parse_eps(text: str) -> int | None:
    word = text.strip()
    return int(word) if re.fullmatch(r'[0-9]{1,4}', word) and int(word) >= 1 else None


def parse_session_limits(text: str) -> str | None:
    """The text as Notion will hold it: the Notion client withholds credentials, so they are not kept here either."""
    words = withhold(text.strip()).text
    return words if words and len(words) <= TEXT_MAX else None


def parse(question: str, text: str) -> tuple[date | int | str | None, str]:
    """The value of a typed Playdate, Eps or session limits, None when it cannot be read, and a note to the person."""
    if question == 'playdate':
        day, month = parse_playdate(text) or (None, False)
        return day, MONTH_NOTE if month else ''
    if question == 'eps':
        return parse_eps(text), ''
    return (parse_session_limits(text) if question == 'session_limits' else None), ''


def shown_day(day: date) -> str:
    return f'{day.day} {day:%B %Y}'


def is_series(project_type: str | None) -> bool:
    name = (project_type or '').casefold()
    return 'serial' in name or 'series' in name


def matching(names: Sequence[tuple[str, str]], term: str) -> list[tuple[str, str]]:
    """The (ID, name) pairs with `term` in the name, ignoring case and extra spaces."""
    wanted = ' '.join(term.split()).casefold()
    return [pair for pair in names if wanted and wanted in ' '.join(pair[1].split()).casefold()]


# The card

def settle(state: Mapping[str, Any], fields: CrmFields) -> dict[str, Any]:
    """`state` without what waits for Try again. An answer that did reach Notion is kept as saved, so that it keeps its Undo."""
    kept = dict(state)
    pending = kept.pop('pending', None)
    if pending is not None and 'undo' not in pending and (action := fields.settle(pending['key'])) is not None:
        done = dict(kept.get('done', {}))
        saved = done.get(pending['question'], [])
        if action not in (made for made, _ in saved):
            done[pending['question']] = [*saved, [action, pending['shown']]]
        kept['done'] = done
    return kept


def options(state: Mapping[str, Any]) -> list[tuple[Any, str]]:
    """The (value, label) choices of the question a card is on, as its buttons number them."""
    question = state['questions'][state['at']]
    if question == 'lead_owner':
        return [(page, name) for page, name in state.get('found', state.get('owners', []))]
    if question == 'project_type':
        page = state.get('page', 0)
        start = 0 if not page else FIRST_TYPES + MORE_TYPES * (page - 1)
        return [(option, name) for option, name in state['types'][start:start + (MORE_TYPES if page else FIRST_TYPES)]]
    if question in ('lead_type', 'lost_reason'):
        return [(member.value, member.value) for member in (LeadType if question == 'lead_type' else LostReason)]
    return []


def render(state: Mapping[str, Any], notice: str = '') -> tuple[dict[str, Any], str, Buttons]:
    """The state, text and buttons of a card: its saved answers, then the question it is on, if any."""
    kept = {name: value for name, value in state.items() if name != 'ask'}
    questions, at, done, pending = state['questions'], state['at'], state.get('done', {}), state.get('pending')
    title = 'New Lead' if state['moment'] == NEW else state['moment']
    lines = [f'<b>{html.escape(state["name"], quote=False)}</b>', title]
    lines.extend(f'Saved: {LABELS[q]}' + (f' {html.escape(done[q][-1][1], quote=False)}' if done[q][-1][1] else '') + '.'
                 for q in questions if done.get(q))
    lines.extend(['', notice] if notice else [])
    buttons: Buttons = []
    if pending is not None:
        buttons.append([('Try again', 'qr')])
    if state.get('closed'):
        lines.extend(['', CLOSED])
    elif at < len(questions):
        question = questions[at]
        lines.extend(['', _ASK[question]])
        if question in TYPED:
            kept['ask'] = question
        if pending is None:
            choices = [(label[:60], f'qo{number}') for number, (_, label) in enumerate(options(state))]
            buttons.extend(choices[start:start + 2] for start in range(0, len(choices), 2))
            page = state.get('page', 0)
            if question == 'project_type' and FIRST_TYPES + MORE_TYPES * page < len(state['types']):
                buttons.append([('More types', 'qm')])
        back = [('Back', 'qb')] if state.get('trail') or state.get('page', 0) else []
        buttons.append([*back, ('Skip', 'qs')])
    else:
        lines.extend(['', 'That is all. Thank you.'])
    buttons.extend([(f'Undo {LABELS[q]}', f'qu{number}')] for number, q in enumerate(questions) if done.get(q))
    return kept, '\n'.join(lines), buttons
