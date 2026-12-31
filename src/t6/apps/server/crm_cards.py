"""`/leads`, `/log`, `/bills` (#990), `/snooze` (#983), the taps on a CRM card and its typed answers, pushed to `POST /tap` (#980, #981, #982). Core decides who may use them.

The API computes what a card shows; the main worker sends or edits it (`crm.deliver`). What a person types is used to find a Lead
or kept as the note or the link of a log entry, and is stored nowhere else (ADR 0007).

The Monday message of quiet Leads is a CRM card the main worker makes (#987, `t6.studios.reminder`); its button opens a review card.
"""
from __future__ import annotations

import html
import json
import re
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any

from t6.domain.events import JobKind
from t6.domain.studio_time import MANILA
from t6.projects.registry.sqlite import _audit
from t6.apps.server.app import Response
from t6.apps.server.queue import MAIN_QUEUE
from t6.apps.server import crm_asks
from t6.studios import asks, bill_cards
from t6.studios.actions import Actions
from t6.studios.bills import Bills
from t6.studios.cards import Buttons, Card, CrmCards, choices
from t6.studios import snooze
from t6.studios.config import CardSettings
from t6.studios.entries import EntryRefused, LogEntries, Request, Values
from t6.studios.leads import OpenLead, found, open_leads, recent, view
from t6.studios import moves, quiet
from t6.studios.reminder import project_stages
from t6.concerns.concern import ConcernStore
from t6.studios.snooze import Snoozes

if TYPE_CHECKING:
    from t6.apps.server.verbs import VerbAPI

NOT_AVAILABLE = "That command isn't available to you."
_PAUSING = threading.Lock()  # so that two taps on one card cannot leave it showing the other one's pause
KINDS = {'kc': 'call', 'km': 'message', 'kt': 'meeting', 'kq': 'quote'}
QUOTE_REMINDER_DAYS = 7
NOTE_PROMPT = 'Reply with a note if you want to add one.'
QUOTE_PROMPT = "Reply with the quote's link, a note, or both."
# The first web address of a typed answer, with any bracket or quote that opens around it.
_ADDRESS = re.compile(r'''[(\[<"']*(https?://\S+)''', re.IGNORECASE)
NEEDS_PIPELINE = 'You need the pipeline permission for /bills.'
BILLS_OFF = 'Bills are off: the payment period is not set.'
BILL_CHANGED = 'Somebody changed this bill after you saw it.'


@dataclass(frozen=True)
class _Access:
    own: list[OpenLead]  # what `/leads` counts and lists
    every: list[OpenLead]  # what a typed name searches
    names: dict[str, str]  # the actor's Contact name by Person ID


def _access(api: VerbAPI, settings: CardSettings, person: str, telegram: int) -> _Access | None:
    """The open Leads of this Person, or None when the commands are not theirs.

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
    every, names = _read_leads(api)
    own = every if sees_all else [lead for lead in every if person in lead.owner_ids]
    return _Access(own, every, names) if sees_all or own else None


def _may_snooze(api: VerbAPI, settings: CardSettings, person: str, telegram: int) -> bool:
    """`/snooze` is for the owner, Lead Owners, Post Producers and Accountants who are active staff.

    During the trial a Person needs a role that has left it, except the trial Person, who keeps what is for the roles that have not.
    """
    if api.people.authorize(person, 'staff'):
        return False
    roles: frozenset[str] = frozenset({'post_producer', 'lead_owner', 'accountant'})
    owner = api.people.authorize(person, 'admin') is None
    if settings.trial_person is not None:
        if person == settings.trial_person:
            if not roles <= settings.live_roles:
                return True
        else:
            roles &= settings.live_roles
            owner = False
    if (owner or ('post_producer' in roles and telegram in settings.roles.post_producer)
            or ('accountant' in roles and telegram in settings.roles.accountant)):
        return True
    return 'lead_owner' in roles and any(person in lead.owner_ids for lead in _read_leads(api)[0])


def _paused_until(api: VerbAPI, person: str) -> date | None:
    snoozes = Snoozes(api.people.registry)
    return snoozes.active(snoozes.today()).get(person)


def _pause(api: VerbAPI, person: str, choice: str) -> bool:
    """Apply a `/snooze` button with `crm snooze` or `crm unsnooze`. A pause already in place is not written again."""
    if choice == snooze.RESUME:
        verb, inputs = 'unsnooze', {}
    else:
        until = Snoozes(api.people.registry).today() + timedelta(days=snooze.PAUSES[choice][1])
        if _paused_until(api, person) == until:
            return True
        verb, inputs = 'snooze', {'until': until.isoformat()}
    return bool(api._dispatch(api.routes[f'/v1/crm/{verb}'], inputs, person).body.get('outcome') == 'done')


def _read_leads(api: VerbAPI) -> tuple[list[OpenLead], dict[str, str]]:
    """The open Leads, and each bound Person's Contact name."""
    from t6.integrations.notion.reads import ContactReader, ProjectReader, StudioReader
    from t6.projects.registry.core import normalize_page_id

    notion, sources, registry = api.notion_source, api.data_sources, api.people.registry
    contacts = {normalize_page_id(c.page_id): c.name for c in ContactReader(notion, sources['contacts']).list()}
    studios = {normalize_page_id(page): name for page, name in StudioReader(notion, sources['studios']).titles().items()}
    leads = open_leads(registry, ProjectReader(notion, sources['projects']).list(), contacts, studios, _today(api))
    names = {person: name for page, name in contacts.items() if (person := registry.bound_entity('notion', page)) is not None}
    return leads, names


