"""MCP server over the authenticated t6 API (stdio transport).

The `mcp` service and an AI agent without real names get the read verbs. An AI agent with real names also gets the write tools the API
offers it: each previews, and `change__confirm` saves (ADR 0005). The API holds the rules; this module only lists what it offers.
"""
from __future__ import annotations

import json
import math
import os
import secrets
import sys
import tempfile
from importlib.metadata import version
from pathlib import Path
from typing import Any

from t6.client import APIError, Client, Result, Unavailable
from t6.verbs import AI_WRITES_NOTHING, FILE_TEXT_INPUTS, FILE_TEXT_MAX_BYTES, VERBS, Refused, Verb, oversized_file_text

HIDDEN_WRITE_INPUTS = ('confirm', 'idempotency_key', 'force', 'file', 'data_sources', 'registry_db', 'workbook', 'tracker', 'turnover')
"""Inputs a write tool does not offer: t6 keeps the token and the key, an agent forces nothing and sends no path. A tool that saves at once
does offer the key, so that the agent can repeat its call."""

KEY_HELP = 'Leave out for a new change. To repeat a call that got no answer, send the key it returned.'


def _saves_at_once(verb: Verb) -> bool:
    """Whether a write is saved at the call: no Preview and no tap to wait for. `change confirm` is not one: its change ID is its key."""
    return not verb.read_only and verb.noun != 'change' and verb.ai_group != 'tap' and 'confirm' not in verb.input_model.model_fields


