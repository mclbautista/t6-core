"""Move a Lead between CRM stages, or start its Project (In-Progress), from t6 (#982).

A move adds its stage history row and queues its Notion Status write in one transaction. The main worker writes the Status by
option ID, unless somebody changed it in Notion meanwhile: theirs is kept and the move is marked replaced.
"""
from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import unquote

from t6.domain import CrmStage
from t6.domain.project_rules import crm_stage, status_key
from t6.integrations.notion import named
from t6.integrations.notion.generated import ProjectsRow
from t6.integrations.notion.schema import load_snapshot
from t6.integrations.notion.source import NotionSource
from t6.projects.registry.core import normalize_page_id
from t6.studios import asks
from t6.projects.registry.sqlite import SqliteProjectRegistry, _audit, _intend_sync, latest_stages
from t6.studios.bills import STARTING, Bills

IN_PROGRESS = 'In-Progress'
"""The stage history label of a started Project, whichever Status option it shows."""
TARGETS = (CrmStage.LEADS.value, CrmStage.NEGOTIATIONS.value, CrmStage.PROPOSAL_MADE.value, CrmStage.ONBOARDING.value,
           CrmStage.LOST.value, IN_PROGRESS)
NEXT = {TARGETS[0]: TARGETS[1], TARGETS[1]: TARGETS[2], TARGETS[2]: TARGETS[3], TARGETS[3]: IN_PROGRESS}
"""The stage a Lead's card offers first."""

# Notion option IDs of Status and Project Type, read live on 2026-12-26 (#982).
IN_PROGRESS_STATUS = 'aaa56a90-52ad-4d74-bd69-fa55b53fe1eb'
IN_PROGRESS_TVC_STATUS = 'd4eddd31-a547-4259-9c95-307394093966'
TVC_TYPE = '7c1cb1bd-b069-4c0c-9d95-b0c12b78df9a'

REPLACED = 'Replaced: the Status was changed in Notion, and theirs is kept.'


class MoveRefused(Exception):
    def __init__(self, rule: str, reason: str) -> None:
        super().__init__(reason)
        self.rule, self.reason = rule, reason


@dataclass(frozen=True)
class Shown:
    """A Project page's Status as Notion shows it now, and the option that each target would set."""
    status_id: str | None
    status_name: str | None
    tvc: bool
    options: dict[str, str]  # target stage to Status option ID; a target with no live option is absent
    live: dict[str, str] = field(default_factory=dict)  # every live Status option, label to ID


def _property(page: dict[str, Any], name: str) -> dict[str, Any]:
    wanted = unquote(str(ProjectsRow.notion_id(name)))
    return next((p for p in (page.get('properties') or {}).values() if unquote(str(p.get('id', ''))) == wanted), {})


def status_of(page: dict[str, Any]) -> tuple[str | None, str | None]:
    """The Status option ID and name a page shows, both None when blank."""
    option = _property(page, 'status').get('select') or {}
    return option.get('id'), option.get('name')


def read_shown(notion: NotionSource, page_id: str) -> Shown:
    """Read the page live."""
    page = notion.retrieve_page(page_id, freshness='live')
    status_id, status_name = status_of(page)
    source = notion.retrieve_data_source(str((page.get('parent') or {}).get('data_source_id')), freshness='live')
    live = named.find_live(source.get('properties') or {}, str(ProjectsRow.notion_id('status')))
    options = named.live_options(live or {})
    snapshot = load_snapshot()
    values = (named.named_block(snapshot, 'projects', 'status') or {}).get('values') or {}
    found: dict[str, str] = {IN_PROGRESS: IN_PROGRESS_STATUS}
    for stage in CrmStage:
        option_id = values.get(stage.name) or next((o['id'] for o in options if status_key(o['name']) == status_key(stage.value)), None)
        if option_id:
            found[stage.value] = option_id
    tvc = (_property(page, 'project_type').get('select') or {}).get('id') == TVC_TYPE
    return Shown(status_id, status_name, tvc, found, {o['name']: o['id'] for o in options})


