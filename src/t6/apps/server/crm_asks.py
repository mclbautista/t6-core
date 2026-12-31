"""The taps and typed answers of a card of questions (#985). Each answer is written to Notion before the card says saved."""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import replace
from datetime import date
from typing import TYPE_CHECKING, Any
import json
import threading

from t6.apps.server.app import Response
from t6.integrations.notion.errors import NotionError
from t6.studios import ask_reads, asks
from t6.studios.cards import Card, CrmCards
from t6.studios.entries import EntryRefused, Request
from t6.studios.fields import CrmFields, NotSaved

if TYPE_CHECKING:
    from t6.apps.server.verbs import VerbAPI

_CARD_LOCKS: defaultdict[str, threading.Lock] = defaultdict(threading.Lock)


@contextmanager
def _in_turn(api: VerbAPI, card: Card) -> Iterator[Card | None]:
    """One tap or reply at a time on a card, so that none changes it during another's write. None when it changed while this one waited."""
    with _CARD_LOCKS[card.token]:
        current = CrmCards(api.people.registry).get(card.token)
        yield current if current is not None and current.version == card.version else None


def _fields(api: VerbAPI) -> CrmFields:
    return CrmFields(api.notion_source, api.people.registry)


def _show(api: VerbAPI, card: Card, state: Mapping[str, Any], key: str, notice: str = '', outcome: str = 'shown') -> Response:
    """Put `state` on the card. When the worker closed the card meanwhile, it is put there closed, so no saved answer is lost."""
    from t6.apps.server.crm_cards import _deliver

    cards = CrmCards(api.people.registry)
    while (version := cards.show(card, *asks.render(state, notice), key, None)) is None:
        latest = cards.get(card.token)
        if latest is None or not latest.state.get('closed'):
            return Response(200, {'outcome': 'already_handled'})
        if 'pending' in state:
            state, notice = asks.settle(state, _fields(api)), ''
        card, state = latest, {**state, 'closed': True}
    _deliver(api, card.token, version)
    return Response(200, {'outcome': outcome})


def _advance(api: VerbAPI, state: dict[str, Any]) -> dict[str, Any]:
    """The next question whose field is still empty in Notion, also one this card answered before Back or Undo."""
    if 'pending' in state:
        state = asks.settle(state, _fields(api))
    state = {name: value for name, value in state.items() if name not in ('found', 'page')}
    questions, at = state['questions'], state['at'] + 1
    trail = [*state.get('trail', []), state['at']]
    try:
        facts = _fields(api).read(state['project'])
    except NotionError:
        facts = None
    while facts is not None and at < len(questions) and getattr(facts, questions[at]) not in (None, (), ''):
        at += 1
    return {**state, 'at': at, 'trail': trail}


def _cut_off(card: Card) -> bool:
    """Whether the server stopped while it wrote an answer to the view the card still shows. Its key is used, so it is tried again first."""
    return bool(card.state.get('pending', {}).get('key') == f'crm-ask:{card.token}:{card.version}')


def _save(api: VerbAPI, card: Card, pending: dict[str, Any], key: str) -> Response:
    """Write one answer. `pending` holds it, and the write's key, until Notion has it."""
    question, value = pending['question'], pending['value']
    if question == 'playdate':
        value = date.fromisoformat(value)
    try:
        answer = _fields(api).capture(card.state['project'], {question: value}, actor=card.person_id, key=pending['key'],
                                      claim=lambda db: CrmCards(api.people.registry).wait(db, card, pending))
    except EntryRefused as error:
        if error.rule in ('idempotency_key', 'claimed'):  # another button of the same card was tapped first, or it closed
            return Response(200, {'outcome': 'already_handled'})
        state = dict(card.state)
        if error.rule == 'changed':  # Notion holds a newer value: it is not to be tried again
            state = asks.settle(state, _fields(api))
        return _show(api, card, state, key, error.reason)
    if isinstance(answer, NotSaved):
        return _show(api, card, {**card.state, 'pending': pending}, key, asks.NOT_SAVED)
    done = dict(card.state.get('done', {}))
    done[question] = [*done.get(question, []), [answer.action_id, pending['shown']]]
    return _show(api, card, _advance(api, {**card.state, 'done': done}), key, pending.get('note', ''), 'saved')


def _undo(api: VerbAPI, card: Card, number: int, request_key: str, key: str) -> Response:
    question = card.state['questions'][number]
    action_id = card.state['done'][question][-1][0]
    # An answer that waits for Try again is dropped below, so it is looked up first.
    settled = asks.settle(card.state, _fields(api))
    request = Request(request_key, json.dumps({'verb': 'lead undo', 'actor': card.person_id, 'action': action_id}))
    try:
        answer = _fields(api).undo(action_id, actor=card.person_id, request=request)
    except EntryRefused as error:
        return _show(api, card, settled, key, error.reason)
    if isinstance(answer, NotSaved):
        return _show(api, card, {**settled, 'pending': {'undo': number, 'key': request_key}}, key, asks.NOT_SAVED)
    done = dict(settled['done'])
    done[question] = [entry for entry in done[question] if entry[0] != action_id]
    state = {name: value for name, value in settled.items() if name not in ('found', 'page')}
    state['done'] = {name: stack for name, stack in done.items() if stack}
    if not state.get('closed'):
        state['at'] = number
        state['trail'] = [at for at in state.get('trail', []) if at < number]
    return _show(api, card, state, key, 'Undone.')


