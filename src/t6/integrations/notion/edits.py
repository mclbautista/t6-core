"""Reconcile watched Notion values against durable T6 state."""
from __future__ import annotations

import json
from typing import Any

from t6.domain import CrmStage, ProductionStage
from t6.domain.project_rules import crm_stage, is_lead
from t6.job_orders.job_order import JobOrderStore
from t6.integrations.notion import named
from t6.integrations.notion.schema import load_snapshot
from t6.preview import PreviewTokens
from t6.studios import asks
from t6.persons.person import NOTION_ACTOR, People
from t6.projects.registry import normalize_page_id
from t6.projects.registry import PageAlreadyBound, Registered
from t6.projects.registry.sqlite import SqliteProjectRegistry, _audit, _close_review, _open_review, latest_stages
from t6.studios.bills import STARTING, Bills
from t6.verbs import Done, Preview, Refused


class NotionEdits:
    def __init__(self, registry: SqliteProjectRegistry, snapshot: dict[str, Any] | None = None, *, bills_on: bool = False) -> None:
        self.registry = registry
        self.bills_on = bills_on
        self._snapshot = snapshot
        self.orders = JobOrderStore(registry, PreviewTokens('internal-notion-reconciliation'))

    def project_dates(self, page: str, dates: dict[str, str | None], coordinators: list[str]) -> dict[str, Any]:
        from t6.concerns.concern import ConcernStore
        project = self.registry.get_by_page(normalize_page_id(page))
        if project is None:
            return {'outcome': 'unbound'}
        concerns = ConcernStore(self.registry, self.orders.tokens)
        concerns.settle_dates(project.id, dates)
        people = {self.registry.bound_entity('notion', normalize_page_id(p)) for p in coordinators}
        people.discard(None)
        if len(people) != 1:
            return {'outcome': 'coordinator_unavailable'}
        owner = next(iter(people))
        assert owner is not None
        return {'outcome': 'reconciled', 'concerns': concerns.reconcile_dates(project.id, owner, dates)}

    def job_order(self, page: str, shown: dict[str, Any], changed: list[str], editor: str, event: str, *, editor_id: str | None = None) -> dict[str, Any]:
        page = normalize_page_id(page)
        jo = self.orders.get(page)
        if jo is None:
            return {'outcome': 'unbound'}
        project = jo['project_id']
        with self.registry._transaction() as db:
            person = db.execute("SELECT p.id FROM persons p JOIN bindings b ON b.project_id = p.id WHERE b.system = 'notion_user' AND b.page_id = ?", (normalize_page_id(editor_id),)).fetchone() if editor_id else None
            actor = str(person[0]) if person else editor
        restore: dict[str, str] = {}
        now = self.registry._clock()
        with self.registry._transaction() as db:
            if 't6_id' in changed:
                value = shown.get('t6_id')
                row = db.execute('SELECT value FROM notion_last_seen WHERE page_id = ? AND property = ?', (page, 't6_id')).fetchone()
                previous = json.loads(row[0]) if row else jo['id']
                if value != jo['id']:
                    restore['t6_id'] = jo['id']
                    if value != previous and project:
                        cursor = db.execute('INSERT INTO audit (project_id, action, actor, at, before, after) VALUES (?, ?, ?, ?, ?, ?)', (jo['id'], 'notion_identity_edit', actor, now, json.dumps({'t6_id': previous}), json.dumps({'t6_id': value})))
                        db.execute('INSERT INTO activity (project_id, subject_id, at, actor, action, summary, audit_id) VALUES (?, ?, ?, ?, ?, ?, ?)', (project, jo['id'], now, actor, 'notion_identity_edit', f'T6 ID edited in Notion by {editor}, put back', cursor.lastrowid))
                db.execute('INSERT INTO notion_last_seen VALUES (?, ?, ?) ON CONFLICT(page_id, property) DO UPDATE SET value=excluded.value', (page, 't6_id', json.dumps(value)))
            if 'status' not in changed:
                return {'outcome': 'ignored', 'restore': restore}
            status = shown.get('status')
            row = db.execute('SELECT value FROM notion_last_seen WHERE page_id = ? AND property = ?', (page, 'jo_status')).fetchone()
            old = json.loads(row[0]) if row else jo['state']['status']
            if status == old or status == jo['state']['status']:
                if status == jo['state']['status']:
                    _close_review(db, 'notion_state_edit', page, now)
                db.execute('INSERT INTO notion_last_seen VALUES (?, ?, ?) ON CONFLICT(page_id, property) DO UPDATE SET value=excluded.value', (page, 'jo_status', json.dumps(status)))
                return {'outcome': 'unchanged', 'restore': restore}
        verb = {'In progress': 'submit', 'Done': 'close', 'Cancelled': 'cancel'}.get(status) if isinstance(status, str) else None
        result: Any = Refused(rule='jo_transition', reason='No matching JO status verb')
        if verb:
            values = {'jo': jo['id']}
            if verb == 'cancel':
                values['reason'] = f'set in Notion by {editor}'
            key = 'notion:' + event + ':jo-status'
            result = People(self.registry, self.orders.tokens).authorize(actor, 'coordinator') if person or editor == NOTION_ACTOR else Refused(rule='permission', reason='Notion editor is not bound to a Person')
            if result is None:
                result = self.orders.write(verb, values, actor=actor, idempotency_key=key, notion_editor=editor)
            if isinstance(result, Preview):
                result = self.orders.write(verb, values, actor=actor, idempotency_key=key, confirm=result.token, notion_editor=editor)
        with self.registry._transaction() as db:
            if isinstance(result, Done):
                _close_review(db, 'notion_state_edit', page, now)
                outcome = 'accepted'
            else:
                reason = result.reason if isinstance(result, Refused) else 'Could not apply status'
                _close_review(db, 'notion_state_edit', page, now)
                _open_review(db, 'notion_state_edit', page, project, {'subject_id': jo['id'], 'property': 'Status', 'value': status, 'editor': editor, 'reason': reason}, now)
                if project:
                    cursor = db.execute('INSERT INTO audit (project_id, action, actor, at, before, after) VALUES (?, ?, ?, ?, ?, ?)', (jo['id'], 'notion_state_flagged', actor, now, json.dumps({'status': old}), json.dumps({'status': status, 'reason': reason})))
                    db.execute('INSERT INTO activity (project_id, subject_id, at, actor, action, summary, audit_id) VALUES (?, ?, ?, ?, ?, ?, ?)', (project, jo['id'], now, actor, 'notion_state_flagged', f'JO Status edited in Notion by {editor}, flagged: {reason}', cursor.lastrowid))
                outcome = 'flagged'
            db.execute('INSERT INTO notion_last_seen VALUES (?, ?, ?) ON CONFLICT(page_id, property) DO UPDATE SET value=excluded.value', (page, 'jo_status', json.dumps(status)))
        return {'outcome': outcome, 'restore': restore}

    def deliverable(self, page: str, shown: dict[str, Any], changed: list[str], editor: str, event: str, *, editor_id: str | None = None) -> dict[str, Any]:
        page = normalize_page_id(page)
        now = self.registry._clock()
        with self.registry._transaction() as db:
            row = db.execute("SELECT d.id, d.project_id FROM deliverables d JOIN bindings b ON b.project_id=d.id WHERE b.system='notion' AND b.page_id=?", (page,)).fetchone()
            if not row:
                return {'outcome': 'unbound'}
            person = db.execute("SELECT p.id FROM persons p JOIN bindings b ON b.project_id=p.id WHERE b.system='notion_user' AND b.page_id=?", (normalize_page_id(editor_id),)).fetchone() if editor_id else None
            actor = str(person[0]) if person else editor
            restore: dict[str, str] = {}
            if 't6_id' in changed:
                value = shown.get('t6_id')
                seen = db.execute("SELECT value FROM notion_last_seen WHERE page_id=? AND property='t6_id'", (page,)).fetchone()
                previous = json.loads(seen[0]) if seen else row[0]
                if value != row[0]:
                    restore['t6_id'] = row[0]
                    if value != previous:
                        cursor = db.execute('INSERT INTO audit (project_id, action, actor, at, before, after) VALUES (?, ?, ?, ?, ?, ?)', (row[0], 'notion_identity_edit', actor, now, json.dumps({'t6_id': previous}), json.dumps({'t6_id': value})))
                        db.execute('INSERT INTO activity (project_id, subject_id, at, actor, action, summary, audit_id) VALUES (?, ?, ?, ?, ?, ?, ?)', (row[1], row[0], now, actor, 'notion_identity_edit', f'T6 ID edited in Notion by {editor}, put back', cursor.lastrowid))
                db.execute("INSERT INTO notion_last_seen VALUES (?, 't6_id', ?) ON CONFLICT(page_id, property) DO UPDATE SET value=excluded.value", (page, json.dumps(value)))
            if 'status' in changed:
                from t6.deliverables.deliverable import deliverable_status
                expected = deliverable_status(db, row[0])
                value = shown.get('status')
                seen = db.execute("SELECT value FROM notion_last_seen WHERE page_id=? AND property='deliverable_status'", (page,)).fetchone()
                previous = json.loads(seen[0]) if seen else expected
                if value != expected:
                    restore['status'] = expected
                    if value != previous:
                        reason = 'Status is derived; record the milestone instead'
                        cursor = db.execute('INSERT INTO audit (project_id, action, actor, at, before, after) VALUES (?, ?, ?, ?, ?, ?)', (row[0], 'notion_status_edit', actor, now, json.dumps({'status': expected}), json.dumps({'status': value, 'reason': reason})))
                        db.execute('INSERT INTO activity (project_id, subject_id, at, actor, action, summary, audit_id) VALUES (?, ?, ?, ?, ?, ?, ?)', (row[1], row[0], now, actor, 'notion_status_edit', f'Status edited in Notion by {editor}, put back: {reason}', cursor.lastrowid))
                db.execute("INSERT INTO notion_last_seen VALUES (?, 'deliverable_status', ?) ON CONFLICT(page_id, property) DO UPDATE SET value=excluded.value", (page, json.dumps(value)))
            return {'outcome': 'ignored', 'restore': restore}

    def projection(self, page: str, values: dict[str, Any], *, record: bool, initialize: bool = False) -> dict[str, Any]:
        page = normalize_page_id(page)
        allowed: dict[str, bool] = {}
        with self.registry._transaction() as db:
            for name, value in values.items():
                row = db.execute('SELECT value FROM notion_last_seen WHERE page_id = ? AND property = ?', (page, name)).fetchone()
                allowed[name] = row is None or json.loads(row[0]) == value
                if name == 'jo_status' and db.execute("SELECT 1 FROM review_items WHERE kind = 'notion_state_edit' AND page_id = ? AND resolved_at IS NULL", (page,)).fetchone():
                    allowed[name] = False
                if record or (initialize and row is None):
                    db.execute('INSERT INTO notion_last_seen VALUES (?, ?, ?) ON CONFLICT(page_id, property) DO UPDATE SET value=excluded.value', (page, name, json.dumps(value)))
        return {'allowed': allowed}

    def _crm_stage(self, status: str | None, option_id: str | None) -> CrmStage | None:
        """The CRM stage a Status option stands for: found by its ID, else by its label."""
        self._snapshot = self._snapshot or load_snapshot()
        found = named.from_option(self._snapshot, 'projects', 'status', {'id': option_id, 'name': status})
        return found if isinstance(found, CrmStage) else None

    def _record_stage(self, page: str, project_id: str, status: str | None, to: str, editor: str, actor: str, event: str, old: Any) -> None:
        """Record a CRM stage change by a known Person: history, audit, Activity. Never blocked, never synced back."""
        now = self.registry._clock()
        with self.registry._transaction() as db:
            recorded = latest_stages(db, project_id).get(project_id)
            before = recorded[0] if recorded else (str(old) if old else None)
            last = db.execute('SELECT event FROM project_stage_history WHERE project_id = ? ORDER BY id DESC LIMIT 1', (project_id,)).fetchone()
            # A move from t6 may already have recorded where this edit put the stage (#982): the same start, or a replaced move.
            known = before == to and (to == 'In-Progress' or (last is not None and last[0].startswith(('move-replaced:', 'move-reverted:'))))
            added = 0 if known else db.execute(
                'INSERT OR IGNORE INTO project_stage_history (project_id, at, actor, field, from_value, to_value, event) VALUES (?, ?, ?, ?, ?, ?, ?)',
                (project_id, now, actor, 'crm_stage', before, to, 'notion:' + event)).rowcount
            if added:
                _audit(db, project_id, 'crm_stage_changed', actor, now, {'crm_stage': before}, {'crm_stage': to},
                       summary=f'CRM stage {before or "none"} to {to}, set in Notion by {editor}')
                db.execute('INSERT OR IGNORE INTO crm_edit_history (project_id, at, property, from_value, to_value, actor, event) VALUES (?, ?, ?, ?, ?, ?, ?)',
                           (project_id, now, 'Status', before or '', to, editor, 'notion:' + event))
                if before != to:
                    asks.record(db, 'notion:' + event, project_id, to)
                if self.bills_on and before != to and to in STARTING:
                    Bills(self.registry).down_payment_due(db, project_id, actor=actor, source='notion:' + event)
            _close_review(db, 'notion_project_status', page, now)
            db.execute("INSERT INTO notion_last_seen VALUES (?, 'project_status', ?) ON CONFLICT(page_id, property) DO UPDATE SET value=excluded.value", (page, json.dumps(status)))

    def _record_lead_status(self, project_id: str, status: str, editor: str, event: str, old: Any) -> None:
        """A Lead's Status edit to a non-CRM status (Standby, Archiving, Airing...) is one History row: From the current stage, To the Status."""
        with self.registry._transaction() as db:
            recorded = latest_stages(db, project_id).get(project_id)
            stage = crm_stage(recorded[0] if recorded else None, old)
            if stage is not None and is_lead(stage):
                db.execute('INSERT OR IGNORE INTO crm_edit_history (project_id, at, property, from_value, to_value, actor, event) VALUES (?, ?, ?, ?, ?, ?, ?)',
                           (project_id, self.registry._clock(), 'Status', stage.value, status, editor, 'notion:' + event))

    def register_created_page(self, page: str, event: str, status: str | None, option_id: str | None, actor: str,
                               relations: dict[str, list[str]] | None = None) -> dict[str, Any]:
        """Register a newly created Projects page as a Lead: out of rotation, no code, the Status it shows as its first stage.

        The event ID is the idempotency key, so a replayed event registers once. Creating the
        page is the explicit registration ADR 0001 asks for. `relations` are the names the Lead relations show now (by label):
        like the Status, they are the baseline, so the first edit has a real From.
        """
        page = normalize_page_id(page)
        key = 'notion:event:' + event
        registered = self.registry.register(actor=actor, idempotency_key=key, notion_page_id=page)
        if isinstance(registered, PageAlreadyBound):
            return {'outcome': 'already_bound'}
        if not isinstance(registered, Registered):
            return {'outcome': 'refused'}
        project_id = registered.project.id
        stage = self._crm_stage(status, option_id)
        if registered.created:
            now = self.registry._clock()
            with self.registry._transaction() as db:
                if stage is not None:
                    db.execute('INSERT INTO project_stage_history (project_id, at, actor, field, from_value, to_value, event) VALUES (?, ?, ?, ?, ?, ?, ?)',
                               (project_id, now, actor, 'crm_stage', None, stage.value, 'notion:' + event + ':created'))
                    _audit(db, project_id, 'crm_stage_changed', actor, now, {'crm_stage': None}, {'crm_stage': stage.value},
                           summary=f'CRM stage none to {stage.value}, page created in Notion')
                    if is_lead(stage):
                        asks.record(db, 'notion:' + event + ':created', project_id, asks.NEW)
                    if self.bills_on and stage.value in STARTING:
                        Bills(self.registry).down_payment_due(db, project_id, actor=actor, source='notion:' + event)
                # The Status shown now is the baseline, so reading it later is not an edit.
                db.execute("INSERT INTO notion_last_seen VALUES (?, 'project_status', ?) ON CONFLICT(page_id, property) DO UPDATE SET value=excluded.value", (page, json.dumps(status)))
                for label, names in (relations or {}).items():
                    db.execute('INSERT INTO notion_last_seen VALUES (?, ?, ?) ON CONFLICT(page_id, property) DO UPDATE SET value=excluded.value', (page, 'crm_' + label, json.dumps(names)))
        return {'outcome': 'registered' if registered.created else 'replayed', 'project_id': project_id}

    def crm_edit(self, page: str, label: str, names: list[str], editor: str, event: str) -> dict[str, Any]:
        """Keep one History row for an edit of a Lead's relation (shown by name): once per event, and only while the Project is a Lead."""
        page = normalize_page_id(page)
        project = self.registry.get_by_page(page)
        if project is None:
            return {'outcome': 'unbound'}
        key = 'crm_' + label
        with self.registry._transaction() as db:
            recorded = latest_stages(db, project.id).get(project.id)
            seen = db.execute("SELECT value FROM notion_last_seen WHERE page_id = ? AND property = 'project_status'", (page,)).fetchone()
        if not is_lead(crm_stage(recorded[0] if recorded else None, json.loads(seen[0]) if seen else None)):
            return {'outcome': 'not_a_lead'}
        now = self.registry._clock()
        with self.registry._transaction() as db:
            row = db.execute('SELECT value FROM notion_last_seen WHERE page_id = ? AND property = ?', (page, key)).fetchone()
            old = [str(name) for name in json.loads(row[0])] if row else []
            if old == names:
                return {'outcome': 'unchanged'}
            db.execute('INSERT OR IGNORE INTO crm_edit_history (project_id, at, property, from_value, to_value, actor, event) VALUES (?, ?, ?, ?, ?, ?, ?)',
                       (project.id, now, label, ', '.join(old), ', '.join(names), editor, 'notion:' + event))
            db.execute('INSERT INTO notion_last_seen VALUES (?, ?, ?) ON CONFLICT(page_id, property) DO UPDATE SET value=excluded.value', (page, key, json.dumps(names)))
        return {'outcome': 'recorded'}

    def production_stage(self, page: str, option: dict[str, Any] | None, editor: str, event: str, editor_id: str | None) -> dict[str, Any]:
        """Keep an edit of the production Stage (not the CRM stage), once per event, and date the bills it makes due (#991)."""
        page = normalize_page_id(page)
        project = self.registry.get_by_page(page)
        if project is None:
            return {'outcome': 'unbound'}
        option_id = option.get('id') if option else None
        self._snapshot = self._snapshot or load_snapshot()
        stage = named.from_option(self._snapshot, 'projects', 'stage', option)
        person = self.registry.bound_entity('notion_user', normalize_page_id(editor_id)) if editor_id else None
        actor = person or editor
        with self.registry._transaction() as db:
            seen = db.execute("SELECT value FROM notion_last_seen WHERE page_id = ? AND property = 'production_stage'", (page,)).fetchone()
            if seen is not None and json.loads(seen[0]) == option_id:
                return {'outcome': 'unchanged'}
            added = db.execute('INSERT OR IGNORE INTO project_production_stage_history (project_id, at, actor, option_id, event) '
                               'VALUES (?, ?, ?, ?, ?)', (project.id, self.registry._clock(), actor, option_id, 'notion:' + event)).rowcount
            if not added:
                return {'outcome': 'unchanged'}
            db.execute("INSERT INTO notion_last_seen VALUES (?, 'production_stage', ?) ON CONFLICT(page_id, property) DO UPDATE SET value=excluded.value",
                       (page, json.dumps(option_id)))
            if self.bills_on and isinstance(stage, ProductionStage):
                Bills(self.registry).stage_reached(db, project.id, stage, actor=actor, source='stage:' + event)
        return {'outcome': 'recorded'}

    def project_status(self, page: str, status: str | None, editor: str, event: str, editor_id: str | None, field: str = "status", option_id: str | None = None) -> dict[str, Any]:
        from t6.projects.writes import ProjectWrites
        page = normalize_page_id(page)
        project = self.registry.get_by_page(page)
        if project is None:
            return {'outcome': 'unbound'}
        now = self.registry._clock()
        property_name = 'Health' if field == 'health' else 'Status'
        cache_key = 'project_' + field
        review_kind = 'notion_project_' + field
        with self.registry._transaction() as db:
            person = db.execute("SELECT p.id FROM persons p JOIN bindings b ON b.project_id = p.id WHERE b.system = 'notion_user' AND b.page_id = ?", (normalize_page_id(editor_id),)).fetchone() if editor_id else None
            actor = str(person[0]) if person else editor
            row = db.execute('SELECT value FROM notion_last_seen WHERE page_id = ? AND property = ?', (page, cache_key)).fetchone()
            old = json.loads(row[0]) if row else None
            if row is not None and old == status:
                return {'outcome': 'unchanged'}
        normalized = ''.join(c for c in (status or '').lower() if c.isalnum())
        if field == 'status' and person:
            stage = self._crm_stage(status, option_id)
            if stage is None and normalized in ('inprogress', 'inprogresstvc'):
                with self.registry._transaction() as db:
                    recorded = latest_stages(db, project.id).get(project.id)
                stage_now = recorded[0] if recorded else None
                # t6 may have recorded this start already, in a move, before the webhook for it arrived (#982).
                if crm_stage(stage_now, old) is not None or (stage_now == 'In-Progress' and crm_stage(None, old) is not None):
                    self._record_stage(page, project.id, status, 'In-Progress', editor, actor, event, old)
                    return {'outcome': 'accepted'}
                # With no stage recorded, a Status row in History is a Lead's move to Standby or the like: this is its start,
                # unless it has been In-Progress since that row (a running Project): the last seen Status says so, or the
                # audit holds a `resume` or a refused In-Progress edit. It goes on to `resume`, which lifts that move's hold.
                was = ''.join(c for c in str(old or '').lower() if c.isalnum())
                with self.registry._transaction() as db:
                    paused = stage_now is None and was not in ('inprogress', 'inprogresstvc') and db.execute(
                        "SELECT 1 FROM crm_edit_history h WHERE h.project_id = ? AND h.property = 'Status' AND NOT EXISTS "
                        "(SELECT 1 FROM audit a WHERE a.project_id = h.project_id AND a.at >= h.at AND (a.action = 'project_resume' "
                        "OR (a.action = 'notion_state_flagged' AND json_extract(a.after, '$.status') LIKE '%in-progress%')))",
                        (project.id,)).fetchone()
                if paused:
                    self._record_stage(page, project.id, status, 'In-Progress', editor, actor, event, old)
            elif stage is not None:
                self._record_stage(page, project.id, status, stage.value, editor, actor, event, old)
                return {'outcome': 'accepted'}
        if field == 'status' and status and self._crm_stage(status, option_id) is None:
            self._record_lead_status(project.id, status, editor, event, old)
        verb = ('resume' if normalized in ('inprogress', 'inprogresstvc', 'airing') else 'hold' if normalized in ('standby', 'archiving') else 'archive' if normalized == 'archived' else None) if field == 'status' else None
        result: Any = Refused(rule='project_' + field, reason=f'No matching Project {property_name} verb')
        if verb:
            writes = ProjectWrites(self.registry, PreviewTokens('internal-notion-reconciliation'))
            key = 'notion:' + event + ':project-status'
            result = People(self.registry, writes.tokens).authorize(actor, 'coordinator' if verb == 'archive' else 'operator') if person or editor == NOTION_ACTOR else Refused(rule='permission', reason='Notion editor is not bound to a Person')
            reason = f'set in Notion by {editor}' if verb == 'hold' else None
            if result is None:
                result = writes.run(verb, project.id, reason, actor=actor, idempotency_key=key, notion_editor=editor)
            if isinstance(result, Preview):
                result = writes.run(verb, project.id, reason, actor=actor, idempotency_key=key, confirm=result.token, notion_editor=editor)
        with self.registry._transaction() as db:
            if isinstance(result, Done):
                _close_review(db, review_kind, page, now)
                outcome = 'accepted'
            else:
                reason = result.reason if isinstance(result, Refused) else 'Could not apply status'
                _close_review(db, review_kind, page, now)
                _open_review(db, review_kind, page, project.id, {'property': property_name, 'value': status, 'editor': editor, 'reason': reason}, now)
                cursor = db.execute('INSERT INTO audit (project_id, action, actor, at, before, after) VALUES (?, ?, ?, ?, ?, ?)', (project.id, 'notion_state_flagged', actor, now, json.dumps({'status': old}), json.dumps({'status': status, 'reason': reason})))
                db.execute('INSERT INTO activity (project_id, at, actor, action, summary, audit_id) VALUES (?, ?, ?, ?, ?, ?)', (project.id, now, actor, 'notion_state_flagged', f'Project {property_name} edited in Notion by {editor}, flagged: {reason}', cursor.lastrowid))
                outcome = 'flagged'
            db.execute('INSERT INTO notion_last_seen VALUES (?, ?, ?) ON CONFLICT(page_id, property) DO UPDATE SET value=excluded.value', (page, cache_key, json.dumps(status)))
        return {'outcome': outcome}

