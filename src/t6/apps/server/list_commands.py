"""The chat side of ad-hoc lists (spec #739): `/list`, `/add`, `/done`, `/undo` and `/history` pushed by the gateway become `list` verb calls.

The gateway pushes each list command from a linked chat to `/tap` as a `command` item with the sender, chat, topic, the
command message id and the id of the message it replies to; it does not gate them by its allow-list. t6 decides here, by
Person. A refusal is one line in the chat and topic of the command. An accepted command answers `accepted`, and the
worker reacts 👍 to the command message once the verb is done (`list_acks`).

The command body is verb input (ADR 0007): `/list` and `/add` text goes to the verb and into the list's own tables, and
nothing else from the message is kept. To add a command, add it to `LIST_COMMANDS` and give it a branch in `handle_command`.
"""
from __future__ import annotations

import threading
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, cast

from t6.domain.list_rules import parse_numbers
from t6.deliverables.lists.history import ListHistory
from t6.deliverables.lists.lists import Lists
from t6.apps.server.app import Response
from t6.verbs import Refused

if TYPE_CHECKING:
    from t6.apps.server.verbs import VerbAPI

LIST_COMMANDS = frozenset({'list', 'add', 'done', 'undo', 'drop', 'owner', 'close', 'copy', 'up', 'sync', 'history', 'lists', 'tl', 'tlsync', 'tloff'})
"""Every command of the spec. The ones with no branch below answer that they are not available yet."""

DESTINATION_PREFIX = 'list-dest:'
"""Callback data of a Deliverable button: `list-dest:<draft>:<n>`."""

MENU_PREFIX = 'lists-project:'
"""Callback data of a Project button on `/lists`: `lists-project:<menu>:<n>`."""

TIMELINE_PREFIX = 'list-tl:'
"""Callback data of a `/tl` Timeline button: `list-tl:<read>:<n>`."""

COLOR_PREFIX = 'list-tc:'
"""Callback data of a `/tl` marker color button: `list-tc:<read>:<n>`."""

HOST_PREFIX = 'list-th:'
"""Callback data of a `/tl` Mac button, when more than one Mac has the Project open (#870): `list-th:<read>:<n>`."""

SYNC_HOST_PREFIX = 'list-sh:'
"""Callback data of a `/tlsync` or `/sync` Mac button, when more than one Mac has the Project open (#876): `list-sh:<ask>:<n>`."""

_SYNC_ROUTES = {'tlsync': '/v1/list/sync', 'sync': '/v1/list/resync'}

_SYNC_COMMAND = threading.Lock()
"""One `/tlsync` or `/sync` at a time, so a retry that overlaps the first push finds the question it saved (ADR 0005)."""

_SYNC_TAP = threading.Lock()
"""One Mac button tap at a time, from claim to kept answer, so a retry that overlaps the first push gets its answer (ADR 0005)."""

_USAGE = {
    'list': 'Usage: /list CODE name, then one item per line',
    'add': 'Usage: reply /add to a list, with one item per line',
    'done': 'Usage: reply /done 3 5 or /done 3-7 to a list',
    'undo': 'Usage: reply /undo 3 to a list',
    'history': 'Usage: reply /history to a list',
    'drop': 'Usage: reply /drop 4 to a list',
    'owner': 'Usage: reply /owner @name to a list',
    'close': 'Usage: reply /close to a list',
    'copy': 'Usage: reply /copy to a closed list',
    'up': 'Usage: reply /up to a list',
    'tl': 'Usage: reply /tl to a list',
    'tlsync': 'Usage: reply /tlsync to a list',
    'tloff': 'Usage: reply /tloff to a list',
    'sync': 'Usage: reply /sync to a list',
}

REPLY_HINT = 'Reply to a list with /add /done /undo /drop /owner /close /copy /up /sync /history /tl /tlsync /tloff.'
"""The one line for a list command that is not a reply to a list (spec #739, story 15): every command that is."""


