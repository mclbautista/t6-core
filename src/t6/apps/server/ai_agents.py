"""AI agent secrets (#953, ADR 0005): each maps to the Person the agent acts for, its agent name and its real-names switch."""
from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

SETTING = 'T6_API_AI_AGENT_SECRETS'
_NAME = re.compile(r'[a-z0-9][a-z0-9_-]{0,39}')


@dataclass(frozen=True)
class AIAgent:
    person: str
    agent: str
    real_names: bool = False


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError('Repeated key')
    return value


def ai_agents_from_env(environ: Mapping[str, str]) -> dict[str, AIAgent]:
    """Read `T6_API_AI_AGENT_SECRETS`. A bad entry, a secret that is also in `T6_API_SECRETS` or an agent name used twice for one
    Person raises an error that names only the setting: the value holds secrets."""
    bad = ValueError(f'Invalid {SETTING}')
    try:
        value = json.loads(environ.get(SETTING) or '{}', object_pairs_hook=_unique_keys)
    except ValueError:
        raise bad from None
    if not isinstance(value, dict):
        raise bad
    shared = json.loads(environ.get('T6_API_SECRETS', '{}'))
    agents: dict[str, AIAgent] = {}
    for secret, entry in value.items():
        if (not secret.strip() or not secret.isascii() or secret in shared or not isinstance(entry, dict)
                or not {'person', 'agent'} <= set(entry) <= {'person', 'agent', 'real_names'}):
            raise bad
        person, name, real_names = entry['person'], entry['agent'], entry.get('real_names', False)
        if (not isinstance(person, str) or not person.startswith('t6n_') or not isinstance(name, str) or not _NAME.fullmatch(name)
                or not isinstance(real_names, bool)):
            raise bad
        agents[secret] = AIAgent(person, name, real_names)
    if len({(a.person, a.agent) for a in agents.values()}) != len(agents):
        raise bad
    return agents