def _page(db: sqlite3.Connection, project_id: str) -> str | None:
    row = db.execute("SELECT page_id FROM bindings WHERE project_id = ? AND system = 'notion' AND active = 1", (project_id,)).fetchone()
    return None if row is None else str(row[0])


def page_of(registry: SqliteProjectRegistry, project_id: str) -> str:
    with registry._transaction() as db:
        page = _page(db, project_id)
    if page is None:
        raise MoveRefused('page', 'This Project has no Notion page.')
    return page


@dataclass(frozen=True)
class Move:
    action_id: str
    project_id: str
    from_stage: str
    to_stage: str
    status: str
    """The label of the Status it sets: the stage, or In-Progress TVC."""


def target_of(text: str) -> str:
    """The stage `text` names, emoji and case ignored."""
    found = next((target for target in TARGETS if status_key(target) == status_key(text)), None)
    if found is None:
        raise MoveRefused('stage', f'The stage must be {", ".join(TARGETS[:-1])} or {TARGETS[-1]}')
    return found


def replayed(db: sqlite3.Connection, key: str, actor: str, project_id: str | None, to: str) -> Move | None:
    """The move this key already made, None for a new key; refused when the key was used for something else."""
    row = db.execute('SELECT id, kind, actor, before, after FROM crm_actions WHERE idempotency_key = ?', (key,)).fetchone()
    if row is None:
        return None
    before, after = json.loads(row[3]), json.loads(row[4])
    if row[1] != 'move' or row[2] != actor or after['stage'] != to or (project_id is not None and after['project_id'] != project_id):
        raise MoveRefused('idempotency_key', 'Idempotency key was used for a different request')
    return Move(row[0], after['project_id'], before['stage'], after['stage'], after['status'])


def _queue_write(db: sqlite3.Connection, action_id: str, project_id: str, expected: str | None, target: str | None, now: float) -> None:
    (revision,) = db.execute('SELECT revision FROM projects WHERE id = ?', (project_id,)).fetchone()
    _intend_sync(db, project_id, revision, now)
    db.execute('INSERT INTO crm_status_intents (intent_id, action_id, expected, target) VALUES (last_insert_rowid(), ?, ?, ?)',
               (action_id, expected, target))


def _history(db: sqlite3.Connection, project_id: str, before: str, after: str, event: str, *, actor: str, editor: str, how: str,
             now: float) -> None:
    db.execute('INSERT INTO project_stage_history (project_id, at, actor, field, from_value, to_value, event) VALUES (?, ?, ?, ?, ?, ?, ?)',
               (project_id, now, actor, 'crm_stage', before, after, event))
    _audit(db, project_id, 'crm_stage_changed', actor, now, {'crm_stage': before}, {'crm_stage': after},
           summary=f'CRM stage {before} to {after}, {how}')
    db.execute('INSERT INTO crm_edit_history (project_id, at, property, from_value, to_value, actor, event) VALUES (?, ?, ?, ?, ?, ?, ?)',
               (project_id, now, 'Status', before, after, editor, event))


def move(registry: SqliteProjectRegistry, project_id: str, to: str, shown: Shown, *, actor: str, editor: str, source: str,
         key: str, bills_on: bool = False) -> Move:
    """Move the Project to `to`. The same key moves once. `editor` is the name the CRM Sheet History shows."""
    with registry._transaction() as db:
        made = replayed(db, key, actor, project_id, to)
        if made is not None:
            return made
        if _changed_in_notion(db, project_id, shown):
            raise MoveRefused('replaced', REPLACED)
        recorded = latest_stages(db, project_id).get(project_id)
        stage = crm_stage(recorded[0] if recorded else None, shown.status_name)
        if stage is None:
            raise MoveRefused('not_a_lead', 'This Project is not a Lead, so it has no stage to move.')
        if stage.value == to:
            raise MoveRefused('stage', f'It is already at {to}.')
        status = IN_PROGRESS
        target = shown.options.get(to)
        if to == IN_PROGRESS and shown.tvc:
            status, target = 'In-Progress TVC', IN_PROGRESS_TVC_STATUS
        elif to != IN_PROGRESS:
            status = to
        if target is None:
            raise MoveRefused('status', f'Notion has no Status option {to}.')
        action_id, now = 'act_' + uuid.uuid4().hex, registry._clock()
        pending = _pending(db, project_id)
        earlier = pending[-1][3] if pending else shown.status_id  # a waiting write is not yet on the page
        before = {'project_id': project_id, 'stage': stage.value, 'status_id': earlier}
        after = {'project_id': project_id, 'stage': to, 'status': status, 'status_id': target}
        db.execute("INSERT INTO crm_actions (id, idempotency_key, kind, actor, at, before, after) VALUES (?, ?, 'move', ?, ?, ?, ?)",
                   (action_id, key, actor, now, json.dumps(before), json.dumps(after)))
        _history(db, project_id, stage.value, to, 'move:' + action_id, actor=actor, editor=editor,
                 how=f'moved in t6 ({source})', now=now)
        _queue_write(db, action_id, project_id, shown.status_id, target, now)
        asks.record(db, 'move:' + action_id, project_id, to, actor=actor, action_id=action_id)
        if bills_on and to in STARTING:
            Bills(registry).down_payment_due(db, project_id, actor=actor, source='move:' + action_id)
        return Move(action_id, project_id, stage.value, to, status)