def _today(api: VerbAPI) -> date:
    return datetime.fromtimestamp(api.people.registry._clock(), MANILA).date()


def _deliver(api: VerbAPI, token: str, version: int) -> None:
    assert api.tap_app is not None
    api.tap_app._inside.submit(MAIN_QUEUE, JobKind.CRM_DELIVER.value, f'crm.deliver:{token}:{version}', {'token': token})


def command(api: VerbAPI, settings: CardSettings, body: dict[str, Any], telegram: int, key: object) -> Response:
    """A pushed `/leads`, `/log`, `/bills` or `/snooze`, taken only from the person's own chat."""
    if not settings.on:
        return Response(200, {'outcome': 'ignored'})
    if body.get('chat') != telegram or not isinstance(key, str) or not key:
        return Response(200, {'outcome': 'rejected'})
    cards = CrmCards(api.people.registry)
    card = cards.by_command(key)
    if card is None and body.get('command') == 'bills':
        person = api.people.by_telegram(telegram)
        refusal = _bills_refusal(api, settings, person, telegram)
        if person is None or refusal:
            return api._refused_command(telegram, None, key, refusal or NOT_AVAILABLE)
        args = body.get('args')
        term = args.strip() if isinstance(args, str) else ''
        board = _board(api, settings)
        card = cards.create(key, person, telegram, *(bill_cards.found(board, term) if term else bill_cards.menu(board)))
    if card is None:
        person = api.people.by_telegram(telegram)
        shown = None
        if person is not None and body.get('command') == 'snooze':
            if _may_snooze(api, settings, person, telegram):
                shown = snooze.view(_paused_until(api, person))
        elif person is not None and (access := _access(api, settings, person, telegram)) is not None:
            args = body.get('args')
            term = args.strip() if isinstance(args, str) else ''
            mode = 'log' if body.get('command') == 'log' else 'leads'
            if term:
                shown = found(access.every, term, mode, _today(api))
            elif mode == 'log':
                shown = recent(access.own)
            else:
                menu = view(access.own, access.every, {}, 'm', _today(api))
                assert menu is not None
                shown = menu
        if person is None or shown is None:
            return api._refused_command(telegram, None, key, NOT_AVAILABLE)
        card = cards.create(key, person, telegram, *shown)
    _deliver(api, card.token, card.version)
    return Response(200, {'outcome': 'opened'})


def _bills_refusal(api: VerbAPI, settings: CardSettings, person: str | None, telegram: int) -> str | None:
    """Why `/bills` is not for this Person, or None. During the trial only the trial Person, or a live Accountant, gets it."""
    live_accountant = 'accountant' in settings.live_roles and telegram in settings.roles.accountant
    if person is None or (settings.trial_person not in (None, person) and not live_accountant):
        return NOT_AVAILABLE
    if api.people.authorize(person, 'pipeline'):
        return NEEDS_PIPELINE
    return None if settings.bills_on else BILLS_OFF


