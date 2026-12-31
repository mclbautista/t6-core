"""Daily 10:00 Manila CRM DM: each Lead Owner's cold Leads, in one message through the worker gateway (#714).

Follows `t6.drives.reminder`. The wording is composed here, HTML-escaped. Only T6 Persons are messaged, never a client.
`digest` returns the items per recipient, so later items (quote and billing reminders, snooze rerouting) join the same
DM by adding items or changing the recipient before `compose` runs.

With the CRM cards on (#987) the daily DM stops, and on Mondays each Person gets at most five quiet Leads and one button.
"""
from __future__ import annotations

import html
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, time as daytime, timedelta
from typing import Any

from t6.concerns.concern import ConcernStore
from t6.studios import quiet
from t6.studios.cards import CrmCards
from t6.studios.config import CardSettings, CrmRoles
from t6.studios.entries import BILLING, database_log
from t6.studios.log import CrmLog, StageChange, due_reminders
from t6.studios.snooze import Snoozes
from t6.domain import CrmStage, Project
from t6.domain.events import JsonValue
from t6.domain.project_rules import crm_stage, is_lead, status_key
from t6.domain.studio_time import MANILA
from t6.persons.person import People
from t6.projects.registry.sqlite import latest_stages
from t6.apps.worker import WorkerJob
from t6.apps.worker.gateway import GatewayClient, GatewayRejected
from t6.apps.worker.internal_queue import InternalJobQueue
from t6.apps.worker.runner import Refused

KIND = 'crm.reminder'
HOUR = 10
COLD_DAYS = {CrmStage.LEADS: 28, CrmStage.NEGOTIATIONS: 7, CrmStage.PROPOSAL_MADE: 3, CrmStage.ONBOARDING: 2}
"""A Lead is cold once this many Manila days have passed since its last contact."""
QUIET_DAYS = {CrmStage.LEADS: 28, CrmStage.NEGOTIATIONS: 7, CrmStage.PROPOSAL_MADE: 3, CrmStage.ONBOARDING: 7}
"""A Lead is quiet once this many Manila days have passed since its last contact, on a CRM card and in the Monday message."""
HEADERS = {'cold': 'Cold Leads', 'reminders': 'Reminders'}
"""The DM's sections, in order. Each Item names its section."""
CONCERNS_SHOWN = 3
BUTTON_ROWS = 45
"""Telegram refuses a message with more than 100 buttons; each reminder has two."""
TEXT_LIMIT = 4096
"""The gateway refuses a longer text."""
TELEGRAM_PREFIX = 'tg:'
"""A role holder who is no Person is addressed as `tg:<Telegram ID>`."""


@dataclass(frozen=True)
class LeadFacts:
    project_id: str
    name: str
    stage: CrmStage
    owner_ids: tuple[str, ...]  # Person IDs; empty when the Lead Owner is blank or maps to no Person
    has_lead_contact: bool  # a Delegate Producer, Line Producer or Prod Coor/Supe is set
    has_studio: bool
    listed: bool = True  # False for a blank, Malayo Pa or Lost Status, which the Monday message leaves out


@dataclass(frozen=True)
class Item:
    section: str
    lines: tuple[str, ...]
    buttons: tuple[tuple[str, str], ...] = ()  # one row of (text, payload) under the message
    billing: bool = False
    role: str = 'lead_owner'  # the live role its recipient gets a quiet Lead by
    lead: quiet.Candidate | None = None  # the quiet Lead of the Monday message


Digest = dict[str, list[Item]]
"""Person ID to the items that person gets today."""


def project_stages(registry: Any, projects: Sequence[Project]) -> Iterator[tuple[str, Project, CrmStage | None]]:
    """Each registered Project among `projects` with its ID and CRM stage: the newest stage history row, else the Notion Status."""
    with registry._transaction() as db:
        current = latest_stages(db)
    for project in projects:
        project_id = registry.bound_entity('notion', project.page_id)
        if project_id is not None:
            yield project_id, project, crm_stage(current[project_id][0] if project_id in current else None, project.status)


def read_leads(registry: Any, projects: Sequence[Project]) -> list[LeadFacts]:
    """The open CRM Leads among `projects`."""
    leads = []
    for project_id, project, stage in project_stages(registry, projects):
        if stage is None or not is_lead(stage):
            continue
        owners = (registry.bound_entity('notion', page) for page in project.lead_owner_ids)
        leads.append(LeadFacts(project_id, project.name or '(untitled)', stage, tuple(o for o in owners if o is not None),
                               bool(project.delegate_producer_ids or project.line_producer_ids or project.prod_coor_supe_ids),
                               bool(project.studio_id), status_key(project.status) not in {'', 'malayo pa', 'lost'}))
    return leads


