"""MCP server over the authenticated t6 API (stdio transport).

The `mcp` service and an AI agent without real names get the read verbs. An AI agent with real names also gets the write tools the API
offers it: each previews, and `change__confirm` saves (ADR 0005). The API holds the rules; this module only lists what it offers.
"""
from __future__ import annotations

import json
import math
import os
import sys
from importlib.metadata import version
from typing import Any

from t6.client import APIError, Client, Result, Unavailable
from t6.verbs import VERBS, Refused, Verb

HIDDEN_WRITE_INPUTS = ('confirm', 'idempotency_key', 'force', 'file', 'data_sources', 'registry_db')
"""Inputs a write tool does not offer: t6 keeps the token and the key, an agent forces nothing and sends no path."""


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
        schema['properties'] = {key: value for key, value in schema.get('properties', {}).items() if key not in HIDDEN_WRITE_INPUTS}
        note = '' if verb.noun == 'change' else ' Saves nothing: returns a Preview and a change ID. Save it with change__confirm.'
        if verb.ai_group == 'tap':
            note += ' That asks the Person to confirm with a tap on Telegram; nothing is saved before it.'
        return {'name': name, 'description': f'{verb.description}. {verb.rule}{note}', 'inputSchema': schema}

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
                outcome: Result
                if unreachable is not None:
                    outcome = unreachable
                elif any(k in arguments for k in ('file', 'data_sources', 'registry_db')):
                    outcome = Refused(rule='no local file reads over MCP', reason='Local file paths are not accepted')
                else:
                    inputs = entry.input_model.model_validate(arguments)
                    if self.client is None:
                        raise ValueError('API client is not configured')
                    outcome = self.client.call(entry.noun, entry.verb, inputs)
                value = {'outcome': 'Unavailable', 'reason': outcome.reason} if isinstance(outcome, Unavailable) else outcome.model_dump(mode='json')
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
