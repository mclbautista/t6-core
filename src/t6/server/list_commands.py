"""The chat side of ad-hoc lists (spec #739): `/list`, `/add`, `/done`, `/undo` and `/history` pushed by the gateway become `list` verb calls.

The gateway pushes each list command from a linked chat to `/tap` as a `command` item with the sender, chat, topic, the
command message id and the id of the message it replies to; it does not gate them by its allow-list. t6 decides here, by
Person. A refusal is one line in the chat and topic of the command. An accepted command answers `accepted`, and the
worker reacts 👍 to the command message once the verb is done (`list_acks`).

The command body is verb input (ADR 0007): `/list` and `/add` text goes to the verb and into the list's own tables, and
nothing else from the message is kept. To add a command, add it to `LIST_COMMANDS` and give it a branch in `handle_command`.
"""
from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any, cast

from t6.domain.list_rules import parse_numbers
from t6.list_history import ListHistory
from t6.lists import Lists
from t6.server.app import Response

if TYPE_CHECKING:
    from t6.server.verbs import VerbAPI

LIST_COMMANDS = frozenset({'list', 'add', 'done', 'undo', 'drop', 'owner', 'close', 'copy', 'up', 'sync', 'history', 'lists', 'tl', 'tlsync', 'tloff'})
"""Every command of the spec. The ones with no branch below answer that they are not available yet."""

DESTINATION_PREFIX = 'list-dest:'
"""Callback data of a Deliverable button: `list-dest:<draft>:<n>`."""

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
}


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
    with registry._transaction() as db:
        linked = db.execute("SELECT 1 FROM chat_links WHERE state = 'active' AND chat_id = ? AND (topic_id IS NULL OR topic_id = ?)", (chat, topic)).fetchone()
        person = db.execute('SELECT id FROM persons WHERE telegram_id = ? AND active = 1', (sender,)).fetchone()
    if not linked:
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
        response = api._dispatch(api.routes['/v1/list/make'], {**context, 'text': text, 'topic': topic if type(topic) is int else None}, person[0])
        if response.body.get('outcome') == 'ambiguous':
            Lists(registry).start_draft(actor=person[0], chat=chat, topic=topic if type(topic) is int else None,
                                        request={'text': text, 'chat': chat, 'topic': topic if type(topic) is int else None, 'message': context['message']},
                                        options=list(cast(list[dict[str, Any]], response.body.get('candidates') or [])), key=key)
            return Response(200, {'outcome': 'accepted'})
        return _answer(response, refuse, command)
    list_id = Lists(registry).find_by_copy(chat, reply_to, moved=command == 'up') if type(reply_to) is int else None
    if list_id is None:
        return refuse('Reply to a list with /add, /done, /undo, /drop, /owner, /close or /copy.')
    if command != 'copy':
        with registry._transaction() as db:
            closed = db.execute("SELECT 1 FROM packages WHERE id = ? AND state = 'closed'", (list_id,)).fetchone()
        if closed:
            return Response(200, {'outcome': 'rejected'})  # A closed list is final: a reply gets no 👍 and no line.
    if command == 'history':
        ListHistory(registry).request(list_id=list_id, telegram_id=sender, chat=chat, topic=topic if type(topic) is int else None,
                                      message=message if type(message) is int else None, key=key)
        return Response(200, {'outcome': 'accepted'})
    if command == 'up':
        return _answer(api._dispatch(api.routes['/v1/list/up'], {**context, 'list_id': list_id, 'topic': topic if type(topic) is int else None}, person[0]), refuse, command)
    if command == 'add':
        if not text.strip():
            return refuse(_USAGE['add'])
        return _answer(api._dispatch(api.routes['/v1/list/add'], {**context, 'list_id': list_id, 'text': text}, person[0]), refuse, command)
    if command == 'close':
        return _answer(api._dispatch(api.routes['/v1/list/close'], {**context, 'list_id': list_id}, person[0]), refuse, command)
    if command == 'copy':
        return _answer(api._dispatch(api.routes['/v1/list/copy'], {**context, 'list_id': list_id, 'topic': topic if type(topic) is int else None}, person[0]), refuse, command)
    if command == 'owner':
        mention = text.strip().split(maxsplit=1)[0] if text.strip() else ''
        if not mention:
            return refuse(_USAGE['owner'])
        new_owner = api._vendor_person(mention)
        if new_owner is None:
            return refuse('/owner: No Person matches that mention.')
        return _answer(api._dispatch(api.routes['/v1/list/owner'], {**context, 'list_id': list_id, 'owner': new_owner}, person[0]), refuse, command)
    numbers = parse_numbers(text)
    if numbers is None:
        return refuse(_USAGE[command])
    verb = {'done': 'tick', 'undo': 'untick', 'drop': 'drop'}[command]
    return _answer(api._dispatch(api.routes[f'/v1/list/{verb}'], {**context, 'list_id': list_id, 'numbers': numbers}, person[0]), refuse, command)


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


def _answer(response: Response, refuse: Callable[[str], Response], command: str) -> Response:
    if response.body.get('outcome') == 'done':
        return Response(200, {'outcome': 'accepted'})
    return refuse(f"/{command}: {response.body.get('reason') or 'refused'}")