def _board(api: VerbAPI, settings: CardSettings) -> bill_cards.Board:
    from t6.integrations.notion.reads import ProjectReader

    registry, bills = api.people.registry, Bills(api.people.registry)
    projects = ProjectReader(api.notion_source, api.data_sources['projects']).list()
    names = {project_id: project.name or '(untitled)' for project_id, project, _ in project_stages(registry, projects)}
    assert settings.bill_days is not None
    return bill_cards.Board(bills.current(), names, bills.periods(), settings.bill_days, bills.today())


def _bill_tap(api: VerbAPI, settings: CardSettings, card: Card, choice: str, key: str) -> Response | None:
    """A button of a `/bills` card; None for a button the card does not have. A write is keyed by the card version."""
    state, bills = card.state, Bills(api.people.registry)
    shown, queue = state.get('view'), state.get('queue')
    number = int(choice[1:]) if choice[1:].isdecimal() else None

    def move(view: bill_cards.View, outcome: str = 'shown') -> Response:
        return _move(api, card, *view, key, outcome)

    def request() -> Request:
        return Request(f'crm-card:{card.token}:{card.version}',
                       json.dumps({'verb': 'bill tap', 'actor': card.person_id, 'view': state, 'choice': choice}, sort_keys=True))

    if choice == 'm':
        return move(bill_cards.menu(_board(api, settings)))
    if choice == 'g' and shown == 'menu':
        board = _board(api, settings)
        return move(bill_cards.following(board, [bill.bill_id for bill in (*board.to_send(), *board.not_paid())]))
    if choice[:1] == 'o' and number is not None and number < len(state.get('ids', ())):
        return move(bill_cards.project(_board(api, settings), state['ids'][number]))
    if choice[:1] == 'b' and number is not None and number < len(state.get('bills', ())):
        return move(bill_cards.bill(_board(api, settings), state['bills'][number]))
    if choice == 'a' and shown == 'project':
        return move(bill_cards.ask_name(_board(api, settings), state['project']))
    if choice == 'j' and 'project' in state:
        return move(bill_cards.project(_board(api, settings), state['project']))
    if choice == 'n' and queue is not None:
        return move(bill_cards.following(_board(api, settings), queue))
    if choice == 'z' and 'action' in state:
        try:
            done = bills.undo(state['action'], actor=card.person_id, source='telegram', request=request())
        except EntryRefused as error:
            kept = {name: value for name, value in state.items() if name != 'action'}
            return move((kept, f'{card.text}\n\n{error.reason}', [[('Next', 'n') if queue is not None else ('Back', 'j')]]))
        assert done.bill is not None
        return move(bill_cards.undone(_board(api, settings), done.bill.bill_id, queue, 'Undone.'))
    if choice in ('s', 'p', 'w', 'x') and shown == 'bill':
        current = bills.get(state['bill'])
        assert current is not None
        try:
            if current.revision != state['revision']:
                raise EntryRefused('stale', BILL_CHANGED)
            change = bills.update(current.bill_id, seen=state['revision'], actor=card.person_id, source='telegram', request=request(),
                                  state={'s': 'sent', 'p': 'paid'}.get(choice), remove=choice == 'x',
                                  due=current.due + timedelta(days=7) if choice == 'w' and current.due else None)
        except EntryRefused as error:
            if error.rule == 'idempotency_key':  # another button of the same card was tapped first
                return Response(200, {'outcome': 'already_handled'})
            reason = BILL_CHANGED if error.rule == 'stale' else error.reason
            return move(bill_cards.bill(_board(api, settings), current.bill_id, queue, reason))
        return move(bill_cards.saved(_board(api, settings), current.bill_id, change.action_id, queue))
    return None


def close_questions(api: VerbAPI, settings: CardSettings, body: dict[str, Any], telegram: int, key: object) -> None:
    """Any command from a person ends the waiting for their typed answer. A command pushed again keeps the card it opened."""
    if settings.on and body.get('chat') == telegram:
        cards = CrmCards(api.people.registry)
        if isinstance(key, str) and key and cards.by_command(key) is None:
            cards.close_questions(telegram)


