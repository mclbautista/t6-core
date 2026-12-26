"""Person identity, migration and previewed writes."""
from __future__ import annotations

import hashlib
import json
import secrets
import re
from contextlib import nullcontext
from datetime import time
from typing import Any, Iterable, Mapping

from t6.deliverables.vfxprep import grant as vfxprep_grant
from t6.integrations.google.config import signin_client as signin_client  # the server passes it to the CRM web app
from t6.integrations.google.sharing import PERMISSION as BOOKINGS, enqueue as enqueue_sharing
from t6.ids import EntityKind, T6Id
from t6.preview import PreviewTokens
from t6.projects.registry.core import normalize_page_id
from t6.projects.registry.sqlite import SqliteProjectRegistry, _audit
from t6.verbs import Done, Outcome, Refused
from t6.vocabulary import PERSON_KINDS


AUTO_ACTOR = 'Sixto (auto)'
"""The named service behind automatic Concern changes. It may run Concern verbs and nothing else."""

BAY_SCANNER = 'bay-scanner'
"""The service the Mac mini posts bay scan reports as (ADR 0008). It may run `bay scan report` and nothing else."""

FLEET_PAGE = 'fleet-page'
"""The fleet page app's own service (t6-fleet#1, ADR 0003: one owner per credential). Reads `agent list`; granted `agent_usage` in
`T6_API_SERVICE_PERMISSIONS`, never `admin` or `fleet` (#872)."""

SERVICES = frozenset({'gateway', 'worker', 'reports', 'watchdog', 'munki', 'hermes', 'mcp', 'transcribe', AUTO_ACTOR, BAY_SCANNER, FLEET_PAGE})

# Internal actors: named, not a Person, used only inside the worker by one handler. They are not in SERVICES, so no API secret
# can name them and `T6_API_SERVICE_PERMISSIONS` cannot grant them anything; their grants are fixed here.
CALENDAR_ACTOR = 'google-calendar'  # inbound Google Calendar edits (#270): Google names no editor, calendar sharing is the check
FRAMEIO_ACTOR = 'frameio'  # Frame.io events (#275): a file landing in a Deliverable's folder, a client viewing a share. It writes its own rows and runs no verb
NOTION_ACTOR = 'T6 Notion'  # edits made in Notion by the T6 integration itself: no Person is bound to it, so it may run the coordinator and operator verbs
INTERNAL_ACTORS: Mapping[str, frozenset[str]] = {CALENDAR_ACTOR: frozenset({'bookings'}), FRAMEIO_ACTOR: frozenset(), NOTION_ACTOR: frozenset({'operator', 'coordinator'})}


def is_not_a_person(actor: str) -> bool:
    """A service or an internal actor: named in code or configuration, not a Person of the registry."""
    return actor in SERVICES or actor in INTERNAL_ACTORS


EMAIL = re.compile(r"[a-z0-9!#$%&'*+/=?^_`{|}~.-]+@(?:[a-z0-9-]+\.)+[a-z]{2,}")
"""An address in lower case. Only the shape is checked: whether Google knows it shows at the first sign-in."""
PERMISSIONS = frozenset({"operator", "coordinator", "bookings", "drives", "admin", "llm", "unmasked", "fleet", "bays_edit", "minutes", "bay_scan", "project_links", "agent_usage", "pipeline"})
SERVICE_PERMISSIONS = PERMISSIONS - {"pipeline"}
"""What `T6_API_SERVICE_PERMISSIONS` may grant a service. The pipeline page shows billing, so only Persons get `pipeline` (ADR 0005)."""
STAFF_RULE = "role:staff"
"""An allowed-tapper rule: any active staff Person (a kind, not a permission, so it is not in `PERMISSIONS`)."""