def _pending(db: sqlite3.Connection, project_id: str) -> list[tuple[int, str, str | None, str | None]]:
    """The Status writes of a Project that are not done: (intent, action, expected, target), oldest first."""
    return db.execute('SELECT s.id, c.action_id, c.expected, c.target FROM sync_intents s JOIN crm_status_intents c ON c.intent_id = s.id '
                      'WHERE s.project_id = ? AND s.done_at IS NULL ORDER BY s.id', (project_id,)).fetchall()


def _ours(db: sqlite3.Connection, project_id: str) -> set[str | None]:
    """The Status options the page may show without anybody else having changed it."""
    pending = _pending(db, project_id)
    if pending:
        return {option for _, _, expected, target in pending for option in (expected, target)}
    latest = db.execute('SELECT c.target FROM sync_intents s JOIN crm_status_intents c ON c.intent_id = s.id '
                        'WHERE s.project_id = ? ORDER BY s.id DESC LIMIT 1', (project_id,)).fetchone()
    return set() if latest is None else {latest[0]}


def _changed_in_notion(db: sqlite3.Connection, project_id: str, shown: Shown) -> bool:
    """Whether the page shows a Status that t6 has not seen yet: somebody changed it, and their webhook is still on its way.

    With no write waiting, the page is compared with the last Status t6 saw. That is kept as a label, so a label that no
    live option has (a renamed option) says nothing.
    """
    if _pending(db, project_id):
        return shown.status_id not in _ours(db, project_id)
    page = _page(db, project_id)
    row = None if page is None else db.execute("SELECT value FROM notion_last_seen WHERE page_id = ? AND property = 'project_status'",
                                               (normalize_page_id(page),)).fetchone()
    if row is None:
        return False
    seen = json.loads(row[0])
    if seen is None:
        return shown.status_id is not None
    return seen in shown.live and shown.live[seen] != shown.status_id


def undo_move(db: sqlite3.Connection, action_id: str, before: dict[str, Any], after: dict[str, Any], status_now: str | None, *,
              actor: str, editor: str, source: str, now: float, bills: Bills) -> bool:
    """Put back the stage and queue the earlier Status. False after a newer change, also one made in Notion."""
    project_id = after['project_id']
    last = db.execute('SELECT event FROM project_stage_history WHERE project_id = ? ORDER BY id DESC LIMIT 1', (project_id,)).fetchone()
    replaced = db.execute('SELECT 1 FROM crm_status_intents WHERE action_id = ? AND replaced = 1', (action_id,)).fetchone()
    if last is None or last[0] != 'move:' + action_id or replaced or status_now not in _ours(db, project_id):
        return False
    _history(db, project_id, after['stage'], before['stage'], 'undo:' + action_id, actor=actor, editor=editor,
             how=f'move undone in t6 ({source})', now=now)
    _queue_write(db, action_id, project_id, after['status_id'], before['status_id'], now)
    asks.close(db, action_id)
    bills.take_back(db, action_id, actor=actor)
    return True