def _rejected(api: VerbAPI, telegram: int, detail: dict[str, Any]) -> Response:
    """Refuse a tap or a typed answer. `detail` never holds typed text."""
    registry = api.people.registry
    person = api.people.by_telegram(telegram)
    with registry._transaction() as db:
        _audit(db, person or f'telegram:{telegram}', 'tap_rejected', 'gateway', registry._clock(), None, detail)
    return Response(200, {'outcome': 'rejected'})


def _move(api: VerbAPI, card: Card, state: dict[str, Any], text: str, buttons: Buttons, key: str, outcome: str = 'shown') -> Response:
    version = CrmCards(api.people.registry).show(card, state, text, buttons, key)
    if version is None:
        return Response(200, {'outcome': 'already_handled'})
    _deliver(api, card.token, version)
    return Response(200, {'outcome': outcome})


def _log_contact(api: VerbAPI, card: Card, access: _Access, choice: str, key: str) -> Response:
    """One tap saves. The write is keyed by the button's card version, so a repeated tap writes nothing more."""
    lead = next((lead for lead in access.every if lead.project_id == card.state['lead']), None)
    if lead is None:
        return _move(api, card, {}, 'This is no longer an open Lead.', [], key)
    registry, kind, today = api.people.registry, KINDS[choice], _today(api)
    remind_on = today + timedelta(days=QUOTE_REMINDER_DAYS) if kind == 'quote' else None
    values = Values(lead.project_id, today, kind, by=access.names.get(card.person_id), remind_on=remind_on)
    try:
        action = Actions(registry).log(values, actor=card.person_id, source='telegram', key=f'crm-card:{card.token}:{card.version}')
    except EntryRefused:  # another button of the same card was tapped first
        return Response(200, {'outcome': 'already_handled'})
    name = f'<b>{html.escape(lead.name, quote=False)}</b>'
    state: dict[str, Any] = {'action': action.action_id}
    if remind_on:
        text = f"Logged: quote sent for {name}, today.\nI'll remind you from {remind_on.day} {remind_on:%b} until it is done.\n{QUOTE_PROMPT}"
        state['ask'] = 'quote'
    else:
        text = f'Logged: {kind} with {name}, today.\n{NOTE_PROMPT}'
        state['ask'] = 'note'
    return _move(api, card, state, text, [[('Undo', 'u')]], key)


def _move_lead(api: VerbAPI, settings: CardSettings, card: Card, access: _Access, choice: str, key: str) -> Response:
    """One tap moves the Lead. Like a logged contact, the move is keyed by the button's card version."""
    lead = next((lead for lead in access.every if lead.project_id == card.state['lead']), None)
    if lead is None:
        return _move(api, card, {}, 'This is no longer an open Lead.', [], key)
    registry = api.people.registry
    name = f'<b>{html.escape(lead.name, quote=False)}</b>'
    try:
        shown = moves.read_shown(api.notion_source, moves.page_of(registry, lead.project_id))
        made = moves.move(registry, lead.project_id, moves.TARGETS[int(choice[1:])], shown, actor=card.person_id,
                          editor=access.names.get(card.person_id, card.person_id), source='telegram', key=f'crm-card:{card.token}:{card.version}',
                          bills_on=settings.bills_on)
    except moves.MoveRefused as error:
        if error.rule == 'idempotency_key':  # another button of the same card was tapped first
            return Response(200, {'outcome': 'already_handled'})
        return _move(api, card, {}, f'{name}\n{error.reason}', [], key)
    assert api.tap_app is not None
    api.tap_app._dispatch_sync()
    return _move(api, card, {'action': made.action_id}, f'Moved {name} from {made.from_stage} to {made.status}.', [[('Undo', 'u')]], key)


