"""`/leads` and the taps on a CRM card, pushed to `POST /tap` (#980). Core decides who may use them.

The API computes what a card shows; the main worker sends or edits it (`crm.deliver`).
"""
from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any

from t6.domain.events import JobKind
from t6.domain.studio_time import MANILA
from t6.projects.registry.sqlite import _audit
from t6.apps.server.app import Response
from t6.apps.server.queue import MAIN_QUEUE
from t6.studios.cards import Card, CrmCards, choices
from t6.studios.config import CardSettings
from t6.studios.leads import OpenLead, open_leads, view

if TYPE_CHECKING:
    from t6.apps.server.verbs import VerbAPI

NOT_AVAILABLE = "That command isn't available to you."


def _visible(api: VerbAPI, settings: CardSettings, person: str, telegram: int) -> list[OpenLead] | None:
    """The open Leads this Person may read with `/leads`, or None when the command is not theirs.

    The owner (`admin`) and Post Producers see all; a Lead Owner sees their own. During the trial a Person gets only what a
    role that has left the trial gives them, except the trial Person, who also keeps what is for the roles that have not.
    """
    sees_all = api.people.authorize(person, 'admin') is None or telegram in settings.roles.post_producer
    live: frozenset[str] = frozenset({'post_producer', 'lead_owner'})
    if settings.trial_person is not None:
        if person == settings.trial_person:
            sees_all = sees_all or not live <= settings.live_roles
        else:
            live &= settings.live_roles
            sees_all = telegram in settings.roles.post_producer and 'post_producer' in live
    if not sees_all and 'lead_owner' not in live:
        return None
    leads = _read_leads(api)
    if sees_all:
        return leads
    return [lead for lead in leads if person in lead.owner_ids] or None


def _read_leads(api: VerbAPI) -> list[OpenLead]:
    from t6.integrations.notion.reads import ContactReader, ProjectReader, StudioReader
    from t6.projects.registry.core import normalize_page_id

    notion, sources = api.notion_source, api.data_sources
    contacts = {normalize_page_id(c.page_id): c.name for c in ContactReader(notion, sources['contacts']).list()}
    studios = {normalize_page_id(page): name for page, name in StudioReader(notion, sources['studios']).titles().items()}
    today = datetime.fromtimestamp(api.people.registry._clock(), MANILA).date()
    return open_leads(api.people.registry, ProjectReader(notion, sources['projects']).list(), contacts, studios, today)


def _deliver(api: VerbAPI, token: str, version: int) -> None:
    assert api.tap_app is not None
    api.tap_app._inside.submit(MAIN_QUEUE, JobKind.CRM_DELIVER.value, f'crm.deliver:{token}:{version}', {'token': token})


def command(api: VerbAPI, settings: CardSettings, body: dict[str, Any], telegram: int, key: object) -> Response:
    """A pushed `/leads`, taken only from the person's own chat."""
    if not settings.on:
        return Response(200, {'outcome': 'ignored'})
    if body.get('chat') != telegram or not isinstance(key, str) or not key:
        return Response(200, {'outcome': 'rejected'})
    cards = CrmCards(api.people.registry)
    card = cards.by_command(key)
    if card is None:
        person = api.people.by_telegram(telegram)
        leads = None if person is None else _visible(api, settings, person, telegram)
        if person is None or leads is None:
            return api._refused_command(telegram, None, key, NOT_AVAILABLE)
        shown = view(leads, {}, 'm')
        assert shown is not None
        card = cards.create(key, person, telegram, *shown)
    _deliver(api, card.token, card.version)
    return Response(200, {'outcome': 'opened'})


def tap(api: VerbAPI, settings: CardSettings, body: dict[str, Any], telegram: int, key: object) -> Response:
    """A button of a CRM card. It counts only from the Person the card was sent to, in that chat."""
    if not settings.on:
        return Response(200, {'outcome': 'ignored'})
    registry = api.people.registry
    cards = CrmCards(registry)
    data = str(body.get('data'))
    parsed = choices(data)
    card: Card | None = cards.get(parsed[0]) if parsed else None
    person = api.people.by_telegram(telegram)

    def rejected() -> Response:
        with registry._transaction() as db:
            _audit(db, person or f'telegram:{telegram}', 'tap_rejected', 'gateway', registry._clock(), None, {'reason': 'not_allowed', 'data': data})
        return Response(200, {'outcome': 'rejected'})

    if (parsed is None or card is None or person != card.person_id or telegram != card.chat_id or body.get('chat') != card.chat_id
            or (card.message_id is not None and body.get('message_id') != card.message_id) or not isinstance(key, str) or not key):
        return rejected()
    if key == card.tap_key:  # the gateway pushed the same tap again
        _deliver(api, card.token, card.version)
        return Response(200, {'outcome': 'shown'})
    _, version, choice = parsed
    if int(version) != card.version:
        return Response(200, {'outcome': 'already_handled'})
    leads = _visible(api, settings, card.person_id, telegram)
    shown = None if leads is None else view(leads, card.state, choice)
    if shown is None:
        return rejected()
    new_version = cards.show(card, *shown, key)
    if new_version is None:
        return Response(200, {'outcome': 'already_handled'})
    _deliver(api, card.token, new_version)
    return Response(200, {'outcome': 'shown'})