def write_state(registry: SqliteProjectRegistry, intent_id: int) -> dict[str, Any] | None:
    """What the worker writes for a queued Status write: the newest target of the Project, or None when nothing waits."""
    with registry._transaction() as db:
        row = db.execute('SELECT project_id FROM sync_intents WHERE id = ?', (intent_id,)).fetchone()
        pending = [] if row is None else _pending(db, row[0])
        if not pending:
            return None
        return {'project_id': row[0], 'page_id': _page(db, row[0]), 'intent': pending[-1][0],
                'target': pending[-1][3], 'ours': list(_ours(db, row[0]))}


def written(registry: SqliteProjectRegistry, project_id: str, upto: int) -> None:
    """The Notion page shows the target of intent `upto`: it and the writes before it are done."""
    with registry._transaction() as db:
        for intent_id, *_ in _pending(db, project_id):
            if intent_id <= upto:
                db.execute('UPDATE sync_intents SET done_at = ? WHERE id = ?', (registry._clock(), intent_id))


def replaced(registry: SqliteProjectRegistry, project_id: str, status_id: str | None, status_name: str | None,
             editor_id: str | None = None, *, bills_on: bool = False) -> Sequence[str]:
    """Somebody changed the Status in Notion first: keep theirs. Returns the actions whose writes were dropped.

    When the history does not yet show their change, a row puts the stage where their Status says, else where it was before.
    The row's actor is the Person who is `editor_id` in Notion, else `Notion`.
    """
    person = registry.bound_entity('notion_user', normalize_page_id(editor_id)) if editor_id else None
    with registry._transaction() as db:
        pending, now = _pending(db, project_id), registry._clock()
        if not pending:
            return []
        actions = list(dict.fromkeys(action for _, action, _, _ in pending))
        for intent_id, *_ in pending:
            db.execute('UPDATE sync_intents SET done_at = ? WHERE id = ?', (now, intent_id))
            db.execute('UPDATE crm_status_intents SET replaced = 1 WHERE intent_id = ?', (intent_id,))
        for action in actions:
            asks.close(db, action)
        last = db.execute('SELECT to_value, event FROM project_stage_history WHERE project_id = ? ORDER BY id DESC LIMIT 1',
                          (project_id,)).fetchone()
        (first,) = db.execute('SELECT before FROM crm_actions WHERE id = ?', (actions[0],)).fetchone()
        was = json.loads(first)['stage']
        if last is not None and last[1].partition(':')[2] in actions:
            found = named.from_option(load_snapshot(), 'projects', 'status', {'id': status_id, 'name': status_name})
            theirs = (found.value if isinstance(found, CrmStage)
                      else IN_PROGRESS if status_id in (IN_PROGRESS_STATUS, IN_PROGRESS_TVC_STATUS) else was)
            if theirs != last[0]:
                kind = 'move-reverted' if theirs == was else 'move-replaced'
                _history(db, project_id, last[0], theirs, f'{kind}:{pending[-1][0]}', actor=person or 'Notion', editor='Notion',
                         how='the move was replaced by a change in Notion', now=now)
                if kind == 'move-replaced':
                    asks.record(db, f'{kind}:{pending[-1][0]}', project_id, theirs)
        # Their change may itself be the start; otherwise the moves that were dropped leave no bills behind.
        stage_now = latest_stages(db, project_id)[project_id][0]
        bills = Bills(registry)
        if stage_now != was and stage_now in STARTING:
            if bills_on:
                bills.down_payment_due(db, project_id, actor=person or 'Notion', source=f'notion:replaced:{pending[-1][0]}')
        else:
            for action in actions:
                bills.take_back(db, action, actor=person or 'Notion')
        return actions


def project_of(registry: SqliteProjectRegistry, action_id: str) -> tuple[str, str] | None:
    """The Project of a move, and its Notion page; None when the action is no move."""
    with registry._transaction() as db:
        row = db.execute("SELECT after FROM crm_actions WHERE id = ? AND kind = 'move'", (action_id,)).fetchone()
    if row is None:
        return None
    project_id = json.loads(row[0])['project_id']
    return project_id, normalize_page_id(page_of(registry, project_id))