def handle_command(api: VerbAPI, body: dict[str, Any], key: object) -> Response:
    command = body['command']
    chat, topic, args = body.get('chat'), body.get('topic'), body.get('args')
    text = args if isinstance(args, str) else ''
    message, reply_to = body.get('message_id'), body.get('reply_to_message_id')
    sender = body['from']['id']

    def refuse(line: str) -> Response:
        return api._refused_command(chat, topic, key, line)

    if type(chat) is not int or not isinstance(key, str) or not key:
        return Response(200, {'outcome': 'rejected'})
    registry = api.people.registry
    lists = Lists(registry)
    person = api.people.by_telegram(sender)
    if command == 'lists':
        if person is None:
            return refuse("I don't know you yet. Ask a coordinator to add you before you use lists.")
        refused = lists.start_menu(actor=person, chat=chat, topic=topic if type(topic) is int else None, word=text, sender=sender, key=key)
        return refuse(refused.reason) if refused is not None else Response(200, {'outcome': 'accepted'})
    if not lists.chat_linked(chat, topic):
        return refuse("This chat isn't linked to a Project, so there are no lists here.")
    if person is None:
        return refuse("I don't know you yet. Ask a coordinator to add you before you use lists.")
    if command not in _USAGE:
        return refuse(f'/{command} is not available yet.')
    context: dict[str, Any] = {'chat': chat, 'message': message if type(message) is int else None, 'idempotency_key': key}
    if command == 'list':
        if reply_to is not None:
            return refuse('Send /list as a new message, not as a reply.')
        if not text.strip():
            return refuse(_USAGE['list'])
        response = api._dispatch(api.routes['/v1/list/make'], {**context, 'text': text, 'topic': topic if type(topic) is int else None}, person)
        if response.body.get('outcome') == 'ambiguous':
            lists.start_draft(actor=person, chat=chat, topic=topic if type(topic) is int else None,
                              request={'text': text, 'chat': chat, 'topic': topic if type(topic) is int else None, 'message': context['message']},
                              options=list(cast(list[dict[str, Any]], response.body.get('candidates') or [])), key=key)
            return Response(200, {'outcome': 'accepted'})
        return _answer(response, refuse, command)
    list_id = lists.find_by_copy(chat, reply_to, moved=command == 'up') if type(reply_to) is int else None
    if list_id is None:
        return refuse(REPLY_HINT)
    closed = lists.is_closed(list_id)
    if command == 'history':
        # A closed list still sends its history by DM, but gets no 👍 so the frozen copy stays quiet (#849).
        ListHistory(registry).request(list_id=list_id, telegram_id=sender, chat=chat, topic=topic if type(topic) is int else None,
                                      message=message if type(message) is int and not closed else None, key=key)
        return Response(200, {'outcome': 'accepted'})
    if command != 'copy' and closed:
        return Response(200, {'outcome': 'rejected'})  # A closed list is final: a reply gets no 👍 and no line.
    if command == 'up':
        return _answer(api._dispatch(api.routes['/v1/list/up'], {**context, 'list_id': list_id, 'topic': topic if type(topic) is int else None}, person), refuse, command)
    if command == 'add':
        if not text.strip():
            return refuse(_USAGE['add'])
        return _answer(api._dispatch(api.routes['/v1/list/add'], {**context, 'list_id': list_id, 'text': text}, person), refuse, command)
    if command == 'close':
        return _answer(api._dispatch(api.routes['/v1/list/close'], {**context, 'list_id': list_id}, person), refuse, command)
    if command == 'copy':
        return _answer(api._dispatch(api.routes['/v1/list/copy'], {**context, 'list_id': list_id, 'topic': topic if type(topic) is int else None}, person), refuse, command)
    if command == 'owner':
        mention = text.strip().split(maxsplit=1)[0] if text.strip() else ''
        if not mention:
            return refuse(_USAGE['owner'])
        new_owner = api._vendor_person(mention)
        if new_owner is None:
            return refuse('/owner: No Person matches that mention.')
        return _answer(api._dispatch(api.routes['/v1/list/owner'], {**context, 'list_id': list_id, 'owner': new_owner}, person), refuse, command)
    if command == 'tl':
        started = lists.start_tl(actor=person, chat=chat, topic=topic if type(topic) is int else None, list_id=list_id, key=key,
                                           message=context['message'])
        return refuse(f'/tl: {started.reason}') if isinstance(started, Refused) else Response(200, {'outcome': 'accepted'})
    if command == 'tloff':
        return _answer(api._dispatch(api.routes['/v1/list/detach'], {**context, 'list_id': list_id}, person), refuse, command)
    if command in _SYNC_ROUTES:
        thread = topic if type(topic) is int else None
        request: dict[str, Any] = {'actor': person, 'chat': chat, 'topic': thread, 'list_id': list_id, 'key': key, 'command': command, 'message': context['message']}
        with _SYNC_COMMAND:
            asked = lists.sync_mac_asked(**request)
            if isinstance(asked, Refused):
                return refuse(f'/{command}: {asked.reason}')
            if asked:  # the buttons answer it, however many Macs are open now
                return Response(200, {'outcome': 'accepted'})
            response = api._dispatch(api.routes[_SYNC_ROUTES[command]], {**context, 'list_id': list_id, 'topic': thread}, person)
            choices = response.body.get('choices')
            if response.body.get('outcome') == 'needs_person' and choices:  # more than one Mac has the Project open
                saved = lists.ask_sync_mac(**request, choices=cast(list[dict[str, str]], choices))
                if saved is not None:
                    return refuse(f'/{command}: {saved.reason}')
                return Response(200, {'outcome': 'accepted'})
        return _answer(response, refuse, command)
    numbers = parse_numbers(text)
    if numbers is None:
        return refuse(_USAGE[command])
    verb = {'done': 'tick', 'undo': 'untick', 'drop': 'drop'}[command]
    return _answer(api._dispatch(api.routes[f'/v1/list/{verb}'], {**context, 'list_id': list_id, 'numbers': numbers}, person), refuse, command)


