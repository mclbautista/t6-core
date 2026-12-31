"""`crm.ask`: open the card of questions for a new or moved Lead, or close it when the move is taken back (#985)."""
from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any

from t6.domain.events import JobKind, JsonValue
from t6.domain.studio_time import MANILA
from t6.integrations.notion.generated import ProjectsRow
from t6.integrations.notion.reads import ProjectReader
from t6.integrations.notion.source import NotionSource
from t6.persons.person import People
from t6.preview import PreviewTokens
from t6.projects.registry.sqlite import SqliteProjectRegistry
from t6.studios import ask_reads, asks
from t6.studios.cards import Card, CrmCards
from t6.studios.config import CardSettings, card_settings
from t6.studios.fields import CrmFields, Facts
from t6.apps.worker.client import WorkerJob
from t6.apps.worker.crm_cards import CrmCardDelivery
from t6.apps.worker.runner import Handler, Refused

_NEEDED = ('T6_NOTION_TOKEN', 'T6_NOTION_PROJECTS_DATA_SOURCE', 'T6_NOTION_CONTACTS_DATA_SOURCE', 'T6_CRM_DEFAULT_OWNER_PERSON_ID')


class CrmAsks:
    def __init__(self, registry: SqliteProjectRegistry, delivery: CrmCardDelivery, environ: Mapping[str, str],
                 notion: NotionSource | None = None) -> None:
        self.registry, self.delivery, self.environ, self._notion = registry, delivery, environ, notion
        self.people = People(registry, PreviewTokens('crm-ask'))
        self.cards = CrmCards(registry)

    def handlers(self) -> dict[str, Handler]:
        return {JobKind.CRM_ASK.value: self.ask}

    def ask(self, job: WorkerJob) -> JsonValue:
        settings = card_settings(self.environ)
        if not settings.on:
            return {'skipped': 'CRM cards are off'}
        ask = asks.get(self.registry, int(str(job.payload['ask'])))
        if ask is None:
            return {'skipped': 'no such question'}
        key = f'crm-ask:{ask.ask_id}'
        card = self.cards.by_command(key)
        if ask.closed:
            if card is None:
                return {'skipped': 'the move was taken back'}
            card = self._close(card)
        elif card is None:
            missing = [name for name in _NEEDED if not self.environ.get(name)]
            if missing:
                raise Refused(f'CRM questions need {", ".join(missing)}')
            made = self._open(ask, settings, self._notion or self._connect())
            if made is None:
                return {'skipped': 'nothing to ask'}
            card = self.cards.create(key, *made)
        return self.delivery.send(card.token)

    def _close(self, card: Card) -> Card:
        """Close the card. The server may change it meanwhile, so the latest view is closed, until one is."""
        while not card.state.get('closed'):
            state = dict(card.state)
            if 'pending' in state:
                state = asks.settle(state, CrmFields(self._notion or self._connect(), self.registry))
            self.cards.show(card, *asks.render({**state, 'closed': True}), card.tap_key or '', 'pending')
            latest = self.cards.get(card.token)
            assert latest is not None
            card = latest
        return card

    def _open(self, ask: asks.Ask, settings: CardSettings, notion: NotionSource) -> tuple[str, int, dict[str, Any], str, list[list[tuple[str, str]]]] | None:
        """The recipient, chat, state, text and buttons of a new card; None when every field is filled or the page is gone."""
        project = self.registry.get(ask.project_id)
        if project is None or project.notion_page is None:
            return None
        facts = CrmFields(notion, self.registry).read(ask.project_id)
        questions = [q for q in asks.QUESTIONS[ask.moment] if _unfilled(q, facts) and (q != 'eps' or asks.is_series(facts.project_type.name if facts.project_type else None))]
        if not questions:
            return None
        person, telegram = self._recipient(ask, facts, settings)
        # Read by its ID: a page just made may not be in a query of the data source yet.
        name = ProjectsRow.from_page(notion.retrieve_page(project.notion_page)).name
        projects_source = self.environ['T6_NOTION_PROJECTS_DATA_SOURCE']
        projects = ProjectReader(notion, projects_source).list() if 'lead_owner' in questions else ()
        state: dict[str, Any] = {'card': asks.CARD, 'project': ask.project_id, 'name': name or '(untitled)', 'moment': ask.moment,
                                 'from': ask.action_id, 'questions': questions, 'at': 0}
        if 'lead_owner' in questions:
            names = ask_reads.staff(self.people, notion, self.environ['T6_NOTION_CONTACTS_DATA_SOURCE'])
            today = datetime.fromtimestamp(self.registry._clock(), MANILA).date()
            state['owners'] = ask_reads.owners(self.people, names, projects, today)
        if 'project_type' in questions:
            state['types'] = ask_reads.project_types(notion, projects_source, ProjectReader(notion, projects_source).type_ids())
        return person, telegram, *asks.render(state)

    def _connect(self) -> NotionSource:
        from t6.integrations.notion import NotionClient

        token = self.environ['T6_NOTION_TOKEN']
        self._notion = NotionSource(lambda: NotionClient(token))
        return self._notion

    def _telegram(self, person_id: str) -> int | None:
        """The chat of an active staff Person who can be messaged."""
        person = self.people.get(person_id)
        if person is None or self.people.authorize(person_id, 'staff') or not person['telegram_id'] or int(person['telegram_id']) <= 0:
            return None
        return int(person['telegram_id'])

    def _recipient(self, ask: asks.Ask, facts: Facts, settings: CardSettings) -> tuple[str, int]:
        """New Lead: the default owner. A move: who made it, or the Lead Owner when made in Notion, else the default owner.

        During the trial only the trial Person, and people in a role that has left it, are messaged.
        """
        owners = [person for contact in facts.lead_owner if (person := self.registry.bound_entity('notion', contact)) is not None]
        candidates = [] if ask.moment == asks.NEW else [ask.actor] if ask.actor else owners
        default = self.environ['T6_CRM_DEFAULT_OWNER_PERSON_ID']
        who = next((person for person in candidates if self._telegram(person) is not None), default)
        trial = settings.trial_person
        if trial is not None and who != trial:
            live = ('lead_owner' in settings.live_roles and who in owners) or (
                'post_producer' in settings.live_roles and self._telegram(who) in settings.roles.post_producer)
            if not live:
                who = trial
        telegram = self._telegram(who)
        if telegram is None:
            raise Refused('CRM questions not sent: the default owner must be an active staff Person with a Telegram ID')
        return who, telegram


def _unfilled(question: str, facts: Facts) -> bool:
    value = getattr(facts, question)
    return value is None or value == () or value == ''
