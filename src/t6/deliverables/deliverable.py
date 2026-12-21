"""T6 Deliverable identity and previewed definition."""
from __future__ import annotations

import json
import builtins
import secrets
from datetime import date, datetime
from t6.domain.studio_time import MANILA
from t6.deliverables.deliverable_templates import FILM_PIPELINE as FILM_PIPELINE, FILM_TRACKS, PROJECT_TYPES, TEMPLATES, stage, status
from typing import Any, Callable

from t6.ids import EntityKind, T6Id
from t6.preview import PreviewTokens
from t6.projects.registry.core import normalize_page_id, normalize_code
from t6.projects.registry.sqlite import SqliteProjectRegistry, _intend_sync
from t6.verbs import Done, Outcome, Refused


MILESTONES = ("ingested", "synced", "piclock", "conform done", "color delivered",
              "VFX approved", "printmaster in", "master approved", "QC passed", "delivered", "archiving", "archived")


def film_stage(facts: list[dict[str, Any]]) -> dict[str, Any]:
    return stage('film', facts)


def deliverable_status(db: Any, identifier: str) -> str:
    chosen = db.execute('SELECT template FROM deliverable_templates WHERE deliverable_id=?', (identifier,)).fetchone()
    facts = [{'milestone': row[0]} for row in db.execute('SELECT milestone FROM milestones WHERE deliverable_id=?', (identifier,))]
    return status(chosen[0] if chosen else 'film', facts)


def intend_status_change(db: Any, identifier: str, before: str, now: float) -> None:
    if deliverable_status(db, identifier) != before:
        _intend_sync(db, identifier, 1, now)
        db.execute('INSERT INTO deliverable_sync_intents (intent_id) VALUES (last_insert_rowid())')


def write_milestone(db: Any, deliverable: str, name: str, on: str, actor: str, now: float) -> str:
    """Append a milestone and settle the Concerns waiting on it, in the caller's transaction."""
    from t6.concerns.concern import settle_concern

    identifier = str(T6Id.mint(EntityKind.MILESTONE))
    db.execute('INSERT INTO milestones VALUES (?, ?, ?, ?, ?, ?)', (identifier, deliverable, name, on, actor, now))
    for (concern,) in db.execute('SELECT concern_id FROM concern_milestones WHERE deliverable_id = ? AND milestone = ?', (deliverable, name)).fetchall():
        settle_concern(db, concern, now, identifier)
    return identifier