def show_replaced(registry: Any, inside: Any, action_ids: Sequence[str]) -> None:
    """Say on the card of each replaced move that Notion's Status was kept, and take its Undo away."""
    cards = CrmCards(registry)
    for action_id in action_ids:
        todo = list(cards.by_action(action_id))
        while todo:
            card = todo.pop()
            state: dict[str, Any] = {}
            buttons: Buttons = []
            if card.state.get('card') == quiet.REVIEW:  # the card goes on; only that answer changes
                done = [{**d, 'label': 'move replaced'} if d['action'] == action_id else d for d in card.state['done']]
                state = {**card.state, 'done': done, 'undo': card.state['undo'] and done[-1]['action'] != action_id}
                buttons = [[(b['text'], c[2]) for b in row if (c := choices(b['payload'])) and (state['undo'] or c[2] != 'u')]
                           for row in card.buttons]
            version = cards.replaced(card, state, f'{card.text}\n\n{moves.REPLACED}', buttons)
            if version is None:  # the card changed meanwhile: read it again
                todo += [c for c in cards.by_action(action_id) if c.token == card.token]
            elif version:
                inside.submit(MAIN_QUEUE, JobKind.CRM_DELIVER.value, f'crm.deliver:{card.token}:{version}', {'token': card.token})


def _take_back(api: VerbAPI, card: Card, action_id: str) -> None:
    """`lead undo` from a button. The refusals are those of `Actions.undo`."""
    request = Request(f'crm-card:{card.token}:{card.version}', json.dumps({'verb': 'lead undo', 'actor': card.person_id, 'action': action_id}))
    registry = api.people.registry
    moved = moves.project_of(registry, action_id)
    status_now = None if moved is None else moves.read_shown(api.notion_source, moved[1]).status_id
    names = {} if moved is None else _read_leads(api)[1]
    Actions(registry).undo(action_id, actor=card.person_id, source='telegram', request=request, status_now=status_now,
                           editor=names.get(card.person_id))
    assert api.tap_app is not None
    api.tap_app._dispatch_sync()


def _undo(api: VerbAPI, card: Card, key: str) -> Response:
    """Undo has no time limit and needs no open Lead: it is the Person's own change."""
    text = card.text.replace(f'\n{NOTE_PROMPT}', '').replace(f'\n{QUOTE_PROMPT}', '')
    try:
        _take_back(api, card, card.state['action'])
    except moves.MoveRefused as error:
        return _move(api, card, {}, f'{text}\n\n{error.reason}', [], key)
    except EntryRefused as error:
        return _move(api, card, {}, f'{text}\n\n{error.reason}', [], key)
    return _move(api, card, {}, f'{text}\n\nUndone.', [], key)


def _may_review(api: VerbAPI, settings: CardSettings, card: Card, telegram: int) -> bool:
    """Whether the Person may still use a Monday message: active staff, and during the trial in a role that has left it."""
    if api.people.authorize(card.person_id, 'staff'):
        return False
    if settings.trial_person is None or card.person_id == settings.trial_person:
        return True
    return any(role in settings.live_roles and (role != 'post_producer' or telegram in settings.roles.post_producer)
               for role in card.state['roles'])


def _facts(api: VerbAPI, project_id: str) -> quiet.Facts | None:
    lead = next((lead for lead in _read_leads(api)[0] if lead.project_id == project_id), None)
    if lead is None:
        return None
    concerns = ConcernStore(api.people.registry, api.people.tokens).open_concerns(project_id)
    missing = [label for label, value in (('Studio', lead.studio), ('client contact', lead.client_contacts)) if not value]
    return quiet.Facts(lead.name, lead.stage, lead.days, [concern['text'] for concern in concerns], missing)


def _review_view(api: VerbAPI, state: dict[str, Any]) -> tuple[dict[str, Any], str, Buttons]:
    project_id = quiet.current(state)
    return (state, *quiet.review(state, None if project_id is None else _facts(api, project_id)))


def _project_name(api: VerbAPI, project_id: str) -> str:
    """The name of any registered Project, open Lead or not."""
    from t6.integrations.notion.reads import ProjectReader

    projects = ProjectReader(api.notion_source, api.data_sources['projects']).list()
    return next((project.name for found_id, project, _ in project_stages(api.people.registry, projects) if found_id == project_id), None) or '(untitled)'


