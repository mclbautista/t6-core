"""Agent heartbeats (#858, spec #856 D6, D19): what each Mac's agent last reported, one row per host.

The agent sends `/v1/agent/heartbeat` every 30 s. A heartbeat replaces the host's previous row; `last_seen` is the server clock, never
the agent's. A host whose last heartbeat is more than `UNOBSERVED_SECONDS` old reads as unobserved (`observed: false`), never as idle.

The report: `agent_version`; `adapters`, each `{name, kinds, ready, reason, app_version, mcp_up}` and optionally `reason_code` (the
not-ready reason as a code, #381); `projects`, the open `{resolve: [...], premiere: [...]}` projects; `pause`, `{who, when}` or null;
`current_job`, a job id or null; and optionally `serial`, the Mac's serial number, which ties the host to its Bay (`bay_for_serial`,
ADR 0008 decision 4). The optional keys are kept only when sent, so a heartbeat from an older agent reads as before.
"""
from __future__ import annotations

import json
import sqlite3
from typing import Any

from t6.domain.events import JsonValue
from t6.projects.registry.sqlite import SqliteProjectRegistry
from t6.integrations.resolve.agent_jobs import Forbidden, Invalid, agent_host

UNOBSERVED_SECONDS = 90
_ADAPTER_KEYS = {'name', 'kinds', 'ready', 'reason', 'app_version', 'mcp_up'}
_REPORT_KEYS = {'agent_version', 'adapters', 'projects', 'pause', 'current_job'}
_ADAPTER_OPTIONAL, _REPORT_OPTIONAL = {'reason_code'}, {'serial'}
_APPS = ('resolve', 'premiere')


def _text(value: object, what: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise Invalid(what)
    return value.strip()


def _optional_text(value: object, what: str) -> str | None:
    return None if value is None else _text(value, what)


def _texts(value: object, what: str) -> list[JsonValue]:
    if not isinstance(value, list):
        raise Invalid(what)
    return [_text(item, what) for item in value]


def _flag(value: object, what: str) -> bool:
    if not isinstance(value, bool):
        raise Invalid(what)
    return value


def _adapter(value: object) -> dict[str, JsonValue]:
    if not isinstance(value, dict) or not _ADAPTER_KEYS <= set(value) <= _ADAPTER_KEYS | _ADAPTER_OPTIONAL:
        raise Invalid('each adapter needs ' + ', '.join(sorted(_ADAPTER_KEYS)))
    adapter: dict[str, JsonValue] = {
        'name': _text(value['name'], 'adapter name'), 'kinds': _texts(value['kinds'], 'adapter kinds'),
        'ready': _flag(value['ready'], 'adapter ready'), 'reason': _optional_text(value['reason'], 'adapter reason'),
        'app_version': _optional_text(value['app_version'], 'adapter app_version'), 'mcp_up': _flag(value['mcp_up'], 'adapter mcp_up')}
    if 'reason_code' in value:
        adapter['reason_code'] = _optional_text(value['reason_code'], 'adapter reason_code')
    return adapter


def _report(data: object) -> dict[str, JsonValue]:
    if not isinstance(data, dict) or not _REPORT_KEYS <= set(data) <= _REPORT_KEYS | _REPORT_OPTIONAL:
        raise Invalid('a heartbeat needs ' + ', '.join(sorted(_REPORT_KEYS)))
    adapters, projects, pause, job = data['adapters'], data['projects'], data['pause'], data['current_job']
    if not isinstance(adapters, list):
        raise Invalid('adapters')
    if not isinstance(projects, dict) or set(projects) != set(_APPS):
        raise Invalid('projects needs resolve and premiere')
    if pause is not None and (not isinstance(pause, dict) or set(pause) != {'who', 'when'}):
        raise Invalid('pause is null or {who, when}')
    if job is not None and (not isinstance(job, int) or isinstance(job, bool)):
        raise Invalid('current_job is null or a job id')
    report: dict[str, JsonValue] = {
        'agent_version': _text(data['agent_version'], 'agent_version'), 'adapters': [_adapter(item) for item in adapters],
        'projects': {app: _texts(projects[app], 'projects') for app in _APPS},
        'pause': None if pause is None else {'who': _text(pause['who'], 'pause who'), 'when': _text(pause['when'], 'pause when')},
        'current_job': job}
    if 'serial' in data:
        report['serial'] = _text(data['serial'], 'serial')
    return report


class AgentHeartbeats:
    def __init__(self, registry: SqliteProjectRegistry) -> None:
        self.registry = registry

    def record(self, actor: str, data: object) -> None:
        """Replace the caller's host's heartbeat with `data`, stamped with the server clock. Only an `agent:<host>` identity sends one."""
        host = agent_host(actor)
        if host is None:
            raise Forbidden(actor)
        report = _report(data)
        with self.registry._transaction() as db:
            db.execute('INSERT INTO agent_heartbeats (host, last_seen, report) VALUES (?, ?, ?) '
                       'ON CONFLICT (host) DO UPDATE SET last_seen = excluded.last_seen, report = excluded.report',
                       (host, self.registry._clock(), json.dumps(report)))

    def latest(self, db: sqlite3.Connection | None = None) -> list[dict[str, Any]]:
        """Every host's last heartbeat by host name: `{host, last_seen, observed, **report}`; read in `db` when the caller is in a transaction."""
        if db is not None:
            rows = db.execute('SELECT host, last_seen, report FROM agent_heartbeats ORDER BY host').fetchall()
        else:
            with self.registry._transaction() as own:
                rows = own.execute('SELECT host, last_seen, report FROM agent_heartbeats ORDER BY host').fetchall()
        now = self.registry._clock()
        return [{'host': host, 'last_seen': seen, 'observed': now - seen <= UNOBSERVED_SECONDS, **json.loads(report)} for host, seen, report in rows]

    def get(self, host: str) -> dict[str, Any] | None:
        """The host's last heartbeat, or None when it never sent one."""
        return next((row for row in self.latest() if row['host'] == host), None)