class DeliverableStore:
    def __init__(self, registry: SqliteProjectRegistry, tokens: PreviewTokens, project_type: Callable[[str], str | None] | None = None) -> None:
        self.registry, self.tokens, self.project_type = registry, tokens, project_type

    def get(self, ref: str) -> dict[str, Any] | None:
        with self.registry._transaction() as db:
            row = db.execute("SELECT id, project_id, code, episode, due, air FROM deliverables WHERE id = ? OR id = (SELECT project_id FROM bindings WHERE system = 'notion' AND page_id = ?)", (ref, normalize_page_id(ref))).fetchone()
            if not row:
                return None
            result = dict(zip(('id', 'project_id', 'code', 'episode', 'due', 'air'), row))
            result['t6_id'] = row[0]
            result['bindings'] = [dict(page_id=b[0], active=bool(b[1])) for b in db.execute("SELECT page_id, active FROM bindings WHERE system = 'notion' AND project_id = ? ORDER BY bound_at, page_id", (row[0],))]
            result['milestones'] = [dict(zip(('id', 'milestone', 'on', 'actor', 'recorded_at'), fact))
                                    for fact in db.execute('SELECT id, milestone, occurred_on, actor, recorded_at FROM milestones WHERE deliverable_id=? ORDER BY rowid', (row[0],))]
            template = db.execute('SELECT template FROM deliverable_templates WHERE deliverable_id=?', (row[0],)).fetchone()
            result['stage'] = stage(template[0] if template else 'film', result['milestones'])
            return result

    def list(self, project: str) -> list[dict[str, Any]]:
        with self.registry._transaction() as db:
            project_id = self._project(db, project)
            ids = [r[0] for r in db.execute('SELECT id FROM deliverables WHERE project_id = ? ORDER BY code, id', (project_id,))]
        return [item for identifier in ids if (item := self.get(identifier)) is not None]

    @staticmethod
    def _project(db: Any, ref: str) -> str | None:
        row = db.execute("SELECT id FROM projects WHERE id = ? OR id = (SELECT project_id FROM bindings WHERE system = 'notion' AND page_id = ?)", (ref, normalize_page_id(ref))).fetchone()
        if not row:
            _, form = normalize_code(ref)
            row = db.execute("SELECT id FROM projects WHERE code_form = ? AND rotation = 'in'", (form,)).fetchone()
        return row[0] if row else None

    def define(self, values: dict[str, Any], *, actor: str, idempotency_key: str | None = None, confirm: str | None = None) -> Outcome:
        if not actor.strip() or not str(values.get('code') or '').strip() or not str(values.get('project') or '').strip():
            return Refused(rule='input', reason='Project, code and actor are required')
        if (idempotency_key is not None and not idempotency_key.strip()) or (confirm and not idempotency_key):
            return Refused(rule='idempotency_key', reason='A nonblank idempotency key is required')
        for field in ('due', 'air'):
            if values.get(field):
                try:
                    date.fromisoformat(values[field])
                except (TypeError, ValueError):
                    return Refused(rule=field, reason='An ISO date is required')
        key = idempotency_key or secrets.token_hex(16)
        inputs = {**values, 'idempotency_key': key}
        fingerprint = json.dumps({'verb': 'deliverable define', 'actor': actor, **inputs}, sort_keys=True, separators=(',', ':'))
        nonce = self.tokens.verify(confirm, 'deliverable define', actor, inputs) if confirm else None
        if isinstance(nonce, Refused):
            return nonce
        with self.registry._transaction() as db:
            if nonce and db.execute('SELECT 1 FROM used_preview_tokens WHERE nonce = ?', (nonce,)).fetchone():
                return Refused(rule='token_used', reason='Preview token has already been used')
            previous = db.execute('SELECT fingerprint, result FROM verb_requests WHERE idempotency_key = ?', (key,)).fetchone()
            if previous and previous[0] != fingerprint:
                return Refused(rule='idempotency_key', reason='Idempotency key was used for a different request')
            if previous and nonce:
                db.execute('INSERT INTO used_preview_tokens VALUES (?)', (nonce,))
                return Done(result=json.loads(previous[1]))
            if previous:
                return self.tokens.create('deliverable define', actor, inputs, json.loads(previous[1]))
            project_id = self._project(db, values['project'])
            if not project_id:
                return Refused(rule='project', reason='Project not found')
            if db.execute('SELECT 1 FROM project_archives WHERE project_id = ?', (project_id,)).fetchone():
                return Refused(rule='project_archived', reason='Project is archived')
            template = values.get('template')
            if template is not None:
                if not isinstance(template, str) or template.lower() not in TEMPLATES:
                    return Refused(rule='template', reason='Unknown template')
                template = template.lower()
            else:
                binding = db.execute("SELECT page_id FROM bindings WHERE system='notion' AND project_id=? AND active=1", (project_id,)).fetchone()
                project_type = self.project_type(binding[0]) if binding and self.project_type else None
                template = PROJECT_TYPES.get(project_type or '')
                if not template:
                    return Refused(rule='template', reason='Project Type has no template; choose --template')
            plan = {'action': 'define', **values, 'template': template, 'project_id': project_id, 'idempotency_key': key}
            if nonce is None:
                preview = self.tokens.create('deliverable define', actor, inputs, plan)
                preview_nonce = self.tokens.verify(preview.token, 'deliverable define', actor, inputs)
                assert isinstance(preview_nonce, str)
                db.execute('INSERT INTO jo_state_previews VALUES (?, ?)', (preview_nonce, json.dumps([project_id, template])))
                return preview
            observed = db.execute('SELECT state FROM jo_state_previews WHERE nonce = ?', (nonce,)).fetchone()
            if not observed or observed[0] != json.dumps([project_id, template]):
                return Refused(rule='project_changed', reason='Project changed since preview; preview again')
            identifier = str(T6Id.mint(EntityKind.DELIVERABLE))
            now = self.registry._clock()
            db.execute('INSERT INTO deliverables VALUES (?, ?, ?, ?, ?, ?)', (identifier, project_id, values['code'], values.get('episode'), values.get('due'), values.get('air')))
            db.execute('INSERT INTO deliverable_templates VALUES (?, ?)', (identifier, template))
            result = {**plan, 'deliverable_id': identifier}
            cursor = db.execute('INSERT INTO audit (project_id, action, actor, at, before, after) VALUES (?, ?, ?, ?, NULL, ?)', (identifier, 'deliverable_define', actor, now, json.dumps(values)))
            db.execute('INSERT INTO activity (project_id, subject_id, at, actor, action, summary, audit_id) VALUES (?, ?, ?, ?, ?, ?, ?)', (project_id, identifier, now, actor, 'deliverable_define', 'deliverable defined', cursor.lastrowid))
            _intend_sync(db, identifier, 1, now)
            db.execute('INSERT INTO deliverable_sync_intents (intent_id) VALUES (last_insert_rowid())')
            db.execute('INSERT INTO used_preview_tokens VALUES (?)', (nonce,))
            db.execute('INSERT INTO verb_requests VALUES (?, ?, ?)', (key, fingerprint, json.dumps(result)))
            return Done(result=result)

    def edit(self, values: dict[str, Any], *, actor: str, idempotency_key: str | None = None, confirm: str | None = None) -> Outcome:
        code, episode = values.get('code'), values.get('episode')
        dates = {name: values[name] for name in ('due', 'air') if values.get(name) is not None}
        if not actor.strip() or not values.get('deliverable') or (code is None and episode is None and not dates) or (code is not None and not str(code).strip()):
            return Refused(rule='input', reason='Deliverable, actor and a code, episode, due or air date are required; a code cannot be blank')
        for name, day in dates.items():
            try:
                date.fromisoformat(day)
            except (TypeError, ValueError):
                return Refused(rule='date', reason=f'The {name} date must be an ISO date')
        if (idempotency_key is not None and not idempotency_key.strip()) or (confirm and not idempotency_key):
            return Refused(rule='idempotency_key', reason='A nonblank idempotency key is required')
        key = idempotency_key or secrets.token_hex(16)
        inputs = {**values, 'idempotency_key': key}
        verb = 'deliverable edit'
        fingerprint = json.dumps({'verb': verb, 'actor': actor, **inputs}, sort_keys=True, separators=(',', ':'))
        nonce = self.tokens.verify(confirm, verb, actor, inputs) if confirm else None
        if isinstance(nonce, Refused):
            return nonce
        with self.registry._transaction() as db:
            if nonce and db.execute('SELECT 1 FROM used_preview_tokens WHERE nonce=?', (nonce,)).fetchone():
                return Refused(rule='token_used', reason='Preview token has already been used')
            previous = db.execute('SELECT fingerprint, result FROM verb_requests WHERE idempotency_key=?', (key,)).fetchone()
            if previous and previous[0] != fingerprint:
                return Refused(rule='idempotency_key', reason='Idempotency key was used for a different request')
            if previous:
                if nonce:
                    db.execute('INSERT INTO used_preview_tokens VALUES (?)', (nonce,))
                    return Done(result=json.loads(previous[1]))
                return self.tokens.create(verb, actor, inputs, json.loads(previous[1]))
            ref = values['deliverable']
            row = db.execute("SELECT id, project_id, code, episode, due, air FROM deliverables WHERE id=? OR id=(SELECT project_id FROM bindings WHERE system='notion' AND page_id=?)", (ref, normalize_page_id(ref))).fetchone()
            if not row:
                return Refused(rule='deliverable', reason='Deliverable not found')
            if db.execute('SELECT 1 FROM project_archives WHERE project_id=?', (row[1],)).fetchone():
                return Refused(rule='project_archived', reason='Project is archived')
            held = {'due': row[4], 'air': row[5]}
            for name in dates:
                if held[name]:
                    return Refused(rule='date', reason=f'The Deliverable already has a {name} date; use deliverable delay to move it')
            before = {'code': row[2], 'episode': row[3], **{name: None for name in dates}}
            after = {'code': row[2] if code is None else code, 'episode': row[3] if episode is None else episode.strip() or None, **dates}
            plan = {'action': 'edit', 'deliverable_id': row[0], 'project_id': row[1], 'before': before, 'after': after, 'idempotency_key': key}
            if before == after:
                return Done(result=plan)
            snapshot = json.dumps([row[0], row[2], row[3], row[4], row[5]])
            if nonce is None:
                preview = self.tokens.create(verb, actor, inputs, plan)
                preview_nonce = self.tokens.verify(preview.token, verb, actor, inputs)
                assert isinstance(preview_nonce, str)
                db.execute('INSERT INTO jo_state_previews VALUES (?, ?)', (preview_nonce, snapshot))
                return preview
            observed = db.execute('SELECT state FROM jo_state_previews WHERE nonce=?', (nonce,)).fetchone()
            if not observed or observed[0] != snapshot:
                return Refused(rule='deliverable_changed', reason='Deliverable changed since preview; preview again')
            now = self.registry._clock()
            db.execute('UPDATE deliverables SET code=?, episode=?, due=COALESCE(?, due), air=COALESCE(?, air) WHERE id=?', (after['code'], after['episode'], dates.get('due'), dates.get('air'), row[0]))
            cursor = db.execute('INSERT INTO audit (project_id, action, actor, at, before, after) VALUES (?, ?, ?, ?, ?, ?)', (row[0], 'deliverable_edit', actor, now, json.dumps(before), json.dumps(after)))
            db.execute('INSERT INTO activity (project_id, subject_id, at, actor, action, summary, audit_id) VALUES (?, ?, ?, ?, ?, ?, ?)', (row[1], row[0], now, actor, 'deliverable_edit', 'deliverable edited', cursor.lastrowid))
            revision = db.execute('SELECT COALESCE(MAX(revision), 0) + 1 FROM sync_intents WHERE project_id=?', (row[0],)).fetchone()[0]
            _intend_sync(db, row[0], revision, now)
            db.execute('INSERT INTO deliverable_sync_intents (intent_id) VALUES (last_insert_rowid())')
            db.execute('INSERT INTO used_preview_tokens VALUES (?)', (nonce,))
            db.execute('INSERT INTO verb_requests VALUES (?, ?, ?)', (key, fingerprint, json.dumps(plan)))
            return Done(result=plan)

    def record_milestone(self, values: dict[str, Any], *, actor: str, idempotency_key: str | None = None, confirm: str | None = None) -> Outcome:
        name = values.get('milestone')
        if not actor.strip() or not values.get('deliverable'):
            return Refused(rule='input', reason='Deliverable and actor are required')
        if (idempotency_key is not None and not idempotency_key.strip()) or (confirm and not idempotency_key):
            return Refused(rule='idempotency_key', reason='A nonblank idempotency key is required')
        if values.get('on'):
            try:
                date.fromisoformat(values['on'])
            except (TypeError, ValueError):
                return Refused(rule='on', reason='An ISO date is required')
        key = idempotency_key or secrets.token_hex(16)
        inputs = {**values, 'idempotency_key': key}
        verb = 'deliverable milestone record'
        fingerprint = json.dumps({'verb': verb, 'actor': actor, **inputs}, sort_keys=True, separators=(',', ':'))
        nonce = self.tokens.verify(confirm, verb, actor, inputs) if confirm else None
        if isinstance(nonce, Refused):
            return nonce
        with self.registry._transaction() as db:
            if nonce and db.execute('SELECT 1 FROM used_preview_tokens WHERE nonce=?', (nonce,)).fetchone():
                return Refused(rule='token_used', reason='Preview token has already been used')
            previous = db.execute('SELECT fingerprint, result FROM verb_requests WHERE idempotency_key=?', (key,)).fetchone()
            if previous and previous[0] != fingerprint:
                return Refused(rule='idempotency_key', reason='Idempotency key was used for a different request')
            if previous:
                if nonce:
                    db.execute('INSERT INTO used_preview_tokens VALUES (?)', (nonce,))
                    return Done(result=json.loads(previous[1]))
                return self.tokens.create(verb, actor, inputs, json.loads(previous[1]))
            ref = values['deliverable']
            row = db.execute("SELECT id, project_id FROM deliverables WHERE id=? OR id=(SELECT project_id FROM bindings WHERE system='notion' AND page_id=?)", (ref, normalize_page_id(ref))).fetchone()
            if not row:
                return Refused(rule='deliverable', reason='Deliverable not found')
            chosen = db.execute('SELECT template FROM deliverable_templates WHERE deliverable_id=?', (row[0],)).fetchone()
            template = chosen[0] if chosen else 'film'
            allowed = set(TEMPLATES[template]) | (set(FILM_TRACKS.values()) if template == 'film' else set())
            if not isinstance(name, str) or name not in allowed:
                return Refused(rule='milestone', reason='Milestone does not belong to this template')
            if nonce is None:
                plan = {'deliverable_id': row[0], 'project_id': row[1], 'milestone': name,
                        'on': values.get('on') or datetime.fromtimestamp(self.registry._clock(), MANILA).date().isoformat(), 'idempotency_key': key}
                preview = self.tokens.create(verb, actor, inputs, plan)
                preview_nonce = self.tokens.verify(preview.token, verb, actor, inputs)
                assert isinstance(preview_nonce, str)
                db.execute('INSERT INTO jo_state_previews VALUES (?, ?)', (preview_nonce, json.dumps(plan)))
                return preview
            observed = db.execute('SELECT state FROM jo_state_previews WHERE nonce=?', (nonce,)).fetchone()
            if not observed:
                return Refused(rule='preview', reason='Preview not found')
            plan = json.loads(observed[0])
            if plan['deliverable_id'] != row[0]:
                return Refused(rule='deliverable_changed', reason='Deliverable changed since preview')
            now = self.registry._clock()
            before = deliverable_status(db, row[0])
            identifier = write_milestone(db, row[0], name, plan['on'], actor, now)
            intend_status_change(db, row[0], before, now)
            result = {**plan, 'milestone_id': identifier}
            cursor = db.execute('INSERT INTO audit (project_id, action, actor, at, before, after) VALUES (?, ?, ?, ?, NULL, ?)', (row[0], 'milestone_record', actor, now, json.dumps(result)))
            db.execute('INSERT INTO activity (project_id, subject_id, at, actor, action, summary, audit_id) VALUES (?, ?, ?, ?, ?, ?, ?)', (row[1], row[0], now, actor, 'milestone_record', f'milestone recorded: {name}', cursor.lastrowid))
            db.execute('INSERT INTO used_preview_tokens VALUES (?)', (nonce,))
            db.execute('INSERT INTO verb_requests VALUES (?, ?, ?)', (key, fingerprint, json.dumps(result)))
            return Done(result=result)

    def schedule_write(self, action: str, values: dict[str, Any], *, actor: str,
                       idempotency_key: str | None = None, confirm: str | None = None) -> Outcome:
        reason = values.get('reason')
        if not actor.strip() or not values.get('deliverable') or not isinstance(reason, str) or not reason.strip():
            return Refused(rule='input', reason='Deliverable, reason and actor are required')
        if (idempotency_key is not None and not idempotency_key.strip()) or (confirm and not idempotency_key):
            return Refused(rule='idempotency_key', reason='A nonblank idempotency key is required')
        field = values.get('field')
        if action == 'delay':
            if field not in ('due', 'air'):
                return Refused(rule='field', reason='Choose due or air')
            try:
                date.fromisoformat(values.get('date') or '')
            except (TypeError, ValueError):
                return Refused(rule='date', reason='An ISO date is required')
        key = idempotency_key or secrets.token_hex(16)
        inputs = {**values, 'idempotency_key': key}
        verb = 'deliverable ' + action
        fingerprint = json.dumps({'verb': verb, 'actor': actor, **inputs}, sort_keys=True, separators=(',', ':'))
        nonce = self.tokens.verify(confirm, verb, actor, inputs) if confirm else None
        if isinstance(nonce, Refused):
            return nonce
        with self.registry._transaction() as db:
            if nonce and db.execute('SELECT 1 FROM used_preview_tokens WHERE nonce=?', (nonce,)).fetchone():
                return Refused(rule='token_used', reason='Preview token has already been used')
            previous = db.execute('SELECT fingerprint, result FROM verb_requests WHERE idempotency_key=?', (key,)).fetchone()
            if previous and previous[0] != fingerprint:
                return Refused(rule='idempotency_key', reason='Idempotency key was used for a different request')
            if previous:
                if nonce:
                    db.execute('INSERT INTO used_preview_tokens VALUES (?)', (nonce,))
                    return Done(result=json.loads(previous[1]))
                return self.tokens.create(verb, actor, inputs, json.loads(previous[1]))
            ref = values['deliverable']
            row = db.execute("SELECT id, project_id, due, air FROM deliverables WHERE id=? OR id=(SELECT project_id FROM bindings WHERE system='notion' AND page_id=?)", (ref, normalize_page_id(ref))).fetchone()
            if not row:
                return Refused(rule='deliverable', reason='Deliverable not found')
            today = datetime.fromtimestamp(self.registry._clock(), MANILA).date().isoformat()
            delivered = bool(db.execute("SELECT 1 FROM milestones WHERE deliverable_id=? AND milestone='delivered'", (row[0],)).fetchone())
            if action == 'miss' and delivered:
                return Refused(rule='delivered', reason='Deliverable has been delivered')
            old = row[2 if field == 'due' else 3] if action == 'delay' else None
            if action == 'delay' and (not old or old < today or values['date'] == old):
                return Refused(rule='date', reason='Move an existing date before it has passed')
            if action == 'miss' and not any(d and d < today for d in row[2:]):
                return Refused(rule='date', reason='No due or air date has passed')
            snapshot = json.dumps([row[0], row[2], row[3]])
            plan = {'action': action, 'deliverable_id': row[0], 'project_id': row[1], **{k: v for k, v in values.items() if k != 'deliverable'}, 'idempotency_key': key}
            if action == 'delay':
                plan['old_date'] = old
            if nonce is None:
                preview = self.tokens.create(verb, actor, inputs, plan)
                preview_nonce = self.tokens.verify(preview.token, verb, actor, inputs)
                assert isinstance(preview_nonce, str)
                db.execute('INSERT INTO jo_state_previews VALUES (?, ?)', (preview_nonce, snapshot))
                return preview
            observed = db.execute('SELECT state FROM jo_state_previews WHERE nonce=?', (nonce,)).fetchone()
            if not observed or observed[0] != snapshot:
                return Refused(rule='deliverable_changed', reason='Deliverable dates changed since preview; preview again')
            now = self.registry._clock()
            if action == 'delay':
                assert field in ('due', 'air')
                db.execute('INSERT INTO deliverable_date_moves VALUES (?, ?, ?, ?, ?, ?, ?)', (row[0], field, old, values['date'], reason, actor, now))
                db.execute('UPDATE deliverables SET ' + field + '=? WHERE id=?', (values['date'], row[0]))
            else:
                db.execute('INSERT INTO deliverable_misses VALUES (?, ?, ?, ?)', (row[0], reason, actor, now))
            cursor = db.execute('INSERT INTO audit (project_id, action, actor, at, before, after) VALUES (?, ?, ?, ?, ?, ?)', (row[0], 'deliverable_' + action, actor, now, snapshot, json.dumps(plan)))
            db.execute('INSERT INTO activity (project_id, subject_id, at, actor, action, summary, audit_id) VALUES (?, ?, ?, ?, ?, ?, ?)', (row[1], row[0], now, actor, 'deliverable_' + action, 'deliverable ' + ('delayed' if action == 'delay' else 'missed'), cursor.lastrowid))
            db.execute('INSERT INTO used_preview_tokens VALUES (?)', (nonce,))
            db.execute('INSERT INTO verb_requests VALUES (?, ?, ?)', (key, fingerprint, json.dumps(plan)))
            return Done(result=plan)

    def rebind(self, values: dict[str, Any], *, actor: str, idempotency_key: str | None = None,
               confirm: str | None = None) -> Outcome:
        identifier, raw_page = values.get('deliverable_id'), values.get('page_id')
        if not actor.strip() or not isinstance(identifier, str) or not isinstance(raw_page, str) or not raw_page.strip():
            return Refused(rule='input', reason='Deliverable and page ID are required')
        if (idempotency_key is not None and not idempotency_key.strip()) or (confirm and not idempotency_key):
            return Refused(rule='idempotency_key', reason='A nonblank idempotency key is required')
        key = idempotency_key or secrets.token_hex(16)
        inputs = {**values, 'idempotency_key': key}
        fingerprint = json.dumps({'verb': 'deliverable rebind', 'actor': actor, **inputs}, sort_keys=True, separators=(',', ':'))
        nonce = self.tokens.verify(confirm, 'deliverable rebind', actor, inputs) if confirm else None
        if isinstance(nonce, Refused):
            return nonce
        page = normalize_page_id(raw_page)
        with self.registry._transaction() as db:
            if nonce and db.execute('SELECT 1 FROM used_preview_tokens WHERE nonce=?', (nonce,)).fetchone():
                return Refused(rule='token_used', reason='Preview token has already been used')
            previous = db.execute('SELECT fingerprint, result FROM verb_requests WHERE idempotency_key=?', (key,)).fetchone()
            if previous and previous[0] != fingerprint:
                return Refused(rule='idempotency_key', reason='Idempotency key was used for a different request')
            if previous and nonce:
                db.execute('INSERT INTO used_preview_tokens VALUES (?)', (nonce,))
                return Done(result=json.loads(previous[1]))
            if previous:
                return self.tokens.create('deliverable rebind', actor, inputs, json.loads(previous[1]))
            row = db.execute('SELECT project_id FROM deliverables WHERE id=?', (identifier,)).fetchone()
            if not row:
                return Refused(rule='deliverable', reason='Deliverable not found')
            bound = db.execute("SELECT project_id FROM bindings WHERE system='notion' AND page_id=?", (page,)).fetchone()
            if bound and bound[0] != identifier:
                return Refused(rule='binding', reason=f'Page is already bound to {bound[0]}')
            current = db.execute("SELECT page_id FROM bindings WHERE system='notion' AND project_id=? AND active=1", (identifier,)).fetchone()
            old_page = current[0] if current else None
            plan = {'action': 'rebind', 'deliverable_id': identifier, 'project_id': row[0], 'page_id': page, 'idempotency_key': key}
            if nonce is None:
                preview = self.tokens.create('deliverable rebind', actor, inputs, plan)
                preview_nonce = self.tokens.verify(preview.token, 'deliverable rebind', actor, inputs)
                assert isinstance(preview_nonce, str)
                db.execute('INSERT INTO jo_state_previews VALUES (?, ?)', (preview_nonce, json.dumps(old_page)))
                return preview
            observed = db.execute('SELECT state FROM jo_state_previews WHERE nonce=?', (nonce,)).fetchone()
            if not observed or observed[0] != json.dumps(old_page):
                return Refused(rule='binding_changed', reason='Binding changed since preview; preview again')
            now = self.registry._clock()
            db.execute("UPDATE bindings SET active=0 WHERE system='notion' AND project_id=?", (identifier,))
            db.execute("INSERT INTO bindings (system, page_id, project_id, bound_at, active) VALUES ('notion', ?, ?, ?, 1) ON CONFLICT(system, page_id) DO UPDATE SET active=1", (page, identifier, now))
            cursor = db.execute('INSERT INTO audit (project_id, action, actor, at, before, after) VALUES (?, ?, ?, ?, ?, ?)', (identifier, 'deliverable_rebind', actor, now, json.dumps({'page_id': old_page}), json.dumps({'page_id': page})))
            db.execute('INSERT INTO activity (project_id, subject_id, at, actor, action, summary, audit_id) VALUES (?, ?, ?, ?, ?, ?, ?)', (row[0], identifier, now, actor, 'deliverable_rebind', 'deliverable rebound', cursor.lastrowid))
            revision = db.execute('SELECT COALESCE(MAX(revision), 0) + 1 FROM sync_intents WHERE project_id=?', (identifier,)).fetchone()[0]
            _intend_sync(db, identifier, revision, now)
            db.execute('INSERT INTO deliverable_sync_intents (intent_id) VALUES (last_insert_rowid())')
            db.execute('INSERT INTO used_preview_tokens VALUES (?)', (nonce,))
            db.execute('INSERT INTO verb_requests VALUES (?, ?, ?)', (key, fingerprint, json.dumps(plan)))
            return Done(result=plan)

    def migrate(self, rows: builtins.list[dict[str, Any]], *, actor: str, apply: bool = False, digest: str | None = None) -> dict[str, Any]:
        import hashlib
        snapshot = json.dumps(sorted(({k: v for k, v in row.items() if k != 't6_id'} for row in rows), key=lambda r: r['page_id']), sort_keys=True, ensure_ascii=False)
        with self.registry._transaction() as db:
            entries: builtins.list[dict[str, Any]] = []
            observed = {normalize_page_id(r['page_id']) for r in rows}
            page_counts = {page: sum(normalize_page_id(r['page_id']) == page for r in rows) for page in observed}
            projected_counts = {r['t6_id']: sum(other.get('t6_id') == r['t6_id'] for other in rows) for r in rows if r.get('t6_id')}
            for row in sorted(rows, key=lambda r: r['page_id']):
                page = normalize_page_id(row['page_id'])
                binding = db.execute("SELECT project_id FROM bindings WHERE system='notion' AND page_id=?", (page,)).fetchone()
                projected = row.get('t6_id')
                existing = db.execute('SELECT id, project_id FROM deliverables WHERE id=?', (binding[0] if binding else None,)).fetchone()
                project_binding = db.execute("SELECT p.id FROM projects p JOIN bindings b ON b.project_id=p.id WHERE b.system='notion' AND b.page_id=?", (normalize_page_id(row.get('project_page') or ''),)).fetchone()
                project = project_binding[0] if project_binding else None
                if (page_counts[page] > 1 or projected and projected_counts[projected] > 1 or binding and not existing or projected and (not existing or projected != existing[0]) or not project or not row.get('code') or existing and existing[1] != project):
                    action, problem = 'review', 'Unplaceable or conflicting page'
                elif binding:
                    action, problem = 'keep', None
                else:
                    action, problem = 'register', None
                entries.append({'page_id': page, 'project_id': project, 'code': row.get('code'), 'episode': row.get('episode'), 'due': row.get('due'), 'air': row.get('air'), 'action': action, 't6_id': existing[0] if existing else None, 'problem': problem})
            fingerprint = hashlib.sha256(json.dumps(entries, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
            if apply and digest != fingerprint:
                receipt = db.execute('SELECT snapshot, entries FROM deliverable_migration_receipts WHERE digest=?', (digest,)).fetchone()
                if not receipt or receipt[0] != snapshot:
                    raise ValueError('Deliverables changed since preview; preview again')
                prior = json.loads(receipt[1])
                if any((old['t6_id'] and (new['action'] != 'keep' or old['t6_id'] != new['t6_id'])) or (not old['t6_id'] and new['action'] != 'review') for old, new in zip(prior, entries)):
                    raise ValueError('Bindings changed since preview; preview again')
                return {'digest': digest, 'entries': entries, 'review': [e for e in entries if e['problem']]}
            if apply:
                for entry in entries:
                    action = entry['action']
                    if action != 'register':
                        continue
                    identifier = entry['t6_id'] or str(T6Id.mint(EntityKind.DELIVERABLE))
                    now = self.registry._clock()
                    db.execute('INSERT INTO deliverables VALUES (?, ?, ?, ?, ?, ?)', (identifier, entry['project_id'], entry['code'], entry['episode'], entry['due'], entry['air']))
                    db.execute("INSERT INTO bindings (system, page_id, project_id, bound_at, active) VALUES ('notion', ?, ?, ?, 1)", (entry['page_id'], identifier, now))
                    cursor = db.execute('INSERT INTO audit (project_id, action, actor, at, before, after) VALUES (?, ?, ?, ?, NULL, ?)', (identifier, 'deliverable_migrated', actor, now, json.dumps({'page_id': entry['page_id']})))
                    db.execute('INSERT INTO activity (project_id, subject_id, at, actor, action, summary, audit_id) VALUES (?, ?, ?, ?, ?, ?, ?)', (entry['project_id'], identifier, now, actor, 'deliverable_migrated', 'deliverable migrated', cursor.lastrowid))
                    _intend_sync(db, identifier, 1, now)
                    db.execute('INSERT INTO deliverable_sync_intents (intent_id) VALUES (last_insert_rowid())')
                    entry.update(action='registered', t6_id=identifier)
                db.execute('INSERT OR IGNORE INTO deliverable_migration_receipts VALUES (?, ?, ?)', (fingerprint, snapshot, json.dumps(entries)))
            return {'digest': fingerprint, 'entries': entries, 'review': [e for e in entries if e['problem']]}