def stage_changes(registry: Any) -> StageChange:
    """Each Project's last stage change as a Manila day; a Project with none counts from its registration.

    A move taken back, by Undo or because Notion's Status was kept, is no change (#982).
    """
    with registry._transaction() as db:
        changed = {str(row[0]): float(row[1]) for row in db.execute(
            f'SELECT project_id, MAX(at) FROM project_stage_history WHERE {quiet.STAGE_CHANGES} GROUP BY project_id')}
        registered = {str(row[0]): float(row[1]) for row in db.execute('SELECT id, created_at FROM projects WHERE created_at IS NOT NULL')}

    def last(project_id: str) -> date | None:
        moment = changed.get(project_id, registered.get(project_id))
        return None if moment is None else datetime.fromtimestamp(moment, MANILA).date()
    return last


class CrmReminder:
    def __init__(self, people: People, queue: InternalJobQueue, gateway: GatewayClient, default_owner: str,
                 leads: Callable[[], Sequence[LeadFacts]], name_of: Callable[[str], str | None], *,
                 roles: CrmRoles = CrmRoles(), project_name: Callable[[str], str | None] = lambda _: None,
                 trial_person: str | None = None, cards: CardSettings = CardSettings(), clock: Callable[[], float] = time.time) -> None:
        self.people, self.queue, self.gateway, self.default_owner = people, queue, gateway, default_owner
        self.trial_person = trial_person  # while set, this Person gets every item and nobody else gets a DM
        self.leads, self.name_of, self.clock = leads, name_of, clock
        self.roles, self.project_name = roles, project_name
        self.cards = cards
        self.registry = people.registry
        self.concerns = ConcernStore(self.registry, people.tokens)

    def schedule(self, on: date | None = None) -> None:
        day = on or datetime.fromtimestamp(self.clock(), MANILA).date()
        morning = datetime.combine(day, daytime(HOUR), MANILA)
        self.queue.submit('main', KIND, day.isoformat(), run_at=morning.timestamp())

    def _telegram(self, person_id: str) -> int | None:
        if person_id.startswith(TELEGRAM_PREFIX):
            return int(person_id[len(TELEGRAM_PREFIX):])
        person = self.people.get(person_id)
        if person is None or not person['active'] or not person['telegram_id'] or int(person['telegram_id']) <= 0:
            return None
        return int(person['telegram_id'])

    def digest(self, today: date) -> Digest:
        """Cold Leads by recipient. A blank owner, or one who cannot be messaged, is the default owner."""
        leads = self.leads()
        log = database_log(self.registry)
        last_change = stage_changes(self.registry)
        digest: Digest = {}
        for lead in leads:
            last = log.last_contact(lead.project_id, last_change)
            if last is None or (today - last).days < COLD_DAYS[lead.stage]:
                continue
            owners = [o for o in lead.owner_ids if self._telegram(o) is not None] or [self.default_owner]
            item = Item('cold', self._lines(lead, (today - last).days))
            for owner in dict.fromkeys(owners):
                digest.setdefault(owner, []).append(item)
        self._add_reminders(digest, log, today, {lead.project_id: lead.name for lead in leads})
        return self._trial(self._rerouted(digest, today))

    def _rerouted(self, digest: Digest, today: date) -> Digest:
        """Move a snoozed person's items to the Post Producers who are not snoozed, else to the default owner.

        The default owner keeps the items when nobody else can take them, even if snoozed; a snooze never drops an item.
        A billing item stays with the snoozed person when the default owner may not see billing.
        """
        snoozed = Snoozes(self.registry).active(today)
        if not any(person in snoozed for person in digest):
            return digest
        producers = [who for who in dict.fromkeys(self._recipient(t) for t in sorted(self.roles.post_producer)) if who not in snoozed]
        rerouted: Digest = {person: items for person, items in digest.items() if person not in snoozed}
        covering: dict[tuple[str, int], tuple[Item, list[str]]] = {}
        for person, items in digest.items():
            if person not in snoozed:
                continue
            note = f'{self.name_of(person) or "a colleague"} (snoozed until {snoozed[person].isoformat()})'
            for item in items:
                fallback = person if item.billing and not self._sees_billing(self.default_owner) else self.default_owner
                for target in [p for p in producers if p != person] or [fallback]:
                    if target == person or not any(item is held for held in digest.get(target, ())):
                        covering.setdefault((target, id(item)), (item, []))[1].append(note)
        for (target, _), (item, notes) in covering.items():
            role = 'post_producer' if target in producers else item.role
            rerouted.setdefault(target, []).append(replace(item, lines=(*item.lines, f'  Covering for {", ".join(notes)}'), role=role))
        return rerouted

    def _trial(self, digest: Digest) -> Digest:
        """In a trial run, one copy of every item goes to the trial Person, each saying who would have got it."""
        if self.trial_person is None:
            return digest
        found: dict[int, tuple[Item, list[str]]] = {}
        for person, items in digest.items():
            for item in items:
                found.setdefault(id(item), (item, []))[1].append(self.name_of(person) or person)
        return {self.trial_person: [Item(item.section, (*item.lines, f'  Trial run, for: {", ".join(names)}'), item.buttons, item.billing)
                                    for item, names in found.values()]} if found else {}

    def quiet_digest(self, today: date) -> Digest:
        """Quiet Leads by recipient: the Lead Owner, else the default owner, with the snooze cover and the trial."""
        log = database_log(self.registry)
        last_change = stage_changes(self.registry)
        hidden = quiet.deferred(self.registry, today)
        digest: Digest = {}
        for lead in self.leads():
            if not lead.listed or lead.project_id in hidden:
                continue
            last = log.last_contact(lead.project_id, last_change)
            days = None if last is None else (today - last).days
            if days is not None and days < QUIET_DAYS[lead.stage]:
                continue
            since = 'no contact recorded' if days is None else f'{days} day{"" if days == 1 else "s"}'
            item = Item('quiet', (f'· {lead.name[:200]}, {since}',), lead=quiet.Candidate(lead.project_id, lead.stage, days, lead.name))
            for owner in dict.fromkeys([o for o in lead.owner_ids if self._telegram(o) is not None] or [self.default_owner]):
                digest.setdefault(owner, []).append(item)
        return self._quiet_trial(self._rerouted(digest, today))

    def _quiet_trial(self, digest: Digest) -> Digest:
        """In a trial run, a Person in a live role gets their own; the rest goes to the trial Person, saying whose it is."""
        if self.trial_person is None:
            return digest
        kept: Digest = {}
        held: dict[str, tuple[Item, list[str]]] = {}
        for person, items in digest.items():
            for item in items:
                if item.role in self.cards.live_roles:
                    kept.setdefault(person, []).append(item)
                else:
                    assert item.lead is not None
                    held.setdefault(item.lead.project_id, (item, []))[1].append(self.name_of(person) or person)
        own = {item.lead.project_id for item in kept.get(self.trial_person, ()) if item.lead is not None}
        for project_id, (item, names) in held.items():
            if project_id not in own:
                kept.setdefault(self.trial_person, []).append(replace(item, lines=(*item.lines, f'  Trial run, for: {", ".join(names)}')))
        return kept

    def _send_quiet(self, person_id: str, telegram: int, items: Sequence[Item], today: date) -> None:
        """One person's Monday message, a CRM card with one button. Its Leads count as shown once the gateway has it.

        The card is made once for a person and day, so a retry sends the same message and an accepted one is not sent again.
        """
        key = f'crm-dm:{person_id}:{today.isoformat()}'
        cards = CrmCards(self.registry)
        card = cards.by_command(key)
        if card is None:
            by_id = {item.lead.project_id: item for item in items if item.lead is not None}
            chosen = quiet.choose([item.lead for item in items if item.lead is not None], quiet.last_shown(self.registry, person_id))
            picked = [by_id[lead.project_id] for lead in chosen]
            name = self.name_of(person_id)
            lines = [f'Hi {name},' if name else 'Hi,', 'Quiet Leads', *(line for item in picked for line in item.lines)]
            if len(by_id) > len(picked):
                lines.append(f'and {len(by_id) - len(picked)} more, in the coming weeks')
            state = {'card': quiet.MESSAGE, 'ids': [lead.project_id for lead in chosen],
                     'notes': {lead.project_id: list(item.lines[1:]) for lead, item in zip(chosen, picked)},
                     'roles': sorted({item.role for item in picked})}
            # A tap is taken only from a Person, so a `tg:` role holder gets the text alone.
            buttons = [] if person_id.startswith(TELEGRAM_PREFIX) else [[('Quiet Leads', 'q')]]
            card = cards.create(key, person_id, telegram, state, html.escape('\n'.join(lines), quote=False), buttons)
        if card.message_ref is not None:
            return
        ref = self.gateway.notify(telegram, card.text, card.buttons, key)
        quiet.accepted(self.registry, card.token, ref, person_id, card.state['ids'])

    def _weekly(self, today: date) -> JsonValue:
        if today.weekday() != 0:
            return {'recipients': 0, 'items': 0}
        digest = self.quiet_digest(today)
        skipped: list[str] = []
        refused: GatewayRejected | None = None
        for person_id, items in digest.items():
            telegram = self._telegram(person_id)
            if telegram is None:
                skipped.append(person_id)
                continue
            try:
                self._send_quiet(person_id, telegram, items, today)
            except GatewayRejected as error:
                refused = error  # the others still get theirs; a retry sends only what was not accepted
        if refused is not None:
            raise refused
        if skipped:
            raise Refused(f'CRM DM not sent to {", ".join(skipped)}: each recipient must be an active Person with a Telegram ID')
        return {'recipients': len(digest), 'items': sum(min(len(items), quiet.MOST) for items in digest.values())}

    def _sees_billing(self, person: str) -> bool:
        return person in map(self._recipient, self.roles.billing) or self.people.authorize(person, 'pipeline') is None

    def _recipient(self, telegram: int) -> str:
        """The active Person holding this Telegram ID, so one DM covers all their items; else `tg:<id>`."""
        return self.people.by_telegram(telegram) or f'{TELEGRAM_PREFIX}{telegram}'

    def _add_reminders(self, digest: Digest, log: CrmLog, today: date, names: dict[str, str]) -> None:
        """Due quote rows go to the Post Producer, billing rows to the Post Producer, Accountant and Finance Head."""
        for row in sorted(due_reminders(log, today), key=lambda r: (r.remind_on or today, r.project_id)):
            if row.project_id not in names:  # no longer a Lead: read its name, else show its ID
                names[row.project_id] = self.project_name(row.project_id) or row.project_id
            holders = self.roles.quote if row.kind == 'quote' else self.roles.billing
            line = f'{row.kind.title()} due {row.remind_on}: {names[row.project_id]}, {row.note or "no note"}'
            label = f'{row.kind} {names[row.project_id]}'
            item = Item('reminders', (f'{line} {row.link}' if row.link else line,),
                        ((f'Done: {label}'[:60], f'crm-done:{row.entry_id}:{row.revision}'), (f'Undo: {label}'[:60], f'crm-undo:{row.entry_id}:{row.revision}')), row.kind == BILLING)
            for recipient in dict.fromkeys(self._recipient(t) for t in sorted(holders)):
                digest.setdefault(recipient, []).append(item)

    def _lines(self, lead: LeadFacts, days: int) -> tuple[str, ...]:
        lines = [f'{lead.name} — {lead.stage.value}, {days} days since last contact']
        concerns = self.concerns.open_concerns(lead.project_id)
        lines.extend(f'  Concern: {concern["text"]}' for concern in concerns[:CONCERNS_SHOWN])
        if len(concerns) > CONCERNS_SHOWN:
            lines.append(f'  and {len(concerns) - CONCERNS_SHOWN} more open Concerns')
        missing = [label for label, present in (('Lead contact', lead.has_lead_contact), ('Studio', lead.has_studio)) if not present]
        if missing:
            lines.append(f'  Missing: {", ".join(missing)}')
        return tuple(lines)

    def compose(self, person_id: str, items: Sequence[Item]) -> str:
        name = self.name_of(person_id)
        lines = [f'Hi {name},' if name else 'Hi,']
        for section, header in HEADERS.items():
            chosen = [item for item in items if item.section == section]
            if chosen:
                lines.append(header)
                lines.extend(line for item in chosen for line in item.lines)
        return html.escape('\n'.join(lines), quote=False)

    def _messages(self, person_id: str, items: Sequence[Item]) -> list[list[Item]]:
        """The items in DM order, in as few messages as fit Telegram's limit. An item is never split."""
        ordered = [item for section in HEADERS for item in items if item.section == section]
        messages: list[list[Item]] = []
        for item in ordered:
            if messages and len(self.compose(person_id, [*messages[-1], item]).encode('utf-16-le')) // 2 <= TEXT_LIMIT:
                messages[-1].append(item)
            else:
                messages.append([item])
        return messages

    def handle(self, job: WorkerJob) -> JsonValue:
        today = datetime.fromtimestamp(self.clock(), MANILA).date()
        self.schedule(today + timedelta(days=1))
        if job.dedupe_key != today.isoformat():
            self.schedule(today)
            return {'skipped': 'obsolete date'}
        if self.cards.on:
            return self._weekly(today)
        digest = self.digest(today)
        skipped = []
        for person_id, items in digest.items():
            telegram = self._telegram(person_id)
            if telegram is None:
                skipped.append(person_id)  # the others still get theirs; a retry keeps the same keys
                continue
            # A tap is taken only from a Person, so a `tg:` role holder gets the text alone.
            for part, batch in enumerate(self._messages(person_id, items), 1):
                buttons = [] if person_id.startswith(TELEGRAM_PREFIX) else [
                    [{'text': text, 'payload': payload} for text, payload in item.buttons] for item in batch if item.buttons][:BUTTON_ROWS]
                key = f'crm-dm:{person_id}:{today.isoformat()}' + (f':{part}' if part > 1 else '')
                self.gateway.notify(telegram, self.compose(person_id, batch), buttons, key)
        if skipped:
            raise Refused(f'CRM DM not sent to {", ".join(skipped)}: each recipient must be an active Person with a Telegram ID')
        return {'recipients': len(digest), 'items': sum(len(items) for items in digest.values())}