class MCPServer:
    def __init__(self, client: Client | None) -> None:
        self.client = client
        if client is not None:
            client.mcp = True
        self.entries = {self._name(v.noun, v.verb): v for v in VERBS if v.read_only}
        self.writes = {self._name(v.noun, v.verb): v for v in VERBS if not v.read_only}

    @staticmethod
    def _name(noun: str, verb: str) -> str:
        return '__'.join((noun, verb)).strip('_').replace(' ', '__')

    def _catalogue(self) -> list[dict[str, Any]] | Unavailable:
        return [] if self.client is None else self.client.catalogue()

    def tools(self) -> list[dict[str, Any]]:
        tools = [{'name': name, 'description': v.description,
                  'inputSchema': v.input_model.model_json_schema()} for name, v in self.entries.items()]
        try:
            catalogue = self._catalogue()
        except APIError:
            catalogue = []
        if isinstance(catalogue, Unavailable):
            return tools  # the reads need no answer from the API to be listed
        offered = {self._name(item['noun'], item['verb']) for item in catalogue if item.get('offered')}
        return tools + [self._write_tool(name, v) for name, v in self.writes.items() if name in offered]

    @staticmethod
    def _write_tool(name: str, verb: Verb) -> dict[str, Any]:
        schema = verb.input_model.model_json_schema()
        at_once = _saves_at_once(verb)
        hidden = [key for key in HIDDEN_WRITE_INPUTS if not (at_once and key == 'idempotency_key')]
        properties = {key: value for key, value in schema.get('properties', {}).items() if key not in hidden}
        required = [key for key in schema.get('required', []) if key not in hidden]
        field = FILE_TEXT_INPUTS.get((verb.noun, verb.verb))
        if field:
            properties[field] = {'type': 'string', 'maxLength': FILE_TEXT_MAX_BYTES,
                                 'description': f'The text of the file, not its path; at most {FILE_TEXT_MAX_BYTES} bytes'}
            if field == 'file_contents' and verb.input_model.model_fields['file'].is_required():
                required.append(field)
        schema['properties'] = properties
        if required:
            schema['required'] = required
        else:
            schema.pop('required', None)
        if 'idempotency_key' in properties:
            properties['idempotency_key'] = {**properties['idempotency_key'], 'description': KEY_HELP}
        if verb.noun == 'change':
            note = ''
        elif (verb.noun, verb.verb) in AI_WRITES_NOTHING:
            note = ' Changes nothing.'
        elif at_once:
            note = ' The change is saved at once: there is no Preview.'
        else:
            note = ' Saves nothing: returns a Preview and a change ID. Save it with change__confirm.'
            if verb.ai_group == 'tap':
                note += ' That asks the Person to confirm with a tap on Telegram; nothing is saved before it.'
        return {'name': name, 'description': f'{verb.description}. {verb.rule}{note}', 'inputSchema': schema}

    def _call(self, verb: Verb, arguments: dict[str, Any]) -> Result:
        """Call the API. A file's text goes through a file of our own, which the client uploads as it does for the `t6` command."""
        if self.client is None:
            raise ValueError('API client is not configured')
        text = arguments.get('file_contents') if FILE_TEXT_INPUTS.get((verb.noun, verb.verb)) == 'file_contents' else None
        if text is None:
            return self.client.call(verb.noun, verb.verb, verb.input_model.model_validate(arguments))
        if not isinstance(text, str):
            raise ValueError('file_contents must be a string')
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'file'
            path.write_text(text, encoding='utf-8')
            return self.client.call(verb.noun, verb.verb, verb.input_model.model_validate({**arguments, 'file': path}))

    def handle(self, request: dict[str, Any]) -> dict[str, Any] | None:
        method = request.get('method')
        if 'id' not in request:
            return None
        response: dict[str, Any] = {'jsonrpc': '2.0', 'id': request['id']}
        try:
            if method == 'initialize':
                result: Any = {'protocolVersion': '2024-11-05', 'capabilities': {'tools': {}},
                               'serverInfo': {'name': 't6', 'version': version('t6')}}
            elif method == 'tools/list':
                result = {'tools': self.tools()}
            elif method == 'tools/call':
                params = request.get('params', {})
                name = params['name']
                entry = self.entries.get(name)
                unreachable: Unavailable | None = None
                if entry is None:
                    entry = self.writes[name]
                    catalogue = self._catalogue()
                    if isinstance(catalogue, Unavailable):
                        unreachable = catalogue
                    elif not any('offered' in item for item in catalogue):
                        raise KeyError(name)  # only an AI agent has write tools; the API names the rule it is refused by
                arguments = params.get('arguments', {})
                if not isinstance(arguments, dict):
                    raise ValueError('Arguments must be an object')
                key: str | None = None
                if _saves_at_once(entry) and 'idempotency_key' in entry.input_model.model_fields:
                    # Made here so that it comes back even when the API gives no answer.
                    key = arguments.get('idempotency_key') or secrets.token_hex(16)
                    arguments = {**arguments, 'idempotency_key': key}
                outcome: Result
                if unreachable is not None:
                    outcome = unreachable
                elif any(k in arguments for k in ('file', 'data_sources', 'registry_db')):
                    outcome = Refused(rule='no local file reads over MCP', reason='Local file paths are not accepted')
                elif refusal := oversized_file_text(entry.noun, entry.verb, arguments):
                    outcome = refusal
                else:
                    try:
                        outcome = self._call(entry, arguments)
                    except APIError as error:
                        if key is None or (error.status is not None and error.status < 500):
                            raise
                        outcome = Unavailable(str(error))  # a server error does not say whether the write was made
                value = {'outcome': 'Unavailable', 'reason': outcome.reason} if isinstance(outcome, Unavailable) else outcome.model_dump(mode='json')
                if key is not None and isinstance(outcome, Unavailable):
                    value['idempotency_key'] = key
                result = {'content': [{'type': 'text', 'text': json.dumps(value)}]}
            else:
                response['error'] = {'code': -32601, 'message': 'Method not found'}
                return response
            response['result'] = result
        except (KeyError, ValueError, TypeError, APIError) as error:
            response['error'] = {'code': -32602, 'message': str(error)}
        return response


def _timeout() -> float:
    """Seconds the API client waits, from T6_MCP_TIMEOUT_SECONDS (default 60); anything but a positive number stops the start."""
    text = os.environ.get('T6_MCP_TIMEOUT_SECONDS', '60')
    try:
        seconds = float(text)
    except ValueError:
        seconds = 0.0
    if not (math.isfinite(seconds) and seconds > 0):
        sys.exit(f'T6_MCP_TIMEOUT_SECONDS must be a positive number of seconds, not {text!r}')
    return seconds


def main() -> None:
    server = MCPServer(Client(mcp=True, timeout=_timeout()))
    for line in sys.stdin:
        try:
            request = json.loads(line)
            response = server.handle(request)
        except (ValueError, TypeError):
            response = {'jsonrpc': '2.0', 'id': None, 'error': {'code': -32700, 'message': 'Parse error'}}
        if response is not None:
            print(json.dumps(response), flush=True)


if __name__ == '__main__':
    main()