class People:
    def __init__(self, registry: SqliteProjectRegistry, tokens: PreviewTokens,
                 service_permissions: Mapping[str, frozenset[str]] | None = None) -> None:
        self.registry, self.tokens = registry, tokens
        self.service_permissions = dict(service_permissions or {})
        if any(name not in SERVICES or not grants <= SERVICE_PERMISSIONS
               for name, grants in self.service_permissions.items()):
            raise ValueError('Invalid service or permission in service grants')

    @staticmethod
    def auto_refusal(noun: str) -> Refused | None:
        """`Sixto (auto)` may run Concern verbs and nothing else."""
        return None if noun == 'concern' else Refused(rule='service', reason=f'{AUTO_ACTOR} may only run concern verbs')

    @staticmethod
    def scanner_refusal(noun: str, verb: str) -> Refused | None:
        """`bay-scanner` may post a bay scan report and nothing else, not even a read."""
        return None if (noun, verb) == ('bay', 'scan report') else Refused(rule='service', reason=f'{BAY_SCANNER} may only post bay scan reports')

    def get(self, person_id: str) -> dict[str, Any] | None:
        with self.registry._transaction() as db:
            row = db.execute('SELECT id, kind, departments, roles, telegram_id, master_brief, active FROM persons WHERE id = ?', (person_id,)).fetchone()
            if not row:
                return None
            bindings = db.execute("SELECT page_id, active FROM bindings WHERE system = 'notion' AND project_id = ? ORDER BY bound_at", (person_id,)).fetchall()
            shift = db.execute('SELECT pattern, start, end FROM person_shifts WHERE person_id = ?', (person_id,)).fetchone()
            project_roles = [dict(project_id=r[0], role=r[1]) for r in db.execute('SELECT project_id, role FROM project_person_roles WHERE person_id = ? ORDER BY project_id, role', (person_id,))]
            permissions = [r[0] for r in db.execute("SELECT permission FROM person_permissions WHERE person_id = ? ORDER BY permission", (person_id,))]
        return dict(project_roles=project_roles, shift=dict(pattern=shift[0], start=shift[1], end=shift[2]) if shift else None, permissions=permissions, id=row[0], kind=row[1], departments=json.loads(row[2]), roles=json.loads(row[3]), telegram_id=row[4], master_brief=bool(row[5]), active=bool(row[6]), bindings=[dict(page_id=b[0], active=bool(b[1])) for b in bindings])

    def google_email(self, person_id: str) -> str | None:
        """The address this Person signs in to the CRM web app with. Only a caller with `admin` may be shown it."""
        with self.registry._transaction() as db:
            row = db.execute('SELECT email FROM person_google WHERE person_id = ?', (person_id,)).fetchone()
        return str(row[0]) if row else None

    def by_telegram(self, telegram_id: int) -> str | None:
        """The ID of the active Person holding this Telegram ID."""
        with self.registry._transaction() as db:
            row = db.execute('SELECT id FROM persons WHERE telegram_id = ? AND active = 1', (telegram_id,)).fetchone()
        return str(row[0]) if row else None

    def authorize(self, actor: str, role: str) -> Refused | None:
        with self.registry._transaction() as db:
            return self._authorize(db, actor, role)

    def _authorize(self, db: Any, actor: str, role: str) -> Refused | None:
        if role == 'gateway':
            return None if actor == 'gateway' else Refused(rule='service', reason='Only the gateway may capture or undo a recording post')
        if role == 'staff':
            person = None if is_not_a_person(actor) else db.execute("SELECT kind, active FROM persons WHERE id = ?", (actor,)).fetchone()
            return None if person and person[1] and person[0] == 'staff' else Refused(rule='permission', reason='needs active staff Person')
        if actor in INTERNAL_ACTORS:
            return None if role in INTERNAL_ACTORS[actor] else Refused(rule='permission', reason=f'needs {role}')
        if actor == AUTO_ACTOR:
            # Fixed, never read from configuration: reads and the coordinator verbs, narrowed to Concern verbs by `auto_refusal`.
            return None if role in ('reader', 'coordinator') else Refused(rule='permission', reason=f'needs {role}')
        if actor in SERVICES:
            service_grants = self.service_permissions.get(actor, frozenset())
            if role == 'reader' or role in service_grants or (role in ('operator', 'coordinator', 'agent_usage') and 'admin' in service_grants) or (role == 'coordinator' and 'operator' in service_grants):
                return None
            return Refused(rule='permission', reason=f'needs {role}')
        person = db.execute("SELECT kind, active FROM persons WHERE id = ?", (actor,)).fetchone()
        if not person or not person[1]:
            return Refused(rule='permission', reason='needs active Person')
        if role == 'reader':
            return None if person[0] == 'staff' else Refused(rule='permission', reason='needs active staff Person')
        permissions = {row[0] for row in db.execute('SELECT permission FROM person_permissions WHERE person_id = ?', (actor,))}
        if role not in permissions and not (role in ('operator', 'coordinator', 'agent_usage') and 'admin' in permissions) and not (role == 'coordinator' and 'operator' in permissions):
            return Refused(rule='permission', reason=f'needs {role}')
        return None

    def vfxprep_write_refusal(self, actor: str, package: str, db: Any = None) -> Refused | None:
        """The `no_grant` rule: a vfxprep write needs the owner (`admin`) or a live `vfxprep_write` grant on this Package.
        Every vfxprep write verb calls this before it previews or applies. `db` asks inside the caller's transaction."""
        with nullcontext(db) if db is not None else self.registry._transaction() as db:
            now = self.registry._clock()
            vfxprep_grant.expire_due(db, now, package)
            if not is_not_a_person(actor):
                if self._authorize(db, actor, 'admin') is None or vfxprep_grant.is_live(db, actor, package, now):
                    return None
            return Refused(rule='no_grant', reason=f'{actor} has no live {vfxprep_grant.PERMISSION} grant on {package}')

    def vfxprep_owner_refusal(self, actor: str) -> Refused | None:
        """The `owner_only` rule: `vfxprep restore` is the owner's (`admin`) alone; a grant does not reach it."""
        with self.registry._transaction() as db:
            if not is_not_a_person(actor) and self._authorize(db, actor, 'admin') is None:
                return None
        return Refused(rule='owner_only', reason='Only the owner may restore a Resolve project from a backup')

    def allows_telegram(self, telegram_id: int | None, rule: Any) -> bool:
        """Resolve an active Telegram user and evaluate an action's allowed-tapper rule."""
        with self.registry._transaction() as db:
            person = db.execute('SELECT id FROM persons WHERE active = 1 AND telegram_id = ?', (telegram_id,)).fetchone()
            if person is None:
                return False
            return self._allows(db, person[0], rule)

    def _allows(self, db: Any, person_id: str, candidate: Any) -> bool:
        if isinstance(candidate, str):
            if candidate.startswith('person:'):
                return bool(person_id == candidate[7:])
            if candidate.startswith('permission:'):
                return self._authorize(db, person_id, candidate[11:]) is None
            if candidate == STAFF_RULE:
                return self._authorize(db, person_id, 'staff') is None
        if isinstance(candidate, dict) and isinstance(candidate.get('any_of'), list):
            return any(self._allows(db, person_id, child) for child in candidate['any_of'])
        return False

    def seed_operators(self, telegram_ids: Iterable[int]) -> dict[str, Any]:
        """Seed once after Persons have been imported; retain the first report."""
        with self.registry._transaction() as db:
            previous = db.execute('SELECT unmatched FROM permission_seed WHERE id = 1').fetchone()
            if previous:
                return {'unmatched': json.loads(previous[0]), 'seeded': False}
            unmatched = []
            for telegram_id in dict.fromkeys(telegram_ids):
                people = db.execute('SELECT id FROM persons WHERE telegram_id = ?', (telegram_id,)).fetchall()
                if not people:
                    unmatched.append(telegram_id)
                for (person_id,) in people:
                    db.execute("INSERT OR IGNORE INTO person_permissions VALUES (?, 'operator')", (person_id,))
                    _audit(db, person_id, 'person_grant', 'operator seed', self.registry._clock(), None, {'permission': 'operator'})
            db.execute('INSERT INTO permission_seed VALUES (1, ?)', (json.dumps(unmatched),))
            return {'unmatched': unmatched, 'seeded': True}

    def migrate(self, contacts: Iterable[Any], *, actor: str, apply: bool = False, digest: str | None = None) -> dict[str, Any]:
        contacts = tuple(contacts)
        snapshot = json.dumps(sorted((normalize_page_id(c.page_id), c.name, c.telegram_user_id) for c in contacts), ensure_ascii=False)
        with self.registry._transaction() as db:
            entries = []
            seen = set()
            telegram_pages: dict[int, str] = {}
            for contact in contacts:
                page = normalize_page_id(contact.page_id)
                if page in seen:
                    continue
                seen.add(page)
                binding = db.execute("SELECT project_id FROM bindings WHERE system = 'notion' AND page_id = ?", (page,)).fetchone()
                holder = db.execute('SELECT id FROM persons WHERE active = 1 AND telegram_id = ?', (contact.telegram_user_id,)).fetchone() if contact.telegram_user_id is not None else None
                duplicate = contact.telegram_user_id is not None and contact.telegram_user_id in telegram_pages
                if contact.telegram_user_id is not None:
                    telegram_pages[contact.telegram_user_id] = page
                action = 'keep' if binding and db.execute('SELECT 1 FROM persons WHERE id = ?', (binding[0],)).fetchone() else 'review' if binding or holder or duplicate else 'register'
                kind = None
                if action == 'keep':
                    kind = db.execute('SELECT kind FROM persons WHERE id = ?', (binding[0],)).fetchone()[0]
                problem = 'Page or Telegram ID already belongs to another entity' if action == 'review' else 'Kind is unknown' if kind is None else None
                entries.append(dict(page_id=page, name=contact.name, telegram_id=contact.telegram_user_id, kind=kind, action=action, t6_id=binding[0] if binding else None, problem=problem))
            # Include input values as well as state, so confirmation cannot silently change the plan.
            fingerprint = hashlib.sha256(json.dumps(entries, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
            if apply and digest != fingerprint:
                receipt = db.execute('SELECT contacts, entries FROM person_migration_receipts WHERE digest = ?', (digest,)).fetchone()
                if receipt is None or receipt[0] != snapshot:
                    raise ValueError('Contacts changed since preview; preview again')
                prior = json.loads(receipt[1])
                for entry in prior:
                    bound = db.execute("SELECT project_id FROM bindings WHERE system = 'notion' AND page_id = ?", (entry['page_id'],)).fetchone()
                    if (bound[0] if bound else None) != entry['t6_id']:
                        raise ValueError('Bindings changed since preview; preview again')
                return {'digest': digest, 'entries': entries, 'review': [e for e in entries if e['problem'] is not None]}
            if apply:
                # Older releases seeded on database open, before any Person
                # existed. Discard that premature report as part of import so
                # the post-import seed can match the newly registered IDs.
                if not db.execute('SELECT 1 FROM persons LIMIT 1').fetchone():
                    db.execute('DELETE FROM permission_seed WHERE id = 1')
                for entry in entries:
                    if entry['action'] != 'register':
                        continue
                    # A preceding row in this same migration may have claimed the ID.
                    holder = db.execute('SELECT id FROM persons WHERE active = 1 AND telegram_id = ?', (entry['telegram_id'],)).fetchone() if entry['telegram_id'] is not None else None
                    if holder:
                        entry.update(action='review', problem=f'Telegram ID held by {holder[0]}')
                        continue
                    person_id = str(T6Id.mint(EntityKind.PERSON))
                    now = self.registry._clock()
                    db.execute("INSERT INTO persons VALUES (?, NULL, '[]', '[]', ?, 0, 1)", (person_id, entry['telegram_id']))
                    db.execute("INSERT INTO bindings (system, page_id, project_id, bound_at, active) VALUES ('notion', ?, ?, ?, 1)", (entry['page_id'], person_id, now))
                    _audit(db, person_id, 'person_migrated', actor, now, None, {'page_id': entry['page_id'], 'telegram_id': entry['telegram_id']})
                    entry.update(action='registered', t6_id=person_id)
                db.execute('INSERT OR REPLACE INTO person_migration_receipts VALUES (?, ?, ?)', (fingerprint, snapshot, json.dumps(entries)))
        return {'digest': fingerprint, 'entries': entries, 'review': [e for e in entries if e['problem'] is not None]}

    def write(self, verb: str, values: dict[str, Any], *, actor: str, idempotency_key: str | None = None, confirm: str | None = None) -> Outcome:
        if not actor.strip() or (idempotency_key is not None and not idempotency_key.strip()):
            return Refused(rule='input', reason='Actor and a nonblank idempotency key are required')
        if confirm and not idempotency_key:
            return Refused(rule='idempotency_key', reason='Supply the key from the preview')
        key = idempotency_key or secrets.token_hex(16)  # hex: a leading "-" would read as a CLI option
        inputs = {**values, 'idempotency_key': key}
        fingerprint = json.dumps({'verb': verb, 'actor': actor, **inputs}, sort_keys=True, separators=(',', ':'))
        nonce = self.tokens.verify(confirm, f'person {verb}', actor, inputs) if confirm else None
        if isinstance(nonce, Refused):
            return nonce
        with self.registry._transaction() as db:
            if verb in ('grant', 'revoke'):
                scoped = values.get('permission') == vfxprep_grant.PERMISSION
                refusal = self._authorize(db, actor, 'admin' if scoped else 'operator')  # the scoped write grant is the owner's alone
                if refusal:
                    return refusal
            if nonce and db.execute('SELECT 1 FROM used_preview_tokens WHERE nonce = ?', (nonce,)).fetchone():
                return Refused(rule='token_used', reason='Preview token has already been used')
            previous = db.execute('SELECT fingerprint, result FROM verb_requests WHERE idempotency_key = ?', (key,)).fetchone()
            if previous and previous[0] != fingerprint:
                return Refused(rule='idempotency_key', reason='Idempotency key was used for a different request')
            if previous and nonce:
                db.execute('INSERT INTO used_preview_tokens VALUES (?)', (nonce,))
                return Done(result=json.loads(previous[1]))
            if verb == 'add':
                page = normalize_page_id(values.get('page_id', ''))
                if not page or values.get('kind') not in PERSON_KINDS:
                    return Refused(rule='input', reason='A page ID and valid kind are required')
                if db.execute("SELECT 1 FROM bindings WHERE system = 'notion' AND page_id = ?", (page,)).fetchone():
                    return Refused(rule='binding', reason='Page is already bound')
                person_id = None
            elif verb in ('set-google', 'set-telegram', 'rebind', 'shift', 'classify', 'master-brief', 'grant', 'revoke', 'assign', 'unassign'):
                person_id = values.get('person_id')
                target = db.execute('SELECT active FROM persons WHERE id = ?', (person_id,)).fetchone()
                if not target:
                    return Refused(rule='person', reason='Person not found')
            else:
                return Refused(rule='input', reason='Unknown verb')
            if verb in ('assign', 'unassign'):
                project = values.get('project')
                role = values.get('role')
                if not isinstance(role, str) or not role.strip():
                    return Refused(rule='role', reason='A role is required')
                row = db.execute('SELECT id FROM projects WHERE id = ?', (project,)).fetchone()
                if not row and isinstance(project, str):
                    from t6.projects.registry import normalize_code
                    _, form = normalize_code(project)
                    row = db.execute("SELECT id FROM projects WHERE code_form = ? AND rotation = 'in'", (form,)).fetchone()
                if not row:
                    return Refused(rule='project', reason='Project not found')
                project_id = row[0]
                assigned = db.execute('SELECT 1 FROM project_person_roles WHERE project_id = ? AND person_id = ? AND role = ?', (project_id, person_id, role.strip())).fetchone() is not None
                relation_snapshot = json.dumps([project_id, assigned])
                if nonce is not None:
                    observed = db.execute('SELECT state FROM jo_state_previews WHERE nonce = ?', (nonce,)).fetchone()
                    if not observed or observed[0] != relation_snapshot:
                        return Refused(rule='project_changed', reason='Project role changed since preview; preview again')
            if verb == 'shift':
                start, end = values.get('start', ''), values.get('end', '')
                try:
                    if not all(isinstance(v, str) and re.fullmatch(r'\d{2}:\d{2}', v) for v in (start, end)):
                        raise ValueError
                    time.fromisoformat(start)
                    time.fromisoformat(end)
                    if values.get('pattern') not in ('day', 'night'):
                        raise ValueError
                except ValueError:
                    return Refused(rule='shift', reason='Use day or night with valid HH:MM times')
            if verb in ('grant', 'revoke') and values.get('permission') == vfxprep_grant.PERMISSION:
                if not db.execute('SELECT 1 FROM packages WHERE id = ?', (values.get('package'),)).fetchone():
                    return Refused(rule='package', reason='A Package is required, and it must exist')
                if verb == 'grant':
                    try:
                        vfxprep_grant.parse_until(values.get('until'), self.registry._clock())
                    except ValueError as error:
                        return Refused(rule='until', reason=str(error))
                elif values.get('until') is not None:
                    return Refused(rule='until', reason='A revoke takes no end time')
                if verb == 'revoke' and not vfxprep_grant.is_live(db, str(person_id), str(values['package']), self.registry._clock()):
                    return Refused(rule='no_grant', reason='No live grant to revoke')
            elif verb in ('grant', 'revoke') and values.get('permission') not in PERMISSIONS:
                return Refused(rule='permission', reason='Unknown permission')
            elif verb in ('grant', 'revoke') and (values.get('package') is not None or values.get('until') is not None):
                return Refused(rule='input', reason='Only vfxprep_write takes a Package and an end time')
            if verb == 'classify' and values.get('kind') not in PERSON_KINDS:
                return Refused(rule='input', reason='A valid kind is required')
            if verb == 'master-brief':
                if not isinstance(values.get('master_brief'), bool):
                    return Refused(rule='input', reason='Say true or false for master_brief')
                if values['master_brief'] and not target[0]:
                    return Refused(rule='person', reason='Only an active Person can get the Master brief')
            if verb == 'rebind':
                page = normalize_page_id(values.get('page_id', ''))
                if not page:
                    return Refused(rule='input', reason='A page ID is required')
                bound = db.execute("SELECT project_id FROM bindings WHERE system = 'notion' AND page_id = ?", (page,)).fetchone()
                if bound and bound[0] != person_id:
                    return Refused(rule='binding', reason=f'Page is already bound to {bound[0]}')
            telegram = values.get('telegram_id')
            if telegram is not None and (verb == 'add' and values.get('active', True) or verb == 'set-telegram' and target[0]):
                holder = db.execute('SELECT id FROM persons WHERE active = 1 AND telegram_id = ? AND id != ?', (telegram, person_id or '')).fetchone()
                if holder:
                    return Refused(rule='telegram_id', reason=f'Telegram ID is held by {holder[0]}')
            if verb == 'set-google':
                email, remove = values.get('email'), values.get('remove', False)
                if (email is None) != bool(remove):
                    return Refused(rule='input', reason='Give an address, or say remove, not both')
                if email is not None:
                    email = email.strip().lower()
                    if len(email) > 254 or not EMAIL.fullmatch(email):
                        return Refused(rule='email', reason='Not an email address')
                    if not target[0]:
                        return Refused(rule='person', reason='Only an active Person can sign in')
                    holder = db.execute('SELECT person_id FROM person_google WHERE email = ? AND person_id != ?', (email, person_id)).fetchone()
                    if holder:
                        return Refused(rule='google_email', reason=f'The address is held by {holder[0]}')
                held = db.execute('SELECT email FROM person_google WHERE person_id = ?', (person_id,)).fetchone()
            plan = {'action': verb, **values, 'idempotency_key': key}
            if verb == 'set-google':
                plan = {'action': verb, 'person_id': person_id, 'previous_email': held[0] if held else None, 'email': email, 'idempotency_key': key}
            if nonce is None:
                preview = self.tokens.create(f'person {verb}', actor, inputs, plan)
                if verb in ('assign', 'unassign'):
                    preview_nonce = self.tokens.verify(preview.token, f'person {verb}', actor, inputs)
                    assert isinstance(preview_nonce, str)
                    db.execute('INSERT INTO jo_state_previews VALUES (?, ?)', (preview_nonce, relation_snapshot))
                return preview
            now = self.registry._clock()
            history: dict[str, Any] | None = values  # None: nothing changed
            if verb == 'set-google':
                before, history = None, None
                if plan['previous_email'] != email:
                    # A new row has no account ID: the next sign-in stores it again.
                    db.execute('DELETE FROM person_google WHERE person_id = ?', (person_id,))
                    db.execute('DELETE FROM crm_sessions WHERE person_id = ?', (person_id,))
                    if email is not None:
                        db.execute('INSERT INTO person_google (person_id, email) VALUES (?, ?)', (person_id, email))
                    history = {'changed': 'Google sign-in address'}  # that it changed, never what it is
            elif verb == 'add':
                person_id = str(T6Id.mint(EntityKind.PERSON))
                db.execute('INSERT INTO persons VALUES (?, ?, ?, ?, ?, ?, ?)', (person_id, values['kind'], json.dumps(values.get('departments', [])), json.dumps(values.get('roles', [])), telegram, int(values.get('master_brief', False)), int(values.get('active', True))))
                db.execute("INSERT INTO bindings (system, page_id, project_id, bound_at, active) VALUES ('notion', ?, ?, ?, 1)", (page, person_id, now))
                before = None
            elif verb in ('assign', 'unassign'):
                role = values['role'].strip()
                held = db.execute('SELECT 1 FROM project_person_roles WHERE project_id = ? AND person_id = ? AND role = ?', (project_id, person_id, role)).fetchone() is not None
                before = {'person_id': person_id, 'role': role, 'assigned': held}
                if verb == 'assign':
                    db.execute('INSERT OR IGNORE INTO project_person_roles VALUES (?, ?, ?)', (project_id, person_id, role))
                else:
                    db.execute('DELETE FROM project_person_roles WHERE project_id = ? AND person_id = ? AND role = ?', (project_id, person_id, role))
                if held != (verb == 'assign'):
                    _audit(db, project_id, 'person_' + verb, actor, now, before, {'person_id': person_id, 'role': role, 'assigned': verb == 'assign'})
            elif verb == 'rebind':
                current = db.execute("SELECT page_id FROM bindings WHERE system = 'notion' AND project_id = ? AND active = 1", (person_id,)).fetchone()
                before = {'page_id': current[0] if current else None}
                db.execute("UPDATE bindings SET active = 0 WHERE system = 'notion' AND project_id = ?", (person_id,))
                db.execute("INSERT INTO bindings (system, page_id, project_id, bound_at, active) VALUES ('notion', ?, ?, ?, 1) ON CONFLICT(system, page_id) DO UPDATE SET active = 1", (page, person_id, now))
                enqueue_sharing(self.registry, db, str(person_id), verb, key, now)  # the Person's Google email comes from the bound page
            elif verb == 'shift':
                current = db.execute('SELECT pattern, start, end FROM person_shifts WHERE person_id = ?', (person_id,)).fetchone()
                before = dict(zip(('pattern', 'start', 'end'), current)) if current else None
                db.execute('INSERT INTO person_shifts VALUES (?, ?, ?, ?) ON CONFLICT(person_id) DO UPDATE SET pattern=excluded.pattern, start=excluded.start, end=excluded.end', (person_id, values['pattern'], values['start'], values['end']))
            elif verb == 'classify':
                before = {'kind': db.execute('SELECT kind FROM persons WHERE id = ?', (person_id,)).fetchone()[0]}
                db.execute('UPDATE persons SET kind = ? WHERE id = ?', (values['kind'], person_id))
                enqueue_sharing(self.registry, db, str(person_id), verb, key, now)  # only active staff may hold calendar edit
            elif verb == 'master-brief':
                before = {'master_brief': bool(db.execute('SELECT master_brief FROM persons WHERE id = ?', (person_id,)).fetchone()[0])}
                db.execute('UPDATE persons SET master_brief = ? WHERE id = ?', (int(values['master_brief']), person_id))
            elif verb in ('grant', 'revoke') and values['permission'] == vfxprep_grant.PERMISSION:
                before = {'permission': vfxprep_grant.PERMISSION, 'package': values['package']}
                if verb == 'grant':
                    vfxprep_grant.grant(db, str(person_id), str(values['package']), vfxprep_grant.parse_until(values['until'], now), actor, now)
                else:
                    vfxprep_grant.revoke(db, str(person_id), str(values['package']), actor, now)
            elif verb in ('grant', 'revoke'):
                permission = values['permission']
                held = db.execute('SELECT 1 FROM person_permissions WHERE person_id = ? AND permission = ?', (person_id, permission)).fetchone() is not None
                before = {'permission': permission, 'held': held}
                if verb == 'grant':
                    db.execute('INSERT OR IGNORE INTO person_permissions VALUES (?, ?)', (person_id, permission))
                else:
                    db.execute('DELETE FROM person_permissions WHERE person_id = ? AND permission = ?', (person_id, permission))
                if permission == BOOKINGS:
                    enqueue_sharing(self.registry, db, str(person_id), verb, key, now)
            else:
                before = {'telegram_id': db.execute('SELECT telegram_id FROM persons WHERE id = ?', (person_id,)).fetchone()[0]}
                db.execute('UPDATE persons SET telegram_id = ? WHERE id = ?', (telegram, person_id))
            result = {**plan, 'person_id': person_id}
            assert isinstance(person_id, str)
            if history is not None:
                _audit(db, person_id, 'person_' + verb.replace('-', '_'), actor, now, before, history)
            db.execute('INSERT INTO used_preview_tokens VALUES (?)', (nonce,))
            db.execute('INSERT INTO verb_requests VALUES (?, ?, ?)', (key, fingerprint, json.dumps(result)))
            return Done(result=result)