def _answer(api: VerbAPI, settings: CardSettings, card: Card, choice: str) -> tuple[str, str, str] | None:
    """Save one answer on the review card: (name, what was done, its action), or None when the Lead is no longer open.

    An answer this card version already saved is given again, also when that answer closed the Lead (a move to In-Progress).
    """
    registry, today = api.people.registry, _today(api)
    every, names = _read_leads(api)
    project_id = quiet.current(card.state)
    lead = next((lead for lead in every if lead.project_id == project_id), None)
    key, actor = f'crm-card:{card.token}:{card.version}', card.person_id
    if project_id is None or (lead is None and Actions(registry).made(key) is None):
        return None
    name = _project_name(api, project_id) if lead is None else lead.name
    if choice in KINDS:
        values = Values(project_id, today, KINDS[choice], by=names.get(actor))
        action = Actions(registry).log(values, actor=actor, source='telegram', key=key)
        return name, f'{KINDS[choice]} logged', action.action_id
    if choice[0] == 'd':
        deferral = quiet.defer(registry, project_id, int(choice[1:]), actor=actor, source='telegram', key=key)
        until = deferral.until
        return name, f'ask again from {until:%a} {until.day} {until:%b}', deferral.action_id
    shown = moves.read_shown(api.notion_source, moves.page_of(registry, project_id))
    made = moves.move(registry, project_id, moves.TARGETS[int(choice[1:])], shown, actor=actor,
                      editor=names.get(actor, actor), source='telegram', key=key, bills_on=settings.bills_on)
    assert api.tap_app is not None
    api.tap_app._dispatch_sync()
    return name, f'moved to {made.status}', made.action_id


def _review(api: VerbAPI, settings: CardSettings, card: Card, choice: str, key: str) -> Response:
    """A button of the review card. One button of a card version counts, and its write is keyed by that version."""
    if not CrmCards(api.people.registry).reserve(card, choice):
        return Response(200, {'outcome': 'already_handled'})
    state = dict(card.state)
    try:
        if choice == 'n':
            state['at'] += 1
        elif choice == 'u':
            last = state['done'][-1]
            _take_back(api, card, last['action'])
            state.update(done=state['done'][:-1], at=last['at'], undo=False)
        elif (answered := _answer(api, settings, card, choice)) is not None:
            name, label, action_id = answered
            state['done'] = [*state['done'], {'name': name, 'label': label, 'action': action_id, 'at': state['at']}]
            state.update(at=state['at'] + 1, undo=True)
    except (EntryRefused, moves.MoveRefused, quiet.DeferRefused) as error:
        if error.rule == 'idempotency_key':  # another button of the same card was tapped first
            return Response(200, {'outcome': 'already_handled'})
        state['undo'] = state['undo'] and choice != 'u'
        return _show_review(api, card, state, key, f'\n\n{error.reason}')
    return _show_review(api, card, state, key)


def _show_review(api: VerbAPI, card: Card, state: dict[str, Any], key: str, note: str = '') -> Response:
    """Draw what a tap saved, keeping what `show_replaced` wrote on the card since the tap read it."""
    cards = CrmCards(api.people.registry)
    while True:
        fresh = cards.get(card.token)
        assert fresh is not None
        if fresh.version != card.version:
            return Response(200, {'outcome': 'already_handled'})
        gone = {d['action'] for d in fresh.state['done'] if d['label'] == 'move replaced'}
        done = [{**d, 'label': 'move replaced'} if d['action'] in gone else d for d in state['done']]
        merged = {**state, 'done': done, 'undo': state['undo'] and done[-1]['action'] not in gone}
        merged, text, buttons = _review_view(api, merged)
        replaced = f'\n\n{moves.REPLACED}' if fresh.state['done'] != card.state['done'] else ''
        version = cards.show(fresh, merged, f'{text}{note}{replaced}', buttons, key)
        if version is not None:
            _deliver(api, card.token, version)
            return Response(200, {'outcome': 'shown'})


