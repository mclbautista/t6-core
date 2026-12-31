"""The fields of a Project that the CRM questions fill in (#984), read and written in Notion by ID. Nothing else in t6 writes them.

Each write of t6's own keeps, in the shared Undo record (`crm_actions`, kind `fields`), the values before and after of what it
changed. The record is made before the write is sent, so trying again with the same key keeps the first values before.
An old service option is read as its name and is never written (the Projects are converted in #995).
"""
from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from t6.domain import LeadType, LostReason, Service
from t6.integrations.notion import codec, named
from t6.integrations.notion.errors import NotionError
from t6.integrations.notion.generated import ProjectsRow
from t6.integrations.notion.model import OptionId
from t6.integrations.notion.schema import load_snapshot
from t6.integrations.notion.source import NotionSource, as_source
from t6.integrations.notion.sync import NotionClient
from t6.integrations.notion.writes import Ambiguous, Rejected, update_row
from t6.projects.registry.core import normalize_page_id
from t6.projects.registry.sqlite import SqliteProjectRegistry
from t6.studios.entries import CHANGED, NOT_YOURS, EntryRefused, Request

_SERVICES = 'main_t6_services'
ANSWER_CHANGED = 'Changed in Notion after this was first sent, so I did not save over it.'
_ATTRIBUTES = {name: name for name in ('lead_owner', 'lead_type', 'lost_reason', 'session_limits', 'eps', 'playdate', 'project_type')} \
    | {'services': _SERVICES}
"""The name of each field here to its `ProjectsRow` attribute."""
UNKNOWN_VALUE = 'Notion holds a value here that t6 does not know, so Undo could not put it back. Change it in Notion.'
Claim = Callable[[sqlite3.Connection], bool]
_LOCKS: dict[str, threading.Lock] = {}


def _in_turn(project_id: str) -> threading.Lock:
    """Held while a field of the Project is written or put back, so that a change asked for twice at once is sent to Notion once.

    Only the API server writes these fields, so a lock in its process is enough.
    """
    return _LOCKS.setdefault(project_id, threading.Lock())


@dataclass(frozen=True)
class Option:
    """A Project Type option. T6 keeps no names for these, so a write takes the ID."""

    id: str
    name: str


@dataclass(frozen=True)
class Facts:
    """What Notion holds now. A value T6 does not know, such as an old service, is its plain name."""

    lead_type: LeadType | str | None
    lost_reason: LostReason | str | None
    session_limits: str | None
    services: tuple[Service | str, ...]
    eps: float | int | None
    playdate: date | None
    playdate_end: date | None
    project_type: Option | None
    lead_owner: tuple[str, ...] = ()
    """Contact page IDs."""

    def empty(self, name: str) -> bool:
        return getattr(self, name) in (None, (), '')


@dataclass(frozen=True)
class Saved:
    action_id: str
    before: dict[str, Any]
    after: dict[str, Any]


@dataclass(frozen=True)
class NotSaved:
    """Notion refused the write or did not answer. The caller says it is not saved and may try again with the same key."""

    reason: str