def handle_menu_tap(api: VerbAPI, data: str, person: str) -> Response:
    """A Project button on `/lists`: show that Project's lists in the same message. Only the Person who typed `/lists` may tap."""
    parts = data.split(':')
    if len(parts) != 3 or not parts[2].isdigit():
        return Response(200, {'outcome': 'rejected'})
    picked = Lists(api.people.registry).pick_menu_project(parts[1], int(parts[2]), person)
    return Response(200, {'outcome': 'accepted' if picked else 'rejected'})


def handle_destination_tap(api: VerbAPI, data: str, person: str, key: object) -> Response:
    """A Deliverable button: make the list the Person asked for, on the Deliverable they tapped. Only the Person who typed `/list` may tap."""
    parts = data.split(':')
    if len(parts) != 3 or not parts[2].isdigit() or not isinstance(key, str) or not key:
        return Response(200, {'outcome': 'rejected'})
    lists = Lists(api.people.registry)
    taken = lists.take_draft(parts[1], int(parts[2]), person)
    if taken is None:
        return Response(200, {'outcome': 'rejected'})
    request, option = taken
    response = api._dispatch(api.routes['/v1/list/make'], {**request, 'deliverable': option['deliverable'], 'idempotency_key': key}, person)
    if response.body.get('outcome') != 'done':
        return api._refused_command(request['chat'], request['topic'], key, f"/list: {response.body.get('reason') or 'refused'}")
    lists.finish_draft(parts[1])
    return Response(200, {'outcome': 'accepted'})


def handle_timeline_tap(api: VerbAPI, data: str, person: str, key: object) -> Response:
    """A `/tl` button. A Timeline button queues the read of its markers on the Mac with the Project open (only the Person who typed `/tl`
    may tap, once); with no such Mac it is refused at once in the chat, with several a Mac button queues it there. A color button imports
    the markers of that color through the `list import` verb."""
    prefix = next(p for p in (TIMELINE_PREFIX, HOST_PREFIX, COLOR_PREFIX) if data.startswith(p))
    parts = data.removeprefix(prefix).split(':')
    if len(parts) != 2 or not parts[1].isdigit() or not isinstance(key, str) or not key:
        return Response(200, {'outcome': 'rejected'})
    lists = Lists(api.people.registry)
    if prefix == TIMELINE_PREFIX:
        timeline = lists.pick_timeline(parts[0], int(parts[1]), person)
        if isinstance(timeline, Refused):
            chat = lists.read_chat(parts[0])
            return api._refused_command(chat[0] if chat else None, chat[1] if chat else None, key, f'/tl: {timeline.reason}')
        return Response(200, {'outcome': 'accepted' if timeline else 'rejected'})
    if prefix == HOST_PREFIX:
        return Response(200, {'outcome': 'accepted' if lists.pick_mac(parts[0], int(parts[1]), person) else 'rejected'})
    picked = lists.read_color(parts[0], int(parts[1]), person)
    if picked is None:
        return Response(200, {'outcome': 'rejected'})
    response = api._dispatch(api.routes['/v1/list/import'], {'list_id': picked[0], 'read': parts[0], 'color': picked[1], 'idempotency_key': key}, person)
    return Response(200, {'outcome': 'accepted' if response.body.get('outcome') == 'done' else 'rejected'})


def handle_sync_host_tap(api: VerbAPI, data: str, person: str, key: object) -> Response:
    """A Mac button of `/tlsync` or `/sync`: call the verb again with that `host`, once. Only the Person who typed the command may tap."""
    parts = data.removeprefix(SYNC_HOST_PREFIX).split(':')
    if len(parts) != 2 or not parts[1].isdigit() or not isinstance(key, str) or not key:
        return Response(200, {'outcome': 'rejected'})
    with _SYNC_TAP:
        lists = Lists(api.people.registry)
        picked = lists.claim_sync_mac(parts[0], int(parts[1]), person, key)
        if picked is None or isinstance(picked, bool):
            return Response(200, {'outcome': 'accepted' if picked else 'rejected'})
        if 'refused' in picked:
            return api._refused_command(picked['chat'], picked['topic'], key, f"/{picked['command']}: {picked['refused']}")
        values = {'list_id': picked['list_id'], 'host': picked['host'], 'chat': picked['chat'], 'topic': picked['topic'], 'message': picked['message'],
                  'idempotency_key': f'{key}:mac'}  # the tap's own key is already reserved for the tap
        try:
            response = api._dispatch(api.routes[_SYNC_ROUTES[picked['command']]], values, person)
        except Exception:
            lists.release_sync_mac(parts[0], key)
            raise
        accepted = response.body.get('outcome') == 'done'
        lists.finish_sync_mac(parts[0], key, picked['label'], accepted)
        if not accepted:
            return api._refused_command(picked['chat'], picked['topic'], key, f"/{picked['command']}: {response.body.get('reason') or 'refused'}")
        return Response(200, {'outcome': 'accepted'})


def _answer(response: Response, refuse: Callable[[str], Response], command: str) -> Response:
    if response.body.get('outcome') == 'done':
        return Response(200, {'outcome': 'accepted'})
    return refuse(f"/{command}: {response.body.get('reason') or 'refused'}")