def tap(api: VerbAPI, settings: CardSettings, body: dict[str, Any], telegram: int, key: object) -> Response:
    """A button of a CRM card. It counts only from the Person the card was sent to, in that chat."""
    if not settings.on:
        return Response(200, {'outcome': 'ignored'})
    cards = CrmCards(api.people.registry)
    data = str(body.get('data'))
    parsed = choices(data)
    card: Card | None = cards.get(parsed[0]) if parsed else None
    person = api.people.by_telegram(telegram)
    detail = {'reason': 'not_allowed', 'data': data}

    if (parsed is None or card is None or person != card.person_id or telegram != card.chat_id or body.get('chat') != card.chat_id
            or (card.message_id is not None and body.get('message_id') != card.message_id) or not isinstance(key, str) or not key):
        return _rejected(api, telegram, detail)
    if key == card.tap_key:  # the gateway pushed the same tap again
        _deliver(api, card.token, card.version)
        return Response(200, {'outcome': 'shown'})
    _, version, choice = parsed
    if int(version) == card.version and all(button['payload'] != data for row in card.buttons for button in row):
        return _rejected(api, telegram, detail)  # not a button of this view
    if card.state.get('card') == snooze.CARD:
        with _PAUSING:
            card = cards.get(card.token)
            assert card is not None
            if int(version) != card.version:
                return Response(200, {'outcome': 'already_handled'})
            if ((choice not in snooze.PAUSES and choice != snooze.RESUME) or not _may_snooze(api, settings, card.person_id, telegram)
                    or not _pause(api, card.person_id, choice)):
                return _rejected(api, telegram, detail)
            new_version = cards.show(card, *snooze.view(_paused_until(api, card.person_id)), key)
        assert new_version is not None  # only a tap under the lock changes a `/snooze` card
        _deliver(api, card.token, new_version)
        return Response(200, {'outcome': 'shown'})
    if int(version) != card.version:
        return Response(200, {'outcome': 'already_handled'})
    if card.state.get('mode') == 'bills':
        if _bills_refusal(api, settings, person, telegram):
            return _rejected(api, telegram, detail)
        return _bill_tap(api, settings, card, choice, key) or _rejected(api, telegram, detail)
    if card.state.get('card') == asks.CARD:
        if api.people.authorize(card.person_id, 'staff'):
            return _rejected(api, telegram, detail)
        return crm_asks.tap(api, card, choice, key)
    if card.state.get('card') in (quiet.MESSAGE, quiet.REVIEW):
        if not _may_review(api, settings, card, telegram):
            return _rejected(api, telegram, detail)
        if card.state['card'] == quiet.REVIEW:
            return _review(api, settings, card, choice, key)
        review = cards.create(f'quiet:{card.token}:{key}', card.person_id, telegram, *_review_view(api, quiet.review_state(card.state)))
        _deliver(api, review.token, review.version)
        return Response(200, {'outcome': 'shown'})
    moving = choice[:1] == 'v' and choice[1:] in map(str, range(len(moves.TARGETS)))
    writes = choice in KINDS or choice == 'u' or moving
    if writes and api.people.authorize(card.person_id, 'staff'):
        return _rejected(api, telegram, detail)
    if choice == 'u':
        return _undo(api, card, key) if 'action' in card.state else _rejected(api, telegram, detail)
    access = _access(api, settings, card.person_id, telegram)
    if access is None:
        return _rejected(api, telegram, detail)
    if moving:
        offered = card.state.get('view') in ('card', 'more')
        return _move_lead(api, settings, card, access, choice, key) if offered else _rejected(api, telegram, detail)
    if choice in KINDS:
        return _log_contact(api, card, access, choice, key) if card.state.get('view') == 'log' else _rejected(api, telegram, detail)
    shown = view(access.own, access.every, card.state, choice, _today(api))
    if shown is None:
        return _rejected(api, telegram, detail)
    return _move(api, card, *shown, key)