class CrmFields:
    def __init__(self, notion: NotionSource | NotionClient, registry: SqliteProjectRegistry) -> None:
        self.notion = as_source(notion)
        self.registry = registry
        self.snapshot = load_snapshot()

    def read(self, project_id: str) -> Facts:
        """Read live. Raises `NotionError` when Notion does not answer."""
        page = self.notion.retrieve_page(self._page(project_id), freshness='live')
        row = ProjectsRow.from_page(page)

        def chosen(attribute: str) -> Any:
            prop = ProjectsRow.raw_property(page, attribute) or {}
            return prop.get(str(prop.get('type')))

        def value(attribute: str, option: Any) -> Any:
            return named.from_option(self.snapshot, 'projects', attribute, option)

        project_type = chosen('project_type')
        playdate, end = codec.date_range(ProjectsRow.raw_property(page, 'playdate'))
        return Facts(
            lead_type=value('lead_type', chosen('lead_type')),
            lost_reason=value('lost_reason', chosen('lost_reason')),
            session_limits=row.session_limits,
            services=tuple(value(_SERVICES, option) for option in chosen(_SERVICES) or ()),
            eps=row.eps,
            playdate=playdate,
            playdate_end=end,
            project_type=Option(project_type['id'], project_type['name']) if project_type else None,
            lead_owner=row.lead_owner,
        )

    def write(self, project_id: str, changes: Mapping[str, Any], *, actor: str, key: str,
              keep_range: bool = False, claim: Claim | None = None) -> Saved | NotSaved:
        """Set the given fields; `None`, or nothing chosen, clears one. A key already saved writes nothing more.

        A later try of a write whose outcome is not known first reads Notion: what it asked for is saved already, the values
        before are sent again, and anything else is a newer edit, which is refused.
        With `keep_range`, a Playdate that has an end date in Notion is refused, on the same read that keeps the values before.
        A Lead Type or Lost Reason that t6 does not know is not written over, because Undo could not put it back.
        `claim` runs in the transaction that records a new write. When it gives False, nothing is recorded or sent.
        """
        with _in_turn(project_id):
            return self._write(project_id, changes, actor=actor, key=key, keep_range=keep_range, claim=claim)

    def _write(self, project_id: str, changes: Mapping[str, Any], *, actor: str, key: str, keep_range: bool,
               claim: Claim | None) -> Saved | NotSaved:
        values = self._to_write(changes)
        after = {name: _kept(value) for name, value in changes.items()}
        if 'services' in after:
            after['services'] = [str(service) for service in values[_SERVICES]]
            values[_SERVICES] = self._service_options(values[_SERVICES])
        page_id = self._page(project_id)
        asked = ('fields', actor, project_id, self._compared(after))

        def same_request(found: tuple[str, str, str, dict[str, Any], dict[str, Any]]) -> None:
            _, kind, by, _, kept = found
            if (kind, by, kept.get('project_id'), self._compared(kept.get('values') or {})) != asked:
                raise EntryRefused('idempotency_key', 'Idempotency key was used for a different request')

        record, first_try = self._record(key), False
        if record is not None:
            same_request(record)  # before anything that only a record of this kind holds
        unsure = record is not None and not record[4]['saved']
        if record is None or unsure:
            try:
                facts = self.read(project_id)
            except NotionError as error:
                return NotSaved(str(error))
            if keep_range and 'playdate' in changes and facts.playdate_end is not None:
                raise EntryRefused('input', 'The Playdate has an end date. Change it in Notion.')
        if record is None:
            for name, known in (('lead_type', LeadType), ('lost_reason', LostReason)):
                if name in changes and getattr(facts, name) is not None and not isinstance(getattr(facts, name), known):
                    raise EntryRefused('unknown_value', UNKNOWN_VALUE)
            before = {name: _kept(getattr(facts, name)) for name in changes}
            if 'playdate' in changes:
                before['playdate_end'] = _kept(facts.playdate_end)
            with self.registry._transaction() as db:
                if claim is not None and not claim(db):
                    raise EntryRefused('claimed', 'The card changed before the answer was recorded')
                first_try = db.execute("INSERT OR IGNORE INTO crm_actions (id, idempotency_key, kind, actor, at, before, after) "
                           "VALUES (?, ?, 'fields', ?, ?, ?, ?)",
                           ('act_' + uuid.uuid4().hex, key, actor, self.registry._clock(),
                            json.dumps({'project_id': project_id, 'values': before}),
                            json.dumps({'project_id': project_id, 'values': after, 'saved': False}))).rowcount == 1
            record = self._record(key)
            assert record is not None
            same_request(record)
        action_id, _, _, before_record, after_record = record
        saved = Saved(action_id, before_record['values'], after)
        if after_record['saved']:
            return saved
        if unsure:
            if self._holds(facts, after):
                self._keep_after(action_id, {**after_record, 'saved': True})
                return saved
            if not self._holds(facts, before_record['values']) or self._changed_since(action_id, project_id, set(after)):
                raise EntryRefused('changed', ANSWER_CHANGED)
        answer = update_row(self.notion, ProjectsRow, page_id, values)
        if isinstance(answer, (Rejected, Ambiguous)):
            if isinstance(answer, Rejected) and first_try:  # nothing was written, now or before
                with self.registry._transaction() as db:
                    db.execute('DELETE FROM crm_actions WHERE id = ?', (action_id,))
            return NotSaved(answer.message if isinstance(answer, Rejected) else answer.detail)
        self._keep_after(action_id, {**after_record, 'saved': True})
        return saved

    def capture(self, project_id: str, changes: Mapping[str, Any], *, actor: str, key: str, claim: Claim | None = None) -> Saved | NotSaved:
        """`write` for a fact that a person gave: a Playdate range in Notion is never written over, also not on a later try."""
        return self.write(project_id, changes, actor=actor, key=key, keep_range=True, claim=claim)

    def settle(self, key: str) -> str | None:
        """The change made under `key`, when it is in Notion; one whose answer was lost is marked saved. Writes nothing to Notion.

        None when there is no such change, Notion does not hold it, or Notion does not answer. Its values are then dropped from the
        record: a typed answer is kept only as the value it sets (ADR 0007).
        """
        record = self._record(key)
        if record is None:
            return None
        action_id, _, _, _, after_record = record
        if not after_record['values']:
            return None  # dropped before
        if not after_record['saved']:
            try:
                reached = self._holds(self.read(after_record['project_id']), after_record['values'])
            except (NotionError, EntryRefused):
                reached = False
            if not reached:
                with self.registry._transaction() as db:  # unless the API server saved it meanwhile
                    db.execute('UPDATE crm_actions SET after = ? WHERE id = ? AND after = ?',
                               (json.dumps({**after_record, 'values': {}}), action_id, json.dumps(after_record)))
                return None
            self._keep_after(action_id, {**after_record, 'saved': True})
        return action_id

    def undo(self, action_id: str, *, actor: str, request: Request) -> Saved | NotSaved:
        """Put back exactly the values a write changed. Only its maker can, and only while the Project still holds what it set.

        An attempt is recorded before it is sent: only then may a Project that already holds the values before count as undone.
        """
        with self.registry._transaction() as db:
            row = db.execute("SELECT after FROM crm_actions WHERE id = ? AND kind = 'fields'", (action_id,)).fetchone()
        with _in_turn('' if row is None else json.loads(row[0])['project_id']):
            return self._undo(action_id, actor=actor, request=request)

    def _undo(self, action_id: str, *, actor: str, request: Request) -> Saved | NotSaved:
        with self.registry._transaction() as db:
            previous = db.execute('SELECT fingerprint FROM verb_requests WHERE idempotency_key = ?', (request.key,)).fetchone()
            row = db.execute("SELECT actor, before, after, undone_at FROM crm_actions WHERE id = ? AND kind = 'fields'",
                             (action_id,)).fetchone()
            if previous is not None and previous[0] != request.fingerprint:
                raise EntryRefused('idempotency_key', 'Idempotency key was used for a different request')
            if row is None:
                raise EntryRefused('action', 'There is no such change to undo.')
            if row[0] != actor:
                raise EntryRefused('person', NOT_YOURS)
            # Kept before anything is sent, so that the key cannot take back another change meanwhile.
            db.execute('INSERT OR IGNORE INTO verb_requests VALUES (?, ?, ?)',
                       (request.key, request.fingerprint, json.dumps({'action': action_id})))
        before, record = json.loads(row[1])['values'], json.loads(row[2])
        project_id, after = record['project_id'], record['values']
        done = Saved(action_id, after, {name: before[name] for name in after})
        if row[3] is None and self._changed_since(action_id, project_id, set(after)):
            raise EntryRefused('changed', CHANGED)
        tried = record.get('undoing', False)
        if row[3] is None:
            try:
                facts = self.read(project_id)
            except NotionError as error:
                return NotSaved(str(error))
            ranged = 'playdate' in after and facts.playdate_end is not None
            # Already as it was: an earlier Undo reached Notion and its answer was lost.
            if not tried or ranged or not self._holds(facts, done.after):
                if ranged or not self._holds(facts, after):
                    raise EntryRefused('changed', CHANGED)
                values = self._to_write({name: _from_kept(name, before[name]) for name in after})
                if 'services' in after:
                    values[_SERVICES] = self._service_options(values[_SERVICES])
                self._keep_after(action_id, {**record, 'undoing': True})
                answer = update_row(self.notion, ProjectsRow, self._page(project_id), values)
                if isinstance(answer, (Rejected, Ambiguous)):
                    if isinstance(answer, Rejected) and not tried:  # nothing was written, now or before
                        self._keep_after(action_id, record)
                    return NotSaved(answer.message if isinstance(answer, Rejected) else answer.detail)
        with self.registry._transaction() as db:
            db.execute('UPDATE crm_actions SET undone_at = coalesce(undone_at, ?) WHERE id = ?', (self.registry._clock(), action_id))
        return done

    def _changed_since(self, action_id: str, project_id: str, names: set[str]) -> bool:
        """Whether a newer write of t6's own, not taken back, set one of these fields or may have: Notion can show the same value again."""
        with self.registry._transaction() as db:
            newer = [json.loads(after) for (after,) in db.execute(
                "SELECT after FROM crm_actions WHERE kind = 'fields' AND undone_at IS NULL "
                'AND rowid > (SELECT rowid FROM crm_actions WHERE id = ?)', (action_id,))]
        return any(r['project_id'] == project_id and names & set(r['values']) for r in newer)

    def _keep_after(self, action_id: str, record: Mapping[str, Any]) -> None:
        with self.registry._transaction() as db:
            db.execute('UPDATE crm_actions SET after = ? WHERE id = ?', (json.dumps(record), action_id))

    def is_fields(self, action_id: str) -> bool:
        with self.registry._transaction() as db:
            return db.execute("SELECT 1 FROM crm_actions WHERE id = ? AND kind = 'fields'", (action_id,)).fetchone() is not None

    def _service_options(self, services: Any) -> tuple[Any, ...]:
        return tuple(named.to_option(self.snapshot, 'projects', _SERVICES, s) for s in services)

    def _page(self, project_id: str) -> str:
        project = self.registry.get(project_id)
        page = None if project is None else project.notion_page
        if page is None:
            raise EntryRefused('project', 'Project not found')
        return page

    def _record(self, key: str) -> tuple[str, str, str, dict[str, Any], dict[str, Any]] | None:
        with self.registry._transaction() as db:
            row = db.execute('SELECT id, kind, actor, before, after FROM crm_actions WHERE idempotency_key = ?', (key,)).fetchone()
        return None if row is None else (row[0], row[1], row[2], json.loads(row[3]), json.loads(row[4]))

    def _contact_in_use(self, page_id: str) -> str:
        """The Contact page that the Person of this one has now. One that belongs to no Person is given back as it is."""
        page = normalize_page_id(page_id)
        with self.registry._transaction() as db:
            row = db.execute("SELECT now.page_id FROM bindings AS kept JOIN bindings AS now USING (system, project_id) "
                             "WHERE kept.system = 'notion' AND kept.page_id = ? AND now.active = 1", (page,)).fetchone()
        return page_id if row is None or row[0] == page else str(row[0])

    def _compared(self, values: Mapping[str, Any]) -> dict[str, Any]:
        """Kept values as two reads of them can be compared: Notion may write a page ID with or without hyphens, and a newer
        Contact page may have replaced one."""
        found = dict(values)
        if 'lead_owner' in found:
            found['lead_owner'] = sorted(normalize_page_id(self._contact_in_use(page)) for page in found['lead_owner'] or ())
        if 'services' in found:
            found['services'] = sorted(found['services'] or ())
        return found

    def _holds(self, facts: Facts, values: Mapping[str, Any]) -> bool:
        """Whether Notion holds `values`, as a record keeps them. A Playdate that t6 sets has no end date."""
        if 'playdate' in values:
            values = {'playdate_end': None, **values}
        return self._compared({name: _kept(getattr(facts, name)) for name in values}) == self._compared(values)

    def _to_write(self, changes: Mapping[str, Any]) -> dict[str, Any]:
        """`ProjectsRow` values for `changes`, with options by ID and the Lead Owner by the Contact page in use.

        Services stay as members, in the studio's order.
        """
        unknown = sorted(set(changes) - set(_ATTRIBUTES))
        if unknown or not changes:
            raise EntryRefused('input', f'Not a CRM field: {", ".join(unknown)}' if unknown else 'Nothing to write')
        values: dict[str, Any] = {}
        try:
            for name, value in changes.items():
                if name == 'services':
                    chosen = {Service(service) for service in value or ()}
                    value = tuple(service for service in Service if service in chosen)
                elif name in ('lead_type', 'lost_reason') and value is not None:
                    member = (LeadType if name == 'lead_type' else LostReason)(value)
                    value = named.to_option(self.snapshot, 'projects', name, member)
                elif name == 'project_type' and value is not None:
                    value = OptionId(value)
                elif name == 'lead_owner':
                    value = tuple(self._contact_in_use(page) for page in value or ())
                values[_ATTRIBUTES[name]] = value
        except ValueError as error:
            raise EntryRefused('input', str(error)) from error
        return values


def _from_kept(name: str, value: Any) -> Any:
    """What `write` takes for a value as the record holds it."""
    if name == 'playdate' and value is not None:
        return date.fromisoformat(value) if len(value) == 10 else datetime.fromisoformat(value)
    return value


def _kept(value: Any) -> Any:
    """A value as the record holds it: a named value by its label, a Project Type by its option ID."""
    if isinstance(value, Option):
        return value.id
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, (tuple, list)):
        return [str(item) for item in value]
    if isinstance(value, str):
        return str(value) or None
    return value
