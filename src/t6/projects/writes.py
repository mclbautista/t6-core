"""Preview and atomically confirm Project hold and resume writes."""
from __future__ import annotations

import json
import secrets

from t6.preview import PreviewTokens
from t6.projects.registry.sqlite import SqliteProjectRegistry, _audit, _intend_sync
from t6.verbs import Done, Outcome, Preview, Refused


class ProjectWrites:
    def __init__(self, registry: SqliteProjectRegistry, tokens: PreviewTokens) -> None:
        self.registry = registry
        self.tokens = tokens

    def run(self, verb: str, project: str, reason: str | None, *, actor: str,
            idempotency_key: str | None = None, confirm: str | None = None,
            notion_editor: str | None = None) -> Outcome:
        if verb not in ('hold', 'resume', 'archive') or not project.strip() or not actor.strip():
            return Refused(rule='input', reason='A verb, Project and actor are required')
        if verb == 'hold' and (reason is None or not reason.strip()):
            return Refused(rule='reason', reason='A reason is required to hold a Project')
        if idempotency_key is not None and not idempotency_key.strip():
            return Refused(rule='idempotency_key', reason='Idempotency key must not be blank')
        if confirm and idempotency_key is None:
            return Refused(rule='idempotency_key', reason='Supply the key from the preview')
        key = idempotency_key or secrets.token_hex(16)  # hex: a leading "-" would read as a CLI option
        inputs = {'project': project, 'reason': reason, 'idempotency_key': key}
        fingerprint = json.dumps({'verb': verb, 'actor': actor, **inputs}, sort_keys=True, separators=(',', ':'))
        nonce: str | Refused | None = None
        if confirm:
            nonce = self.tokens.verify(confirm, f'project {verb}', actor, inputs)
            if isinstance(nonce, Refused):
                return nonce
        with self.registry._transaction() as db:
            if nonce is not None and db.execute('SELECT 1 FROM used_preview_tokens WHERE nonce = ?', (nonce,)).fetchone():
                return Refused(rule='token_used', reason='Preview token has already been used')
            previous = db.execute('SELECT fingerprint, result FROM verb_requests WHERE idempotency_key = ?', (key,)).fetchone()
            if previous is not None and previous[0] != fingerprint:
                return Refused(rule='idempotency_key', reason='Idempotency key was used for a different request')
            if previous is not None and nonce is not None:
                db.execute('INSERT INTO used_preview_tokens VALUES (?)', (nonce,))
                return Done(result=json.loads(previous[1]))
            row = db.execute('SELECT id, revision FROM projects WHERE id = ?', (project,)).fetchone()
            if row is None:
                from t6.projects.registry import normalize_code
                _, form = normalize_code(project)
                matches = db.execute("SELECT id, revision FROM projects WHERE code_form = ? AND rotation = 'in'", (form,)).fetchall()
                row = matches[0] if len(matches) == 1 else None
            if row is None:
                return Refused(rule='project', reason='Project not found')
            project_id, revision = row
            snapshot = json.dumps([project_id, revision])
            if nonce is not None:
                observed = db.execute('SELECT state FROM jo_state_previews WHERE nonce = ?', (nonce,)).fetchone()
                if not observed or observed[0] != snapshot:
                    return Refused(rule='project_changed', reason='Project changed since preview; preview again')
            archived = db.execute('SELECT 1 FROM project_archives WHERE project_id = ?', (project_id,)).fetchone() is not None
            if verb == 'archive':
                plan = {'project_id': project_id, 'action': verb, 'reason': None, 'idempotency_key': key, 'status': 'archived'}
                if nonce is None:
                    preview = self.tokens.create('project archive', actor, inputs, plan)
                    preview_nonce = self.tokens.verify(preview.token, 'project archive', actor, inputs)
                    assert isinstance(preview_nonce, str)
                    db.execute('INSERT INTO jo_state_previews VALUES (?, ?)', (preview_nonce, snapshot))
                    return preview
                if not archived:
                    now = self.registry._clock()
                    db.execute('INSERT INTO project_archives VALUES (?)', (project_id,))
                    db.execute('UPDATE projects SET revision = revision + 1 WHERE id = ?', (project_id,))
                    _audit(db, project_id, 'project_archive', actor, now, {'archived': False}, {'archived': True},
                           summary=f'Project Status set in Notion by {notion_editor}' if notion_editor is not None else None)
                    _intend_sync(db, project_id, revision + 1, now)
                    db.execute('INSERT INTO status_sync_intents VALUES (last_insert_rowid(), 2)')
                db.execute('INSERT INTO used_preview_tokens VALUES (?)', (nonce,))
                db.execute('INSERT INTO verb_requests VALUES (?, ?, ?)', (key, fingerprint, json.dumps(plan)))
                return Done(result=plan)
            if archived and verb == 'hold':
                return Refused(rule='project_archived', reason='Project is archived')
            state = db.execute('SELECT held, reason FROM project_hold_state WHERE project_id = ?', (project_id,)).fetchone()
            held, old_reason = (bool(state[0]), state[1]) if state else (False, None)
            desired = verb == 'hold'
            if previous is None and held == desired and not archived:
                return Refused(rule='project_held' if held else 'project_not_held',
                               reason='Project is already held' if held else 'Project is not held')
            plan = {'project_id': project_id, 'action': verb, 'reason': reason,
                                    'idempotency_key': key, 'status': 'held' if desired else 'resumed'}
            if nonce is None:
                preview = self.tokens.create(f'project {verb}', actor, inputs, plan)
                preview_nonce = self.tokens.verify(preview.token, f'project {verb}', actor, inputs)
                assert isinstance(preview_nonce, str)
                db.execute('INSERT INTO jo_state_previews VALUES (?, ?)', (preview_nonce, snapshot))
                return preview
            now = self.registry._clock()
            result = dict(plan)
            if archived and verb == 'resume':
                db.execute('DELETE FROM project_archives WHERE project_id = ?', (project_id,))
            db.execute('INSERT INTO project_hold_state VALUES (?, ?, ?) ON CONFLICT(project_id) DO UPDATE SET held=excluded.held, reason=excluded.reason',
                       (project_id, int(desired), reason if desired else None))
            db.execute('UPDATE projects SET revision = revision + 1 WHERE id = ?', (project_id,))
            _audit(db, project_id, f'project_{verb}', actor, now,
                   {'held': held, 'reason': old_reason, 'archived': archived}, {'held': desired, 'reason': reason if desired else None, 'archived': False},
                   summary=f'Project Status set in Notion by {notion_editor}' if notion_editor is not None else None)
            _intend_sync(db, project_id, revision + 1, now)
            db.execute('INSERT INTO status_sync_intents VALUES (last_insert_rowid(), ?)', (int(desired),))
            db.execute('INSERT INTO used_preview_tokens VALUES (?)', (nonce,))
            db.execute('INSERT INTO verb_requests VALUES (?, ?, ?)', (key, fingerprint, json.dumps(result)))
            return Done(result=result)