def _answer(question: str, value: Any, shown: str, key: str, note: str = '') -> dict[str, Any]:
    if question == 'lead_owner':
        value = [value]
    return {'question': question, 'value': value, 'shown': shown, 'key': key, 'note': note}


def tap(api: VerbAPI, card: Card, choice: str, key: str) -> Response:
    """A button of the card's current view, tapped by its Person."""
    with _in_turn(api, card) as current:
        return Response(200, {'outcome': 'already_handled'}) if current is None else _tapped(api, current, choice, key)


def _tapped(api: VerbAPI, card: Card, choice: str, key: str) -> Response:
    state, write_key = dict(card.state), f'crm-ask:{card.token}:{card.version}'
    if choice == 'qr':
        pending = state['pending']
        if 'undo' in pending:
            return _undo(api, card, pending['undo'], pending['key'], key)
        return _save(api, card, pending, key)
    if choice.startswith('qu'):
        return _undo(api, card, int(choice[2:]), write_key, key)
    if choice == 'qs':
        return _show(api, card, _advance(api, state), key)
    if choice == 'qm':
        return _show(api, card, {**state, 'page': state.get('page', 0) + 1}, key)
    if choice == 'qb':
        state = asks.settle(state, _fields(api))
        state.pop('found', None)
        if state.get('page'):
            return _show(api, card, {**state, 'page': state['page'] - 1}, key)
        # The question shown before this one: one filled in Notion was passed over and stays so.
        return _show(api, card, {**state, 'at': state['trail'][-1], 'trail': state['trail'][:-1]}, key)
    if _cut_off(card):
        return _show(api, card, state, key, asks.NOT_SAVED)
    value, label = asks.options(state)[int(choice[2:])]
    if state['questions'][state['at']] == 'lead_owner':
        value = ask_reads.contact_in_use(api.people, value)
    return _save(api, card, _answer(state['questions'][state['at']], value, label, write_key), key)


def reply(api: VerbAPI, card: Card, text: str, key: str) -> Response:
    """A typed answer to the question on the card. One that cannot be read is asked again."""
    # A reply counts once, also after Undo or a lost card update, so its key is kept before anything is written.
    if not CrmCards(api.people.registry).take_reply(card.token, key):
        return Response(200, {'outcome': 'already_handled'})
    with _in_turn(api, card) as current:
        if current is None or 'ask' not in current.state:  # it answers a question the card no longer shows
            return Response(200, {'outcome': 'already_handled'})
        return _typed(api, current, text, key)


def _typed(api: VerbAPI, card: Card, text: str, key: str) -> Response:
    question, write_key = card.state['ask'], f'crm-ask:{card.token}:{card.version}'
    if _cut_off(card):
        return _show(api, card, card.state, key, asks.NOT_SAVED)
    state = asks.settle(card.state, _fields(api))
    state.pop('found', None)
    card = replace(card, state=state)  # the answer is added to what is kept here
    if question == 'lead_owner':
        try:
            names = ask_reads.staff(api.people, api.notion_source, api.data_sources['contacts'])
        except NotionError:
            return _show(api, card, state, key, 'Notion did not answer. Send the name again.')
        matches = asks.matching(sorted(names.values(), key=lambda pair: pair[1]), text)
        if len(matches) == 1:
            return _save(api, card, _answer(question, *matches[0], write_key), key)
        if not matches:
            return _show(api, card, state, key, 'No staff name has that. Try another part of it.')
        notice = f'{len(matches)} names match. Tap one, or reply with more of the name.'
        return _show(api, card, {**state, 'found': matches[:asks.NAMES_SHOWN]}, key, notice)
    if question == 'playdate' and (playdate := asks.parse_playdate(text)) is not None:
        day, month = playdate
        note = asks.MONTH_NOTE if month else ''
        return _save(api, card, _answer(question, day.isoformat(), asks.shown_day(day), write_key, note), key)
    if question == 'eps' and (eps := asks.parse_eps(text)) is not None:
        return _save(api, card, _answer(question, eps, str(eps), write_key), key)
    if question == 'session_limits' and (limits := asks.parse_session_limits(text)) is not None:
        # The card does not repeat the typed text: it is kept only as the value it sets.
        return _save(api, card, _answer(question, limits, '', write_key), key)
    return _show(api, card, state, key, asks.UNREADABLE)