def reply(api: VerbAPI, settings: CardSettings, body: dict[str, Any], telegram: int, key: object) -> Response:
    """A typed answer. It counts only while its card asks, from the Person the card was sent to."""
    if not settings.on:
        return Response(200, {'outcome': 'ignored'})
    refused = {'reason': 'no_question'}
    if not isinstance(key, str) or not key:
        return _rejected(api, telegram, refused)
    cards = CrmCards(api.people.registry)
    made = cards.by_command(key)  # a name answered before: the card it opened
    if made is not None and made.chat_id == telegram == body.get('chat'):
        _deliver(api, made.token, made.version)
        return Response(200, {'outcome': 'shown'})
    card = cards.by_ref(telegram, body.get('reply_to_message_ref'))
    person = api.people.by_telegram(telegram)
    if card is None or person != card.person_id or body.get('chat') != telegram:
        return _rejected(api, telegram, refused)
    if key == card.tap_key:  # the gateway pushed the same note again
        _deliver(api, card.token, card.version)
        return Response(200, {'outcome': 'saved'})
    text, ask = body.get('text'), card.state.get('ask')
    if card.state.get('mode') == 'bills':
        if ask is None or not isinstance(text, str) or not text.strip() or _bills_refusal(api, settings, person, telegram):
            return _rejected(api, telegram, refused)
        return _bill_answer(api, settings, card, text.strip(), ask, key)
    if ask is None or not isinstance(text, str) or not text.strip() or api.people.authorize(person, 'staff'):
        return _rejected(api, telegram, refused)
    if card.state.get('card') == asks.CARD:
        return crm_asks.reply(api, card, text.strip(), key)
    access = _access(api, settings, person, telegram)
    if access is None:
        return _rejected(api, telegram, refused)
    if ask == 'note':
        return _note(api, card, text.strip(), key)
    if ask == 'quote':
        return _quote(api, card, text.strip(), key)
    answered = cards.create(key, person, telegram, *found(access.every, text, card.state['mode'], _today(api)))
    cards.close_questions(telegram, token=card.token)
    _deliver(api, answered.token, answered.version)
    return Response(200, {'outcome': 'shown'})


def _bill_answer(api: VerbAPI, settings: CardSettings, card: Card, text: str, ask: str, key: str) -> Response:
    """A typed Project name, which only finds the Project, or the name of a new bill."""
    cards = CrmCards(api.people.registry)
    if ask == 'name':
        answered = cards.create(key, card.person_id, card.chat_id, *bill_cards.found(_board(api, settings), text))
        cards.close_questions(card.chat_id, token=card.token)
        _deliver(api, answered.token, answered.version)
        return Response(200, {'outcome': 'shown'})
    project_id = card.state['project']
    try:
        change = Bills(api.people.registry).add(
            project_id, kind='other', name=text, due=None, actor=card.person_id, source='telegram',
            request=Request(f'crm-card:{card.token}:{card.version}', json.dumps({'verb': 'bill add', 'actor': card.person_id, 'name': text})))
    except EntryRefused as error:
        state, shown, buttons = bill_cards.ask_name(_board(api, settings), project_id)
        return _move(api, card, state, f'{shown}\n\n{error.reason}', buttons, key)
    assert change.bill is not None
    return _move(api, card, *bill_cards.saved(_board(api, settings), change.bill.bill_id, change.action_id, None), key, 'saved')


def _note(api: VerbAPI, card: Card, note: str, key: str) -> Response:
    try:
        Actions(api.people.registry).add_answer(card.state['action'], note=note, actor=card.person_id, source='telegram')
    except EntryRefused as error:
        result = error.reason
    else:
        result = 'Note saved.'
    state = {name: value for name, value in card.state.items() if name != 'ask'}
    text = card.text.replace(NOTE_PROMPT, result)
    return _move(api, card, state, text, [[('Undo', 'u')]], key, 'saved')


def _link_and_note(typed: str) -> tuple[str | None, str | None]:
    """The first `http` or `https` address is the link, without the punctuation around it; the other words are the note."""
    found = _ADDRESS.search(typed)
    if found is None:
        return None, typed
    link = found[1]
    while link[-1] in '.,;:!?"\'>' or any(link[-1] == end and link.count(end) > link.count(start) for start, end in (('(', ')'), ('[', ']'))):
        link = link[:-1]
    note = re.sub(r'[ \t]{2,}', ' ', typed[:found.start()] + typed[found.end():]).strip()
    return link, note or None


def _quote(api: VerbAPI, card: Card, typed: str, key: str) -> Response:
    """The answer after Quote sent. The card names the entry's version to show, so its link and note are not copied into the card."""
    link, note = _link_and_note(typed)
    state = {name: value for name, value in card.state.items() if name != 'ask'}
    try:
        entry = Actions(api.people.registry).add_answer(state['action'], note=note, link=link, what='your answer',
                                                        actor=card.person_id, source='telegram')
    except EntryRefused as error:
        text = card.text.replace(QUOTE_PROMPT, error.reason)
    else:
        text = card.text.replace(f'\n{QUOTE_PROMPT}', '')
        state['saved'] = [entry.entry_id, entry.revision]
    return _move(api, card, state, text, [[('Undo', 'u')]], key, 'saved')
