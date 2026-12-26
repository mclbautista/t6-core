"""Authenticated HTTP boundary for the studio verb catalogue."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import sys
import re
import secrets
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from importlib.metadata import version
from typing import TYPE_CHECKING, Any, Callable, Mapping, Sequence, cast

if TYPE_CHECKING:
    from t6.apps.cli import DataSourceConfig
    from t6.integrations.notion.mirror import MirrorReader
    from t6.integrations.notion.source import NotionSource

from t6.domain.events import JobKind, JsonValue
from urllib.parse import urlsplit

from pydantic import BaseModel, TypeAdapter, ValidationError

from t6.integrations.frameio.project_folders import LocalFrameioQueue, QueueFrameioWriter
from t6.persons.person import AUTO_ACTOR, BAY_SCANNER, SERVICE_PERMISSIONS, SERVICES, People
from t6.integrations.resolve.agent_jobs import agent_host
from t6.apps.server.agent_changes import AgentChanges
from t6.apps.server.agent_taps import APPROVAL_CARD, AgentTaps, previews
from t6.apps.server.ai_agents import AIAgent
from t6.apps.server import crm_cards
from t6.privacy import MaskOptions, Registry as PrivacyRegistry, Session, mask_reply
from t6.apps.server.app import Request, Response, WebhookApp
from t6.apps.server.queue import MAIN_QUEUE
from t6.projects.registry.sqlite import AUDIT_AGENT, _audit
from t6.studios.cards import PREFIX as CRM_CARD_PREFIX
from t6.studios.config import CardSettings
from t6.verbflow import KEY_REUSED
from t6.verbs import (AI_WRITES_NOTHING, VERBS, AgentUsageInput, Done, Outcome, Preview, Refused, Verb, catalogue, invoke, null_fields_of,
                      oversized_file_text)
from t6.vocabulary import PERSON_KINDS

AGENT_ACTIONS = ('claim', 'extend', 'check', 'report', 'fail', 'heartbeat')  # `/v1/agent/<action>`, for `agent:<host>` identities only (#858)


_OUTCOME: TypeAdapter[Outcome] = TypeAdapter(Outcome)
NOT_SAVED = 'Not saved yet. To save it, call change confirm (tool change__confirm) with the change ID.'
NOT_SAVED_TAP = ('Not saved yet. Call change confirm (tool change__confirm) with the change ID: the Person then gets a Telegram card and '
                 'the change is saved only when they tap Confirm.')


def _agent_refusal(entry: Verb, masked: bool) -> Refused | None:
    """Why an AI agent may not call this write verb (ADR 0005); None when it may."""
    if masked:
        return Refused(rule='ai_agent_masked', reason='An AI agent that reads masked names is read-only')
    if entry.ai_group == 'never':
        return Refused(rule='ai_agent_never', reason='This is never done through an AI agent')
    if entry.ai_group == 'tap':
        return None
    if entry.ai_group != 'alone':
        return Refused(rule='ai_agent_not_offered', reason='This is not offered to AI agents')
    return None


# Path inputs that only one verb has, under names that mean something else in other verbs.
_PATHS_OF_ONE_VERB = {('vfxprep', 'read'): ('turnover', 'project_file', 'xml'),
                      **{('vfxprep', name): ('turnover',) for name in ('mark', 'nest', 'rename', 'undo')}}


def _agent_input_refusal(entry: Verb, data: Mapping[str, Any]) -> Refused | None:
    """Why an AI agent may not send these inputs: it sends no path and no data-source settings, only a file's text up to the limit."""
    # Exception (#974, ADR 0005 amendment of 2026-12-24): the `ref` of `media link` may be a NAS folder path. The API saves it and opens
    # nothing, the Person approves it at the tap, and the transcribe worker opens only folders inside its configured shares.
    # Each names a file on the API host, whichever verb takes it.
    paths = ('file', 'data_sources', 'registry_db', 'workbook', 'tracker', *_PATHS_OF_ONE_VERB.get((entry.noun, entry.verb), ()))
    if any(data.get(name) is not None for name in paths):
        return Refused(rule='ai_agent_file_path', reason='An AI agent sends no file path; send the text of the file')
    if data.get('data_sources_contents') is not None:
        return Refused(rule='ai_agent_data_sources', reason='An AI agent sends no data-source settings; the API uses its own')
    return oversized_file_text(entry.noun, entry.verb, data)


def _write_fingerprint(entry: Verb, agent: str, data: Mapping[str, Any]) -> str | None:
    """A hash of what a one-step write asks for, its key left out, so no inputs are stored (ADR 0007); None when the inputs are invalid."""
    try:
        inputs = entry.input_model.model_validate(data)
    except ValidationError:
        return None
    cleared = sorted(name for name in null_fields_of(entry.input_model) & inputs.model_fields_set if getattr(inputs, name) is None)
    asked = [agent, entry.noun, entry.verb, inputs.model_dump(mode='json', exclude={'idempotency_key'}), cleared]
    return hashlib.sha256(json.dumps(asked, sort_keys=True).encode()).hexdigest()


class HostNames:
    """`t6.integrations.resolve.agent_hosts.HostNames` read through the server (#862): `project resolve` for an open Resolve project's name, and the Machine
    name from `machine list` for a host. Each answer is read once per verb call; a read that fails answers None."""

    def __init__(self, api: 'VerbAPI') -> None:
        self.api = api
        self.projects: dict[str, str | None] = {}
        self.machines: list[dict[str, Any]] | None = None

    def project_of(self, resolve_project: str) -> str | None:
        """The Project `project resolve` finds for sure in the Resolve project's name (the last part of `<database>/<folder>/<project>`)."""
        if resolve_project not in self.projects:
            from t6.verbs import ProjectResolveInput
            name, match = resolve_project.rsplit('/', 1)[-1].replace('_', ' '), None  # `EXS_Ep1`: the code must stand as a word
            for in_text in (True, False):  # a Project Code in the name first, then the name itself
                found = self.api._typed_read('project', 'resolve', ProjectResolveInput(text=name, in_text=in_text))
                match = found.result['match'] if isinstance(found, Done) and not found.result['needs_review'] else None
                if match:
                    break
            self.projects[resolve_project] = match.get('t6_id') if match else None
        return self.projects[resolve_project]

    def machine_name(self, host: str) -> str | None:
        """The Bays row's name for the host, matched on its hostname or name as `machine sync` matches them."""
        from t6.bays.fleet.rules import exact_key, match_key
        if self.machines is None:
            listed = self.api._machine('list', None, '')
            self.machines = listed.result['machines'] if isinstance(listed, Done) else []
        for key in (exact_key, match_key):
            found = [m['name'] for m in self.machines if m['name'] and any(key(value) == key(host) for value in (m['hostname'], m['name']) if value)]
            if len(found) == 1:
                return str(found[0])
        return None


class VerbAPI:
    def __init__(self, people: People, queue: Any, secrets: Mapping[str, str],
                 open_notion: Callable[..., Any], tap_app: WebhookApp | None = None,
                 *, llm_service: Any = None, data_sources: Mapping[str, str] | None = None,
                 privacy_registry: PrivacyRegistry | None = None, transcribe_rate: float = 0.4,
                 translate_enabled: bool = False, frameio_timeout: float = 60.0,
                 frameio_queue: Any = None, concern_observe_closes: bool = False,
                 request_log: Callable[[str], None] | None = None, privacy_list: PrivacyList | None = None,
                 notion_source: NotionSource | None = None, mirror: MirrorReader | None = None,
                 server_projects: Callable[[], Sequence[Any]] | None = None,
                 concerns_export: Callable[[str], None] | None = None,
                 ai_agents: Mapping[str, AIAgent] | None = None, crm_cards: CardSettings | None = None) -> None:
        import math
        if not math.isfinite(transcribe_rate) or transcribe_rate < 0:
            raise ValueError('Transcription rate must be finite and non-negative')
        if any(not secret or not (identity.startswith('t6n_') or identity in SERVICES or agent_host(identity))
               for secret, identity in secrets.items()):
            raise ValueError('Each API secret must bind to a Person or named service')
        self.people, self.queue, self.secrets, self.open_notion = people, queue, dict(secrets), open_notion
        self.ai_agents = dict(ai_agents or {})
        self.crm_cards = crm_cards or CardSettings()
        self.agent_taps = AgentTaps(self)
        if tap_app and tap_app._operator:
            tap_app._operator.agent_changes = self.agent_taps
        self._change_locks: dict[str, threading.Lock] = {}  # one confirm of a change at a time
        self._notion_source: NotionSource | None = notion_source
        self._default_notion_source: NotionSource | None = None
        self._mirror: MirrorReader | None = mirror
        self.tap_app = tap_app
        self.llm_service = llm_service
        self.server_projects = server_projects  # the Resolve project server's inventory for `bay drift`; None until it is wired
        self.data_sources = dict(data_sources or {})
        self._privacy_registry, self.privacy_list = privacy_registry, privacy_list
        self.transcribe_rate = transcribe_rate
        self.translate_enabled = translate_enabled
        self.concern_observe_closes = concern_observe_closes
        self.concerns_export = concerns_export  # pushes the Concerns sheet export to the VPS after each autoscan; None is off (#734)
        self.request_log = request_log
        self.frameio = QueueFrameioWriter(frameio_queue or LocalFrameioQueue(queue), timeout=frameio_timeout)  # asks the Frame.io worker; holds no token
        self.routes = {f'/v1/{v.noun}' + ('/' + v.verb.replace(' ', '/') if v.verb else ''): v for v in VERBS}
        for verb in VERBS:
            if verb.noun == 'approval':
                for alias in verb.aliases:
                    self.routes['/v1/' + alias.replace(' ', '/')] = verb

    @property
    def notion_source(self) -> NotionSource:
        """Server-owned `NotionSource` built lazily from `open_notion` and `$T6_NOTION_TOKEN` unless injected."""
        source = getattr(self, '_notion_source', None)
        if source is None:
            from t6.integrations.notion.source import NotionSource
            source = NotionSource(
                lambda: self.open_notion(os.environ.get('T6_NOTION_TOKEN', '')),
                mirror=getattr(self, '_mirror', None),
            )
            self._notion_source = source
            self._default_notion_source = source
        return source

    @notion_source.setter
    def notion_source(self, value: NotionSource | None) -> None:
        self._notion_source = value

    def _has_custom_source(self) -> bool:
        source = getattr(self, '_notion_source', None)
        return source is not None and source is not getattr(self, '_default_notion_source', None)

    def _queue_mirror_refresh(
        self,
        page_id: str | None,
        *,
        data_source_key: str | None = None,
        data_source_id: str | None = None,
    ) -> None:
        if not page_id or not page_id.strip():
            return
        mirror = getattr(self, '_mirror', None) or getattr(getattr(self, '_notion_source', None), '_mirror', None)
        if mirror is None:
            return
        import secrets
        from t6.projects.registry.core import normalize_page_id
        norm = normalize_page_id(page_id)
        if not norm:
            return
        target = self.tap_app._inside if self.tap_app is not None else self.queue
        dedupe_key = f'notion.mirror_refresh:{norm}:{secrets.token_hex(8)}'
        payload: dict[str, JsonValue] = {'page_id': page_id}
        if data_source_key is not None:
            payload['data_source_key'] = data_source_key
        if data_source_id is not None:
            payload['data_source_id'] = data_source_id
        target.submit(MAIN_QUEUE, JobKind.NOTION_MIRROR_REFRESH.value, dedupe_key, payload)

    def _data_gaps(self) -> dict[str, JsonValue]:
        """Projects whose Notion row has no name: the page ids, never a name, for the operator to fix in Notion."""
        token = os.environ.get('T6_NOTION_TOKEN')
        if (not token and not self._has_custom_source()) or not self.data_sources.get('projects'):
            return {}
        from t6.integrations.notion import NotionError
        from t6.integrations.notion.reads import ProjectReader
        try:
            blank = sorted(p.page_id for p in ProjectReader(self.notion_source, self.data_sources['projects']).list() if not p.name.strip())
        except (NotionError, OSError) as error:
            return {'data_gaps': {'unavailable': str(error)}}
        return {'data_gaps': {'projects_without_name': {'count': len(blank), 'page_ids': list(blank)}}}

    @property
    def privacy_registry(self) -> PrivacyRegistry | None:
        return self.privacy_list.current() if self.privacy_list else self._privacy_registry

    @privacy_registry.setter
    def privacy_registry(self, value: PrivacyRegistry | None) -> None:
        self._privacy_registry, self.privacy_list = value, None

    def __call__(self, request: Request) -> Response:
        """Answer a request, write its one request log line (see `request_line`) and, for a verb, its verb-call row; `/health` is neither."""
        path = urlsplit(request.path).path
        if path == '/health':
            return self._handle(request, {})
        seen: dict[str, str] = {}
        started = time.monotonic()
        try:
            response = self._handle(request, seen)
        except Exception:
            self._called(path, seen.get('identity'), Response(500), started, agent=seen.get('agent'))
            raise
        self._called(path, seen.get('identity'), response, started, seen.get('reason_code'), agent=seen.get('agent'))
        return response

    def _called(self, path: str, identity: str | None, response: Response, started: float, reason_code: str | None = None,
                agent: str | None = None) -> None:
        """Write the request log line and, for a verb, the verb-call row (#859): both from the same verb and outcome, once per call."""
        if path in self.routes:
            from t6.apps.ops.verb_calls import VerbCalls
            VerbCalls(self.people.registry).record(*request_outcome(path, response, self.routes, reason_code=reason_code), identity=identity, agent=agent)
        if self.request_log is not None:
            self.request_log(request_line(path, identity, response, time.monotonic() - started, self.routes, reason_code=reason_code, agent=agent))

    def _last_privacy_rebuild(self) -> dict[str, JsonValue] | None:
        from t6.domain.studio_time import MANILA

        with self.people.registry._transaction() as db:
            row = db.execute(
                "SELECT state, result, created_at, run_at FROM internal_jobs "
                "WHERE kind = ? AND state IN ('done', 'failed', 'dead') ORDER BY id DESC LIMIT 1",
                (JobKind.PRIVACY_REGISTRY_REBUILD.value,),
            ).fetchone()
        if row is None:
            return None
        state, raw_result, created_at, run_at = row
        at_ts = max(float(created_at), float(run_at))
        status: JsonValue = 'ok' if state == 'done' else 'failed'
        value: JsonValue = None
        if raw_result:
            try:
                parsed = json.loads(str(raw_result))
            except ValueError:
                value = str(raw_result)
            else:
                if isinstance(parsed, dict) and 'status' in parsed:
                    status = parsed['status']
                    value = parsed.get('value')
                else:
                    value = parsed
        return {
            'at': datetime.fromtimestamp(at_ts, MANILA).isoformat(),
            'status': status,
            'result': value,
        }

    def _handle(self, request: Request, seen: dict[str, str]) -> Response:
        path = urlsplit(request.path).path
        if path == '/health':
            if request.method != 'GET':
                return Response(405)
            with self.people.registry._transaction() as db:
                schema = db.execute('SELECT MAX(version) FROM schema_version').fetchone()[0]
            with self.queue._transaction() as db:
                jobs = dict(db.execute('SELECT state, COUNT(*) FROM jobs GROUP BY state').fetchall())
            privacy_status: JsonValue = None
            if self.privacy_list is not None:
                privacy_status = {**self.privacy_list.status(), 'last_rebuild': self._last_privacy_rebuild()}
            report: dict[str, JsonValue] = {'version': version('t6'), 'schema_version': schema, 'jobs': jobs,
                                            'privacy_registry': privacy_status}
            auth = request.header('authorization')
            supplied = auth[7:] if auth.lower().startswith('bearer ') else ''
            known = [secret for secret, identity in self.secrets.items() if agent_host(identity) is None] + list(self.ai_agents)
            if supplied and any(hmac.compare_digest(secret, supplied) for secret in known):
                report.update(self._data_gaps())  # page ids are for a caller that holds a secret
            return Response(200, report)
        auth = request.header('authorization')
        supplied = auth[7:] if auth.lower().startswith('bearer ') else ''
        ai_agent = next((agent for secret, agent in self.ai_agents.items()
                         if supplied and hmac.compare_digest(secret, supplied)), None)
        actor = ai_agent.person if ai_agent else next((identity for secret, identity in self.secrets.items()
                                                       if supplied and hmac.compare_digest(secret, supplied)), None)
        if actor is None:
            return Response(401, {'error': 'unauthorized'})
        seen['identity'] = actor
        if ai_agent:
            seen['agent'] = ai_agent.agent
            if path != '/v1/commands' and path not in self.routes:
                return Response(403)  # an AI agent secret opens the verb routes, the catalogue and `/health` (ADR 0005)
        # An AI agent reads real names only with its switch on and a Person who may read them.
        ai_masked = ai_agent is not None and not (ai_agent.real_names and self._reads_unmasked(actor))
        if agent_host(actor) is not None and not path.startswith('/v1/agent/'):
            return Response(403)  # an agent identity opens its own routes and nothing else (spec #856 D17)
        if path.startswith('/v1/agent/') and (agent_host(actor) is not None or path.removeprefix('/v1/agent/') in AGENT_ACTIONS):
            return Response(405) if request.method != 'POST' else self._agent_route(path.removeprefix('/v1/agent/'), request, actor)
        if path.startswith('/v1/transcribe/'):
            return self._transcribe_route(path, request, actor)
        if path == '/tap':
            return self._tap(request, actor)
        behalf = request.header('x-telegram-user-id')
        if 'x-telegram-user-id' in request.headers_lower():
            if actor != 'gateway':
                return self.refused('identity', 'Only the gateway may act on behalf of a Telegram user')
            try:
                telegram_id = int(behalf)
            except ValueError:
                return self.refused('identity', 'Invalid Telegram user ID')
            with self.people.registry._transaction() as db:
                row = db.execute('SELECT id FROM persons WHERE telegram_id = ? AND active = 1', (telegram_id,)).fetchone()
            if not row:
                return self.refused('identity', 'No active Person for Telegram user ID')
            actor = row[0]
            seen['identity'] = actor
        if request.header('x-t6-require-unmasked') == '1' and (ai_masked or not self._reads_unmasked(actor)):
            # A masked answer does not say it is masked: a caller that passes names on asks to be stopped instead (#488).
            return self.refused('unmasked', 'The caller asks for real names and has neither operator nor the unmasked grant')
        if path == '/v1/commands':
            if request.method != 'GET':
                return Response(405)
            entries = catalogue()
            if ai_agent:
                offered = {(v.noun, v.verb) for v in self.routes.values() if self._offered(v, ai_masked)}
                for item in entries:
                    item['offered'] = (item['noun'], item['verb']) in offered
            return Response(200, cast(Mapping[str, JsonValue], entries))
        if path == '/v1/admin/media/migrate':
            if request.method != 'POST':
                return Response(405)
            refusal = self.people.authorize(actor, 'admin')
            person = self.people.get(actor)
            if not person or not person['active']:
                return self.refused('person', 'An active Person is required')
            if refusal:
                return Response(200, refusal.model_dump(mode='json'))
            from t6.verbs import MediaMigrateInput
            from t6.deliverables.media import MediaStore
            from t6.integrations.notion import NotionError
            from t6.integrations.notion.media_migration import read_external_links_once_for_migration
            try:
                data = json.loads(request.body)
                if not isinstance(data, dict) or set(data) - {'idempotency_key', 'confirm'}:
                    raise ValueError('Invalid inputs')
                inputs = MediaMigrateInput.model_validate(data)
                key = request.header('idempotency-key')
                if key and inputs.idempotency_key not in (None, key):
                    return self.refused('idempotency_key', 'Conflicting idempotency keys')
                token = os.environ.get('T6_NOTION_TOKEN')
                signing = os.environ.get('T6_PREVIEW_SIGNING_KEY')
                if not self.data_sources.get('external_links'):
                    return self.refused('config', 'There is no External Links source to migrate from')
                if not token and not self._has_custom_source() or not signing:
                    return self.refused('config', 'Notion and preview configuration are required')
                rows = read_external_links_once_for_migration(self.notion_source, self.data_sources['external_links'])
                result = MediaStore(self.people.registry, self.people.tokens).migrate_write(
                    rows, actor=actor, idempotency_key=key or inputs.idempotency_key, confirm=inputs.confirm)
                if self.tap_app:  # the route is outside the verb registry; what follows a verb follows it too
                    self.tap_app.after_verb('admin media', 'migrate', result)
                return Response(200, result.model_dump(mode='json'))
            except (ValueError, KeyError, OSError, NotionError, ValidationError) as error:
                return self.refused('input', str(error))
        entry = self.routes.get(path)
        if entry is None:
            return Response(404)
        if request.method != 'POST':
            return Response(405)
        if ai_agent and not entry.read_only and (refusal := _agent_refusal(entry, ai_masked)):
            return Response(200, refusal.model_dump(mode='json'))
        try:
            data = json.loads(request.body)
            if not isinstance(data, dict):
                raise ValueError('Expected a JSON object')
        except (ValueError, UnicodeDecodeError):
            return Response(422, {'errors': [{'loc': [], 'msg': 'Expected a JSON object'}]})
        if entry.noun == 'approval' and entry.verb == 'request' and path.startswith('/v1/approval/request-'):
            gate = path.removeprefix('/v1/approval/request-')
            if 'gate' in data and data['gate'] != gate:
                return self.refused('gate', 'Gate conflicts with the alias')
            data['gate'] = gate
        if 'actor' in data:
            return self.refused('identity', 'Actor comes from authentication')
        header_key = request.header('idempotency-key')
        if header_key:
            if data.get('idempotency_key') not in (None, header_key):
                return self.refused('idempotency_key', 'Conflicting idempotency keys')
            data['idempotency_key'] = header_key
        if entry.local_only:
            return self.refused('verb', 'This verb currently runs locally')
        if ai_agent and (refusal := _agent_input_refusal(entry, data)):
            return Response(200, refusal.model_dump(mode='json'))
        if ai_agent and entry.noun == 'vfxprep' and entry.verb in ('mark', 'nest', 'rename', 'undo'):
            from t6.deliverables.vfxprep.writes import VfxprepWrites
            writes = VfxprepWrites(self.people.registry, self.people.tokens, self.people)
            data['turnover'] = writes.turnover_of(data.get('package'), data.get('apply_job') if entry.verb == 'undo' else None)
        if ai_agent and (entry.noun, entry.verb) == ('project', 'start') and data.get('job') is not None:
            # The agent reads the plan its Start queued; the token stays with the API.
            read = self._run(entry, data, actor, seen)
            return Response(read.status, {k: v for k, v in read.body.items() if k != 'token'})
        previewing = ai_agent is not None and not entry.read_only and (previews(entry) or entry.ai_group == 'tap')
        if previewing:
            if data.get('confirm') is not None:
                return self.refused('ai_agent_confirm', 'An AI agent confirms with change confirm and the change ID')
            if 'idempotency_key' in entry.input_model.model_fields:
                data['idempotency_key'] = secrets.token_hex(16)  # t6 makes the key at the Preview; the confirm reuses it
            if data.get('force'):
                data['force'] = False  # an AI agent gets an overlap back as a refusal
        if ai_agent and not entry.read_only and not previewing and entry.noun != 'change':
            return self._one_step(entry, data, actor, ai_agent.agent, seen)
        started = self.people.registry._clock()
        response = self._unrun(entry, data, actor) if previewing and not previews(entry) else self._run(entry, data, actor, seen)
        if previewing and ai_agent:
            return self._new_change(entry, data, response, actor, ai_agent.agent, started)
        # An AI agent is masked by its own switch, not by the MCP header.
        if entry.read_only and (ai_masked if ai_agent else self._masked_for(actor, request.header('x-t6-mcp') == '1')):
            return self._mask_mcp(response)
        return response

    def _run(self, entry: Verb, inputs: Mapping[str, Any], actor: str, seen: dict[str, str]) -> Response:
        """Dispatch a verb with its uploaded texts as files; the audit and Activity rows it writes name the calling AI agent."""
        data = dict(inputs)
        # Materialize only the explicitly supported uploaded text fields in an
        # isolated directory; never open a path supplied by an HTTP caller.
        with tempfile.TemporaryDirectory() as directory:
            for name in ('data_sources', 'file'):
                if name not in entry.input_model.model_fields:
                    continue
                contents = data.pop(name + '_contents', None)
                if not isinstance(contents, str):
                    if not entry.input_model.model_fields[name].is_required():
                        data.pop(name, None)  # a path sent by the caller is never opened
                        continue
                    return Response(422, {'errors': [{'loc': [name], 'msg': 'File contents required'}]})
                uploaded = Path(directory) / name
                uploaded.write_text(contents, encoding='utf-8')
                data[name] = str(uploaded)
            if entry.input_model.model_config.get('extra') != 'forbid':
                data.pop('registry_db', None)
            token = AUDIT_AGENT.set(seen.get('agent'))
            try:
                return self._settle_decided(entry, self._dispatch(entry, data, actor, seen=seen))
            finally:
                AUDIT_AGENT.reset(token)

    def _one_step(self, entry: Verb, data: dict[str, Any], actor: str, agent: str, seen: dict[str, str]) -> Response:
        """A write of an AI agent that has no Preview: it is saved at once, answers its idempotency key, and the same call with that key
        returns the first result without writing again."""
        store = AgentChanges(self.people.registry)
        verb = f'{entry.noun} {entry.verb}'
        records = (entry.noun, entry.verb) not in AI_WRITES_NOTHING
        keyed = 'idempotency_key' in entry.input_model.model_fields
        if keyed and data.get('idempotency_key') is None:
            data['idempotency_key'] = secrets.token_hex(16)
        key = data.get('idempotency_key') if keyed else None
        if not isinstance(key, str) or not key.strip():
            response = self._run(entry, data, actor, seen)  # a verb without a key, or a key the verb itself refuses
            if not keyed and records and response.status == 200 and cast(Mapping[str, Any], response.body).get('outcome') == 'done':
                store.record_write(verb=verb, person=actor, agent=agent, key='', ai_group=str(entry.ai_group))
            return response
        fingerprint = _write_fingerprint(entry, agent, data)
        with self._change_locks.setdefault(f'write:{actor}:{key}', threading.Lock()):
            first = store.write_of(actor, key)
            if first and (first.fingerprint != fingerprint or first.result is None):
                return Response(200, Refused(rule='idempotency_key', reason=KEY_REUSED, idempotency_key=key).model_dump(mode='json'))
            # A repeat runs the verb again: its own store answers the first result, after it checks what the Person may do today.
            # `bay stamps refresh` keeps no result and would ask a Mac that has opened the Project since, so it is answered from here.
            if first and verb == 'bay stamps refresh' and self.people.authorize(actor, entry.role) is None:
                return Response(200, json.loads(cast(str, first.result)))
            response = self._run(entry, data, actor, seen)
            if response.status != 200:
                return response
            body = {**cast(Mapping[str, Any], response.body), 'idempotency_key': key}
            if not first and records and body.get('outcome') == 'done':
                store.record_write(verb=verb, person=actor, agent=agent, key=key, ai_group=str(entry.ai_group), fingerprint=fingerprint, result=body)
            return Response(200, body)

    def _offered(self, entry: Verb, masked: bool) -> bool:
        """Whether the verb is a tool for this AI agent; not one that needs a path it may not send, as no call of it could work."""
        needs_path = any(entry.input_model.model_fields[name].is_required() for name in _PATHS_OF_ONE_VERB.get((entry.noun, entry.verb), ()))
        return entry.read_only or (_agent_refusal(entry, masked) is None and not entry.local_only and not needs_path)

    def _unrun(self, entry: Verb, data: Mapping[str, Any], actor: str) -> Response:
        """The Preview of a `tap` verb that has none of its own: the inputs, after the Person's role check. Nothing is run."""
        if entry.role == 'person':  # any active Person, as `invoke` reads this role for the list verbs
            person = self.people.get(actor)
            refusal = None if person and person['active'] else Refused(rule='person', reason='An active Person is required')
        else:
            refusal = self.people.authorize(actor, entry.role)
        if refusal:
            return Response(200, refusal.model_dump(mode='json'))
        try:
            entry.input_model.model_validate(data)
        except ValidationError as error:
            return Response(422, {'errors': cast(JsonValue, error.errors(include_url=False, include_context=False, include_input=False))})
        shown = {name: value for name, value in data.items() if value is not None and name != 'idempotency_key'}
        return Response(200, {'outcome': 'preview', 'plan': shown})

    def _new_change(self, entry: Verb, data: dict[str, Any], response: Response, actor: str, agent: str, created_at: float) -> Response:
        """Keep the Preview of an AI agent's write and answer its change ID in place of the token."""
        tap = entry.ai_group == 'tap'
        body = cast(Mapping[str, Any], response.body)
        result = body.get('result')
        queued = entry.noun == 'transcript' or (entry.noun, entry.verb) == ('project', 'start')  # a worker makes their Preview
        job = result.get('job_id') if queued and body.get('outcome') == 'done' and isinstance(result, Mapping) else None
        if body.get('outcome') != 'preview' and job is None:
            return response
        change = AgentChanges(self.people.registry).create(person=actor, agent=agent, verb=f'{entry.noun} {entry.verb}', inputs=data,
                                                           token=body.get('token'), job_id=job, created_at=created_at, plan=body.get('plan'))
        notice = NOT_SAVED_TAP if tap else NOT_SAVED
        if job is not None:
            read = f'project start, the same project and job {job}' if tap else f'transcript get {job}'
            notice = f'{notice} The plan is being made: read it with {read}.'
        preview = Preview(plan=body.get('plan') if job is None else {'job_id': job}, change=change, notice=notice)
        return Response(200, preview.model_dump(mode='json'))

    def _change(self, verb: str, inputs: Any, actor: str, seen: dict[str, str]) -> Outcome:
        """`change get` and `change confirm`: only the AI agent that previewed a change, for the same Person, reaches it."""
        store = AgentChanges(self.people.registry)
        unknown = Refused(rule='change_unknown', reason='No such change')
        change = store.get(inputs.change)
        if change is None or (change.person, change.agent) != (actor, seen.get('agent')):
            return unknown
        if change.state == 'waiting_for_tap':
            with self.change_lock(change.id):
                self.agent_taps.settle(change.id)  # its Approval may have been decided since
            change = store.get(change.id)
            assert change is not None
        if verb == 'get':
            return Done(result={'change': change.id, 'verb': change.verb, 'state': change.state, 'expires_at': change.expires_at, 'result': change.result})
        with self.change_lock(change.id):
            change = store.get(change.id)
            assert change is not None
            if change.state == 'expired':
                return Refused(rule='change_expired', reason='The change was not confirmed in time; preview it again')
            if change.result is not None:
                return _OUTCOME.validate_python(change.result)
            if change.state == 'waiting_for_tap':
                return self.agent_taps.waiting()
            entry = self.entry_of(change.verb)
            if refusal := _agent_refusal(entry, False):
                return refusal
            if (entry.noun, entry.verb) in APPROVAL_CARD:
                return self.agent_taps.ask_approval(change)
            if entry.ai_group == 'tap':
                return self.agent_taps.ask(change)
            assert change.inputs is not None
            found: Any = None
            token = change.token
            if change.job_id is not None:  # a worker made the Preview: its job holds the token, or why there is none
                found = self._transcripts().result(change.job_id, actor)
                if found is None:
                    return Refused(rule='change_pending', reason=f'The plan is not ready; read it with transcript get {change.job_id}, then confirm')
                token = found.get('token')
            if found is None or found.get('outcome') == 'preview':
                response = self._run(entry, {**change.inputs, 'confirm': token}, actor, seen)
                found = response.body if response.status == 200 else Refused(rule='input', reason='The kept inputs are no longer valid').model_dump(mode='json')
            store.finish(change, dict(found), ai_group=str(entry.ai_group))
            return _OUTCOME.validate_python(found)

    def entry_of(self, verb: str) -> Verb:
        return next(v for v in self.routes.values() if f'{v.noun} {v.verb}' == verb)

    def change_lock(self, change: str) -> threading.Lock:
        return self._change_locks.setdefault(change, threading.Lock())

    def _masked_for(self, actor: str, mcp_header: bool) -> bool:
        """Mask unless the secret is bound to a Person who reads unmasked; the `mcp` service is always masked."""
        if actor in SERVICES:
            return actor == 'mcp' or mcp_header
        return mcp_header and not self._reads_unmasked(actor)

    def _reads_unmasked(self, actor: str) -> bool:
        """`operator` and the `unmasked` grant read real names; `unmasked` opens no write verb."""
        return any(self.people.authorize(actor, role) is None for role in ('operator', 'unmasked'))

    def _mask_mcp(self, response: Response) -> Response:
        if self.privacy_registry is None:
            return self.refused('masking', 'Read privacy registry is not configured')
        session = Session(self.privacy_registry, options=MaskOptions())  # reads hide every registered name, as before
        body: Any = response.body
        if isinstance(person := (body.get('result') or {}).get('person'), dict):
            person.pop('google_email', None)  # an address holds a name that masking need not know
        try:
            return Response(response.status, mask_reply(session, response.body))
        except ValueError:
            return self.refused('masking', 'A client name occurs in an identifier')

    def _settle_decided(self, entry: Verb, response: Response) -> Response:
        """After `approval grant` or `deny`: an AI agent's change may wait for that Approval."""
        body: Any = response.body
        if entry.noun == 'approval' and entry.verb in ('grant', 'deny') and response.status == 200 and body.get('outcome') == 'done':
            self.agent_taps.approval_decided(str(body['result']['approval_id']))
        return response

    def _dispatch(self, entry: Any, data: dict[str, Any], actor: str, seen: dict[str, str] | None = None) -> Response:
        if actor == AUTO_ACTOR:
            refusal = People.auto_refusal(entry.noun)
            if refusal:
                return self.refused(refusal.rule, refusal.reason)
        if actor == BAY_SCANNER:
            refusal = People.scanner_refusal(entry.noun, entry.verb)
            if refusal:
                return self.refused(refusal.rule, refusal.reason)
        outcome: Any
        try:
            inputs = entry.input_model.model_validate(data)
        except ValidationError as error:
            return Response(422, {'errors': cast(JsonValue, error.errors(include_url=False, include_context=False, include_input=False))})
        if entry.noun == 'change':
            person = self.people.get(actor)
            if not person or not person['active']:
                return self.refused('person', 'An active Person is required')
            return Response(200, self._change(entry.verb, inputs, actor, seen or {}).model_dump(mode='json'))
        if (entry.noun, entry.verb) == ('transcript', 'get') and inputs.transcript.isdecimal():
            person = self.people.get(actor)
            if not person or not person['active']:
                return self.refused('person', 'An active Person is required')
            from t6.deliverables.transcript import Forbidden, NotFound
            try:
                value = self._transcripts().result(int(inputs.transcript), actor)
            except (NotFound, Forbidden, KeyError, TypeError):
                return self.refused('job', 'Job not found')
            if value is None:
                return Response(200, Done(result={'job_id': int(inputs.transcript), 'state': 'pending'}).model_dump(mode='json'))
            return Response(200, cast(Mapping[str, JsonValue], value))
        if (entry.noun, entry.verb) in {('transcript', 'create'), ('transcript', 'speakers'), ('transcript', 'translate')}:
            refusal = self.people.authorize(actor, entry.role)
            outcome = refusal or self._transcripts().request(entry.verb, inputs, actor, translate_enabled=self.translate_enabled)
        elif (entry.noun, entry.verb) == ('jo', 'draft'):
            outcome = self.people.authorize(actor, entry.role) or self._jo_draft(inputs, seen)
        elif (entry.noun, entry.verb) == ('project', 'links'):
            outcome = self._project_links(entry, inputs, actor)
        elif (entry.noun, entry.verb) in {('project', 'list'), ('project', 'get'), ('project', 'notes'), ('project', 'notes-history'), ('project', 'flags'), ('project', 'resolve'), ('lead', 'list'), ('crm', 'pipeline'), ('concern', 'list'), ('concern', 'get'), ('jo', 'list'), ('jo', 'find'), ('jo', 'get'), ('person', 'get'), ('person', 'find'), ('person', 'list'), ('camera', 'get'), ('departments', ''), ('standing-cc', ''), ('external-link', 'find'), ('studio', 'notices'), ('deliverable', 'list'), ('deliverable', 'candidates'), ('deliverable', 'get'), ('meeting-notes', 'list'), ('version', 'find'), ('version', 'get')}:
            refusal = self.people.authorize(actor, entry.role)
            if not refusal and (entry.noun, entry.verb) == ('project', 'notes-history') and not self._master_brief(actor) and actor not in self._coordinators(inputs.project):
                refusal = Refused(rule='coordinator', reason="Only Persons with the master brief and the Project's coordinators may read its PM Notes history")
            outcome = refusal or self._typed_read(entry.noun, entry.verb, inputs, seen=seen)
            if isinstance(outcome, Done) and entry.noun in {'project', 'lead', 'concern', 'jo', 'person', 'camera', 'deliverable', 'meeting-notes', 'external-link', 'studio'} and not self._reads_unmasked(actor):
                outcome = self._masked_outcome(outcome)
            if (entry.noun, entry.verb) == ('person', 'get') and isinstance(outcome, Done) and not self.people.authorize(actor, 'admin'):
                address = self.people.google_email(str(outcome.result['person']['t6_id']))
                if address:
                    outcome.result['person']['google_email'] = address
        elif (entry.noun, entry.verb) in {('contact', 'find'), ('contact', 'create')}:
            refusal = self.people.authorize(actor, entry.role)
            if refusal:
                outcome = refusal
            elif entry.verb == 'find':
                outcome = self._contact_find(inputs)
                if isinstance(outcome, Done) and not self._reads_unmasked(actor):
                    outcome = self._masked_outcome(outcome)
            else:
                outcome = self._contact_create(inputs, actor)
        elif entry.noun == 'approval':
            if self.tap_app is None or self.tap_app._operator is None:
                outcome = Refused(rule='config', reason='Operator cards are not configured')
            else:
                self.tap_app._redeliver_cards()
                outcome = invoke(entry, inputs, actor=actor, people=self.people, open_notion=self.open_notion)
                if isinstance(outcome, Done):
                    from t6.approval import Approvals
                    approval = Approvals(self.people.registry, self.people.tokens).get(outcome.result['approval_id'])
                    assert approval is not None
                    if entry.verb == 'request' and approval['state'] == 'requested':
                        action, _ = self.tap_app._operator.offer_approval(approval)
                        self.tap_app._deliver(action.token, action.version)
                    elif entry.verb != 'request':
                        existing_action = self.tap_app._operator.approval_action(approval['id'])
                        if existing_action is not None and existing_action.state != 'done':
                            action = self.tap_app._operator.store.finish(existing_action.token, {'outcome': approval['state']})
                            self.tap_app._deliver(action.token, action.version)
        elif (entry.noun, entry.verb) == ('deliverable', 'deliver'):
            refusal = self.people.authorize(actor, entry.role)
            if refusal:
                outcome = refusal
            else:
                from t6.deliverables.package import PackageStore
                from t6.integrations.notion.package_specs import PackageSpecReader
                from t6.integrations.notion import NotionError
                from t6.apps.cli import TOKEN_VARIABLE
                store = PackageStore(self.people.registry, self.people.tokens)
                try:
                    token = os.environ.get(TOKEN_VARIABLE)
                    source = self.data_sources.get('package_specs')
                    if (token or self._has_custom_source()) and source:
                        store.specs = PackageSpecReader(self.notion_source, source, freshness='live')
                        outcome = store.deliver(inputs.model_dump(exclude={'idempotency_key', 'confirm'}), actor=actor, idempotency_key=inputs.idempotency_key, confirm=inputs.confirm)
                    else:
                        outcome = store.deliver(inputs.model_dump(exclude={'idempotency_key', 'confirm'}), actor=actor, idempotency_key=inputs.idempotency_key, confirm=inputs.confirm)
                except (OSError, ValueError, KeyError, NotionError) as error:
                    outcome = Refused(rule='spec', reason=str(error))
        elif (entry.noun, entry.verb) == ('concern', 'scan'):
            refusal = self.people.authorize(actor, entry.role)
            if refusal:
                outcome = refusal
            elif self.llm_service is None:
                outcome = Refused(rule='config', reason='LLM service is not configured')
            else:
                from t6.verbs import ProjectNotesInput
                from t6.concerns.concern import ConcernStore
                from t6.concerns.scan import ConcernScanner
                from t6.concerns.task import ClassifyRefused, classify
                notes = self._typed_read('project', 'notes', ProjectNotesInput(project=inputs.project)) if inputs.owner in self._coordinators(inputs.project) else Refused(rule='owner', reason='Owner must be a Project coordinator')
                if isinstance(notes, Done):
                    try:
                        ConcernScanner(ConcernStore(self.people.registry, self.people.tokens)).process_notes(inputs.project, inputs.owner, notes.result['lines'], lambda payload: classify(self.llm_service, payload, actor=actor, registry=self.people.registry))
                        outcome = Done(result={'project': inputs.project})
                    except ValueError:
                        outcome = Refused(rule='project', reason='Project and active coordinator are required')
                    except ClassifyRefused as refused:
                        outcome = Refused(rule=refused.rule, reason='llm run refused the classification')
                else:
                    outcome = notes
        elif (entry.noun, entry.verb) == ('llm', 'run'):
            refusal = self.people.authorize(actor, entry.role)
            outcome = refusal or (self.llm_service.run(inputs, actor=actor, registry=self.people.registry) if self.llm_service else Refused(rule='config', reason='LLM service is not configured'))
        elif (entry.noun, entry.verb) == ('llm', 'decide'):
            refusal = self.people.authorize(actor, entry.role)
            outcome = refusal or (self.llm_service.decide(inputs, actor=actor, registry=self.people.registry) if self.llm_service else Refused(rule='config', reason='LLM service is not configured'))
        elif (entry.noun, entry.verb) == ('llm', 'filter'):
            refusal = self.people.authorize(actor, entry.role)
            outcome = refusal or (self.llm_service.filter(inputs, actor=actor, registry=self.people.registry) if self.llm_service else Refused(rule='config', reason='LLM service is not configured'))
        elif entry.noun == 'meeting-notes':
            refusal = self.people.authorize(actor, entry.role)
            outcome = refusal or self._meeting_notes(entry.verb, inputs, actor)
            # The reply holds the note's title and attendee names, so it is masked like `meeting-notes list`.
            if isinstance(outcome, Done) and not self._reads_unmasked(actor):
                outcome = self._masked_outcome(outcome)
        elif (entry.noun, entry.verb) == ('bay', 'scan report'):
            refusal = self.people.authorize(actor, entry.role)
            outcome = refusal or self._bay_scan_report(inputs, actor)
        elif (entry.noun, entry.verb) == ('bay', 'stamps'):
            from t6.bays.stamps import BayStamps
            refusal = self.people.authorize(actor, entry.role)
            outcome = refusal or BayStamps(self.people.registry).read(inputs.project, self._bay_lookup())
            # The reply holds project and timeline names, so it is masked like `bay scan list`.
            if isinstance(outcome, Done) and not self._reads_unmasked(actor):
                outcome = self._masked_outcome(outcome)
        elif (entry.noun, entry.verb) == ('timeline', 'conflicts'):
            from t6.bays.timeline_conflicts import TimelineConflicts
            refusal = self.people.authorize(actor, entry.role)
            outcome = refusal or TimelineConflicts(self.people.registry).read(inputs.project, self._server_project_id)
            # The reply holds project and timeline names, so it is masked like `bay stamps`.
            if isinstance(outcome, Done) and not self._reads_unmasked(actor):
                outcome = self._masked_outcome(outcome)
        elif (entry.noun, entry.verb) == ('bay', 'stamps refresh'):
            from t6.bays.stamps import BayStamps
            refusal = self.people.authorize(actor, entry.role)
            outcome = refusal or BayStamps(self.people.registry).refresh(inputs.project, HostNames(self), inputs.idempotency_key)
        elif (entry.noun, entry.verb) == ('bay', 'drift'):
            refusal = self.people.authorize(actor, entry.role)
            outcome = refusal or self._bay_drift(inputs)
            if isinstance(outcome, Done) and not self._reads_unmasked(actor):
                outcome = self._masked_outcome(outcome)
        elif (entry.noun, entry.verb) == ('bay', 'scan list'):
            outcome = invoke(entry, inputs, actor=actor, people=self.people, open_notion=self.open_notion)
            # The reply holds project names and folder paths, so it is masked like `meeting-notes list`.
            if isinstance(outcome, Done) and not self._reads_unmasked(actor):
                outcome = self._masked_outcome(outcome)
        elif (entry.noun, entry.verb) == ('machine', 'edit'):
            refusal = self.people.authorize(actor, entry.role)
            outcome = refusal or self._machine_edit(inputs, actor)
        elif entry.noun == 'agent':
            outcome = self.people.authorize(actor, entry.role) or self._agent_read(entry.verb, inputs)
        elif entry.noun == 'machine':
            refusal = self.people.authorize(actor, entry.role)
            outcome = refusal or self._machine(entry.verb, inputs, actor)
        elif (entry.noun, entry.verb) == ('camera', 'enrich'):
            refusal = self.people.authorize(actor, entry.role)
            outcome = refusal or self._camera_enrich(inputs, actor)
        elif (entry.noun, entry.verb) == ('person', 'create'):
            refusal = self.people.authorize(actor, entry.role)
            outcome = refusal or self._person_create(inputs, actor)
        elif (entry.noun, entry.verb) == ('jo', 'raise'):
            # The server knows its own Job Orders data source; a caller never uploads one.
            from dataclasses import replace
            from t6.verbs import jo_write
            source = self.data_sources.get('job_orders')
            outcome = invoke(replace(entry, handler=lambda i, o: jo_write(i, o, source)), inputs, actor=actor, people=self.people, open_notion=self.open_notion, notion_source=self.notion_source)
        elif (entry.noun, entry.verb) in {('package', 'prepare'), ('vfxprep', 'prepare')}:
            # The server knows its own data sources; a caller need not upload any.
            from dataclasses import replace
            handler = cast(Callable[..., Outcome], entry.handler)
            outcome = invoke(replace(entry, handler=lambda i, o: handler(i, o, self.data_sources)), inputs, actor=actor, people=self.people, open_notion=self.open_notion, notion_source=self.notion_source)
        elif (entry.noun, entry.verb) == ('person', 'set-telegram') and (page := self._contact_page(inputs.person_id)):
            refusal = self.people.authorize(actor, entry.role)
            outcome = refusal or self._person_set_telegram(inputs, actor, page)
        elif (entry.noun, entry.verb) == ('concern', 'observe'):
            refusal = self.people.authorize(actor, entry.role)
            outcome = refusal or self._concern_observe(inputs, actor)
        elif (entry.noun, entry.verb) == ('concern', 'raise') and inputs.owner is not None and inputs.owner not in self._coordinators(inputs.project):
            outcome = self.people.authorize(actor, entry.role) or Refused(rule='owner', reason='Owner must be a Project coordinator')
        elif entry.handler is None:
            refusal = self.people.authorize(actor, entry.role)
            outcome = refusal or self._legacy_read(entry.noun, entry.verb, inputs, seen=seen)
        elif entry.noun in ('vfxprep', 'timeline') and getattr(inputs, 'host', 'given') is None:
            # A Resolve write without a host: the pick reads `project resolve` and `machine list` through this server (#862, #863).
            from t6.deliverables.vfxprep.verbs import _host_names
            names = _host_names.set(HostNames(self))
            try:
                outcome = invoke(entry, inputs, actor=actor, people=self.people, open_notion=self.open_notion, frameio=self.frameio, notion_source=self.notion_source)
            finally:
                _host_names.reset(names)
        else:
            outcome = invoke(entry, inputs, actor=actor, people=self.people, open_notion=self.open_notion, frameio=self.frameio, notion_source=self.notion_source)
        if entry.noun == 'project' and entry.verb in ('link-chat', 'unlink-chat') and isinstance(outcome, Preview):
            # An AI agent's Approval card goes out when it confirms the change, not at its Preview.
            if self.tap_app and self.tap_app._operator and outcome.plan.get('approval_id') and not (seen or {}).get('agent'):
                from t6.approval import Approvals
                approval = Approvals(self.people.registry, self.people.tokens).get(outcome.plan['approval_id'])
                if approval:
                    action, _ = self.tap_app._operator.offer_approval(approval)
                    self.tap_app._deliver(action.token, action.version)
        if self.tap_app:
            self.tap_app.after_verb(entry.noun, entry.verb, outcome)
        return Response(200, outcome.model_dump(mode='json'))

    def _contact_find(self, inputs: Any) -> Any:
        """A short type-ahead list over the mirror Contacts: names and Telegram handles only."""
        from t6.integrations.notion import NotionError
        from t6.integrations.notion.reads import ContactReader
        source = self.data_sources.get('contacts')
        if not source or (not self._has_custom_source() and 'T6_NOTION_TOKEN' not in os.environ):
            return Refused(rule='config', reason='Contacts are not configured')
        try:
            contacts = ContactReader(self.notion_source, source).list()
        except NotionError as error:
            return Refused(rule='notion', reason=str(error))
        needle = ' '.join(inputs.q.split()).casefold()
        found = [c for c in contacts if c.name.strip() and (not needle or needle in c.name.casefold()
                                                            or needle.lstrip('@') in (c.telegram_handle or '').casefold())]
        found.sort(key=lambda c: (not c.name.casefold().startswith(needle), c.name.casefold()))
        return Done(result={'contacts': [{'page_id': c.page_id, 'name': c.name, 'telegram_handle': c.telegram_handle or None}
                                         for c in found[:inputs.limit]]})

    def _contact_create(self, inputs: Any, actor: str) -> Any:
        """Add a Contact to Notion, marked "Added from Drives". Preview first; a name that already exists is refused."""
        from t6 import verbflow
        from t6.integrations.notion import NotionError
        from t6.integrations.notion.contacts import Contacts
        from t6.integrations.notion.reads import ContactReader
        from t6.integrations.notion.writes import Ambiguous as WriteAmbiguous, Rejected
        name = ' '.join(inputs.name.split())
        if not name:
            return Refused(rule='name', reason='Give a name')
        handle, phone = (inputs.telegram_handle or '').strip().lstrip('@'), (inputs.phone or '').strip()
        source = self.data_sources.get('contacts')
        if not source or (not self._has_custom_source() and 'T6_NOTION_TOKEN' not in os.environ):
            return Refused(rule='config', reason='Contacts are not configured')
        request = verbflow.begin(self.people.tokens, 'contact create', actor,
                                 {'name': name, 'telegram_handle': handle, 'phone': phone}, inputs.idempotency_key, inputs.confirm)
        if isinstance(request, Refused):
            return request
        refresh: str | None = None
        with self.people.registry._transaction() as db:
            settled = verbflow.settle(db, self.people.tokens, request)
            if settled:
                return settled
            try:
                known = {' '.join(c.name.split()).casefold() for c in ContactReader(self.notion_source, source).list()}
            except NotionError as error:
                return Refused(rule='notion', reason=str(error))
            if name.casefold() in known:
                return Refused(rule='duplicate', reason='A Contact with this name already exists')
            if not request.nonce:
                return verbflow.issue(self.people.tokens, request, {'name': name, 'telegram_handle': handle or None,
                                                                    'phone': phone or None, 'note': 'Added from Drives'})[0]
            saved = Contacts(self.notion_source, source).create(name, telegram_handle=handle, phone=phone, note='Added from Drives')
            if isinstance(saved, Rejected):
                return Refused(rule='notion', reason=str(saved))
            if isinstance(saved, WriteAmbiguous):
                return Refused(rule='notion', reason=f'{saved}; check Notion before repeating')
            refresh = saved.page_id
            done = verbflow.finish(db, request, {'contact': {'page_id': saved.page_id, 'name': saved.name,
                                                             'telegram_handle': saved.telegram_handle or None}})
        self._queue_mirror_refresh(refresh, data_source_key='contacts', data_source_id=source)
        return done

    def _masked_outcome(self, outcome: Done) -> Any:
        if self.privacy_registry is None:
            return Refused(rule='masking', reason='Read privacy registry is not configured')
        try:
            return Done(result=mask_reply(Session(self.privacy_registry, options=MaskOptions()), outcome.model_dump(mode='json')['result']))
        except ValueError:
            return Refused(rule='masking', reason='A client name occurs in an identifier')

    def _concern_observe(self, inputs: Any, actor: str) -> Any:
        """Hand the findings of one run to the Concern list; the reply names Concern text, so a caller without real-name access gets it masked."""
        from t6.concerns.concern import ConcernStore
        from t6.concerns.observe import observe
        needs_mask = not self._reads_unmasked(actor)
        if needs_mask and self.privacy_registry is None:
            return Refused(rule='masking', reason='Read privacy registry is not configured')
        mask: Callable[[dict[str, Any]], dict[str, Any]] | None = None
        if needs_mask:
            registry = self.privacy_registry
            assert registry is not None
            mask = lambda result: mask_reply(Session(registry, options=MaskOptions()), json.loads(json.dumps(result)))
        outcome = observe(ConcernStore(self.people.registry, self.people.tokens), inputs.model_dump(), actor=actor, coordinators=self._coordinators, closes=self.concern_observe_closes, mask=mask)
        if isinstance(outcome, Done) and not inputs.dry_run:  # counts only: no text, name or ID
            print('t6.server: concern observe run_date=' + inputs.run_date + ' ' + ' '.join(f'{name}={count}' for name, count in outcome.result['counts'].items()), file=sys.stderr, flush=True)
        return outcome

    def _transcripts(self) -> Any:
        from t6.deliverables.transcript import TranscriptStore
        return TranscriptStore(self.people.registry, self.people.tokens, rate=self.transcribe_rate)

    def _transcribe_route(self, path: str, request: Request, actor: str) -> Response:
        from t6.deliverables.transcript import ClaimLost, Forbidden, Invalid, NotFound
        if request.method != 'POST':
            return Response(405)
        transcripts = self._transcripts()
        try:
            body = json.loads(request.body)
            if not isinstance(body, dict):
                raise ValueError('Expected an object')
            action = path.removeprefix('/v1/transcribe/')
            if action == 'claim':
                if actor != 'transcribe':
                    return Response(403)
                claim = transcripts.claim()
                job = None if claim is None else {'job_id': claim.job_id, 'kind': claim.kind, 'payload': dict(claim.payload), 'dedupe_key': claim.dedupe_key, 'token': claim.token, 'attempt': claim.attempt}
                return Response(200, {'job': cast(JsonValue, job)})
            if action == 'llm':
                if actor != 'transcribe' or not self.translate_enabled or not self.llm_service:
                    return Response(403)
                if not transcripts.holds_translate_lease(body.get('job_id'), body.get('token')) or not isinstance(body.get('text'), str):
                    return Response(403)
                from t6.integrations.transcribe.translate import task_input
                outcome = self.llm_service.run(task_input(body['text']), actor=actor, registry=self.people.registry)
                return Response(200, outcome.model_dump(mode='json'))
            job_id = body.get('job_id')
            if not isinstance(job_id, int):
                return Response(400, {'error': 'job_id required'})
            try:
                if action == 'result':
                    return Response(200, {'result': cast(JsonValue, transcripts.result(job_id, actor))})
                if action == 'extend':
                    transcripts.extend(job_id, body.get('token'), actor)
                elif action == 'fail':
                    transcripts.fail_job(job_id, body.get('token'), actor)
                else:
                    transcripts.report(job_id, body.get('token'), body.get('kind') if action == 'report' else None, body.get('data'), actor)
                return Response(200, {'accepted': True})
            except NotFound:
                return Response(404)
            except Forbidden:
                return Response(403)
            except ClaimLost:
                return Response(409, {'error': 'claim lost'})
            except Invalid as error:
                return Response(400, {'error': error.error}) if error.error else Response(400)
        except (ValueError, KeyError, TypeError):
            return Response(400, {'error': 'invalid request'})

    def _agent_route(self, action: str, request: Request, actor: str) -> Response:
        """The fleet agents' routes (#786, #858): claim (by ready kinds), extend, check, report, fail, heartbeat, at `/v1/agent/*`.
        Only an `agent:<host>` identity is let in, and it sees its own host's jobs only."""
        from t6.integrations.resolve import agent_jobs as agent
        from t6.integrations.resolve.agent_heartbeats import AgentHeartbeats
        if agent.agent_host(actor) is None:
            return Response(403)
        jobs = agent.ResolveAgentJobs(self.people.registry, self._bay_of_serial)
        try:
            body = json.loads(request.body)
            if not isinstance(body, dict):
                raise ValueError('Expected an object')
            if action == 'heartbeat':
                AgentHeartbeats(self.people.registry).record(actor, body)
                return Response(200, {'accepted': True})
            if action == 'claim':
                claim = jobs.claim(actor, body.get('kinds'))
                job = None if claim is None else {'job_id': claim.job_id, 'kind': claim.kind, 'payload': dict(claim.payload), 'dedupe_key': claim.dedupe_key, 'token': claim.token, 'attempt': claim.attempt}
                return Response(200, {'job': cast(JsonValue, job)})
            if action not in AGENT_ACTIONS:
                return Response(404)
            job_id = body.get('job_id')
            if not isinstance(job_id, int):
                return Response(400, {'error': 'job_id required'})
            if action == 'extend':
                jobs.extend(job_id, body.get('token'), actor)
            elif action == 'check':
                jobs.check(job_id, body.get('token'), body.get('state'), actor)
            elif action == 'report':
                jobs.report(job_id, body.get('token'), body.get('data'), actor)
            else:
                jobs.fail(job_id, body.get('token'), body.get('reason'), actor, body.get('data'))
            return Response(200, {'accepted': True})
        except agent.Forbidden:
            return Response(403)
        except agent.NotFound:
            return Response(404)
        except agent.ClaimLost:
            return Response(409, {'error': 'claim lost'})
        except agent.FingerprintMismatch as error:
            return Response(409, {'error': 'fingerprint_mismatch', 'reason': str(error)})
        except agent.Invalid as error:
            return Response(400, {'error': 'invalid request', 'reason': str(error)})
        except (ValueError, KeyError, TypeError):
            return Response(400, {'error': 'invalid request'})

    def _contact_page(self, person_id: str) -> str | None:
        """The Person's active Contacts page, or None for a registry-only Person."""
        person = self.people.get(person_id)
        return next((b['page_id'] for b in person['bindings'] if b['active']), None) if person else None

    def person_name(self, person_id: str) -> str | None:
        """The Person's name in Contacts, or None when there is none to show. For the CRM web app, which names its signed-in Person."""
        from t6.integrations.notion import NotionError
        from t6.integrations.notion.reads import ContactReader
        from t6.projects.registry.core import normalize_page_id
        page, source = self._contact_page(person_id), self.data_sources.get('contacts')
        if not page or not source or (not self._has_custom_source() and 'T6_NOTION_TOKEN' not in os.environ):
            return None
        try:
            contacts = ContactReader(self.notion_source, source).list()
        except NotionError:
            return None
        return next((c.name for c in contacts if normalize_page_id(c.page_id) == normalize_page_id(page)), None)

    def _person_set_telegram(self, inputs: Any, actor: str, page: str) -> Any:
        """Set a Person's Telegram ID on the Contact first, then in the registry.

        Setting the same value twice is harmless, so Notion goes first and the
        registry change (with its audit entry and key) is the commit point.
        Until then a retry with the same key writes the Contact again and
        then commits once. A confirm answers `Ambiguous` when the Contact
        could not be confirmed, and nothing is committed.
        """
        from t6.integrations.notion import NotionError
        from t6.integrations.notion.contacts import Contacts
        from t6.integrations.notion.writes import Rejected, Ambiguous as WriteAmbiguous
        from t6.verbs import Ambiguous
        from uuid import UUID
        values = {'person_id': inputs.person_id, 'telegram_id': inputs.telegram_id}
        key = inputs.idempotency_key

        def write(confirm: str | None) -> Any:
            return self.people.write('set-telegram', values, actor=actor, idempotency_key=key, confirm=confirm)

        if not inputs.confirm or not os.environ.get('T6_PREVIEW_SIGNING_KEY'):
            return write(inputs.confirm)  # the preview, and the refusals, are the registry verb's
        nonce = self.people.tokens.verify(inputs.confirm, 'person set-telegram', actor, {**values, 'idempotency_key': key})
        if isinstance(nonce, Refused):
            return nonce
        registry = self.people.registry
        with registry._transaction() as db:
            committed = db.execute('SELECT 1 FROM verb_requests WHERE idempotency_key = ?', (key,)).fetchone() or db.execute('SELECT 1 FROM used_preview_tokens WHERE nonce = ?', (nonce,)).fetchone()
            holder = None if committed else db.execute('SELECT id FROM persons WHERE active = 1 AND telegram_id = ? AND id != ?', (inputs.telegram_id, inputs.person_id)).fetchone()
        if committed:
            return write(inputs.confirm)  # already committed: replay or refuse as the registry verb does
        if holder:
            return Refused(rule='telegram_id', reason=f'Telegram ID is held by {holder[0]}')
        try:
            if not self._has_custom_source() and 'T6_NOTION_TOKEN' not in os.environ:
                raise KeyError('T6_NOTION_TOKEN')
            saved = Contacts(self.notion_source, self.data_sources['contacts']).set_telegram_user_id(str(UUID(page)) if len(page) == 32 else page, inputs.telegram_id)
        except (ValueError, KeyError, OSError, NotionError) as error:
            return Refused(rule='input', reason=str(error))
        if isinstance(saved, Rejected):
            return Refused(rule='notion', reason=str(saved))
        if isinstance(saved, WriteAmbiguous):
            if saved.page_id:
                self._queue_mirror_refresh(saved.page_id, data_source_key='contacts', data_source_id=self.data_sources['contacts'])
            return Ambiguous(candidates=[{'pending': True, 'reason': str(saved), 'page_id': saved.page_id}])
        self._queue_mirror_refresh(saved.page_id, data_source_key='contacts', data_source_id=self.data_sources['contacts'])
        outcome = write(inputs.confirm)
        if isinstance(outcome, Refused):  # the ID was taken between the check and the commit
            return Ambiguous(candidates=[{'pending': True, 'reason': f'The Contact was updated but the registry refused: {outcome.reason}', 'page_id': page}])
        return outcome

    def _person_create(self, inputs: Any, actor: str) -> Any:
        """Create a Contacts page and register the Person bound to it.

        The page is made once per idempotency key. The key is marked pending
        before Notion is called, so a retry after an unclear failure is
        `Ambiguous` and never a second page.
        """
        import secrets
        from dataclasses import asdict
        from t6.ids import EntityKind, T6Id
        from t6.integrations.notion import NotionError
        from t6.integrations.notion.contacts import Contacts
        from t6.integrations.notion.writes import Rejected, Ambiguous as WriteAmbiguous
        from t6.projects.registry.core import normalize_page_id
        from t6.verbs import Ambiguous
        key = inputs.idempotency_key or secrets.token_hex(16)
        if not os.environ.get('T6_PREVIEW_SIGNING_KEY'):
            return Refused(rule='config', reason='Set T6_PREVIEW_SIGNING_KEY')
        if inputs.confirm and not inputs.idempotency_key:
            return Refused(rule='idempotency_key', reason='Supply the key from the preview')
        name, handle, note = inputs.name.strip(), (inputs.telegram_handle or '').strip().lstrip('@'), (inputs.note or '').strip()
        if not name or inputs.kind not in PERSON_KINDS:
            return Refused(rule='input', reason='A name and valid kind are required')
        values = {'name': name, 'kind': inputs.kind, 'telegram_handle': handle or None, 'telegram_id': inputs.telegram_id, 'note': note or None, 'idempotency_key': key}
        fingerprint = json.dumps({'verb': 'person create', 'actor': actor, **values}, sort_keys=True, separators=(',', ':'))
        nonce = self.people.tokens.verify(inputs.confirm, 'person create', actor, values) if inputs.confirm else None
        if isinstance(nonce, Refused):
            return nonce
        registry = self.people.registry

        def held(db: Any) -> Refused | None:
            holder = db.execute('SELECT id FROM persons WHERE active = 1 AND telegram_id = ?', (inputs.telegram_id,)).fetchone() if inputs.telegram_id is not None else None
            return Refused(rule='telegram_id', reason=f'Telegram ID is held by {holder[0]}') if holder else None

        try:
            source = self.data_sources['contacts']
            if not self._has_custom_source() and 'T6_NOTION_TOKEN' not in os.environ:
                raise KeyError('T6_NOTION_TOKEN')
            with registry._transaction() as db:
                previous = db.execute('SELECT fingerprint, result FROM verb_requests WHERE idempotency_key=?', (key,)).fetchone()
                if previous and previous[0] != fingerprint:
                    return Refused(rule='idempotency_key', reason='Idempotency key was used for a different request')
                if nonce and db.execute('SELECT 1 FROM used_preview_tokens WHERE nonce=?', (nonce,)).fetchone():
                    return Refused(rule='token_used', reason='Preview token has already been used')
                if previous and nonce:
                    db.execute('INSERT INTO used_preview_tokens VALUES (?)', (nonce,))
                    result = json.loads(previous[1])
                    return Ambiguous(candidates=[result]) if result.get('pending') else Done(result=result)
                if not previous:
                    refusal = held(db)
                    if refusal:
                        return refusal
                if nonce is None:
                    return self.people.tokens.create('person create', actor, values, {'action': 'create', **values})
                db.execute('INSERT INTO used_preview_tokens VALUES (?)', (nonce,))
                db.execute('INSERT INTO verb_requests VALUES (?, ?, ?)', (key, fingerprint, json.dumps({'pending': True, 'reason': 'The Contacts page may have been created'})))
            saved = Contacts(self.notion_source, source).create(name, telegram_user_id=inputs.telegram_id, telegram_handle=handle, note=note)
            if isinstance(saved, Rejected):
                # Notion made no page, so the key is free for another try.
                with registry._transaction() as db:
                    db.execute('DELETE FROM verb_requests WHERE idempotency_key=?', (key,))
                return Refused(rule='notion', reason=str(saved))
            if isinstance(saved, WriteAmbiguous):
                if saved.page_id:
                    self._queue_mirror_refresh(saved.page_id, data_source_key='contacts', data_source_id=source)
                pending = {'pending': True, 'reason': str(saved), 'page_id': saved.page_id}
                with registry._transaction() as db:
                    db.execute('UPDATE verb_requests SET result=? WHERE idempotency_key=?', (json.dumps(pending), key))
                return Ambiguous(candidates=[pending])
            self._queue_mirror_refresh(saved.page_id, data_source_key='contacts', data_source_id=source)
            with registry._transaction() as db:
                if held(db):
                    pending = {'pending': True, 'reason': 'The Contacts page was created but the Telegram ID was taken meanwhile; register it with person add', 'page_id': saved.page_id}
                    db.execute('UPDATE verb_requests SET result=? WHERE idempotency_key=?', (json.dumps(pending), key))
                    return Ambiguous(candidates=[pending])
                person_id, now = str(T6Id.mint(EntityKind.PERSON)), registry._clock()
                db.execute('INSERT INTO persons VALUES (?, ?, ?, ?, ?, ?, ?)', (person_id, inputs.kind, '[]', '[]', inputs.telegram_id, 0, 1))
                db.execute("INSERT INTO bindings (system, page_id, project_id, bound_at, active) VALUES ('notion', ?, ?, ?, 1)", (normalize_page_id(saved.page_id), person_id, now))
                _audit(db, person_id, 'person_create', actor, now, None, {'page_id': saved.page_id, 'kind': inputs.kind, 'telegram_id': inputs.telegram_id})
            person = self.people.get(person_id)
            assert person is not None
            item = {**asdict(saved), 't6_id': person_id, **{field: person[field] for field in ('kind', 'departments', 'roles', 'project_roles', 'shift', 'permissions', 'master_brief', 'active')}}
            result = {'person': json.loads(json.dumps(item, default=str))}
            with registry._transaction() as db:
                db.execute('UPDATE verb_requests SET result=? WHERE idempotency_key=?', (json.dumps(result), key))
            return Done(result=result)
        except (ValueError, KeyError, OSError, NotionError) as error:
            return Refused(rule='input', reason=str(error))

    def _meeting_notes(self, verb: str, inputs: Any, actor: str) -> Any:
        """The Meeting Notes write verbs. Each write adds an audit row (the page ID, never the title or text)."""
        from dataclasses import asdict
        from datetime import date, datetime, timedelta, timezone
        from t6.integrations.notion import NotionError
        from t6.integrations.notion.meeting_notes import MeetingNotes, note_from_page
        from t6.integrations.notion.writes import Ambiguous as WriteAmbiguous, Rejected
        from t6.projects.registry import ProjectRefs
        from t6.projects.registry.core import normalize_page_id
        from t6.verbs import Ambiguous
        kinds = ('paragraph', 'heading_1', 'heading_2', 'heading_3', 'bulleted_list_item', 'numbered_list_item', 'to_do', 'toggle')
        registry = self.people.registry
        refs = ProjectRefs(registry)

        def notion_blocks(blocks: list[Any]) -> list[dict[str, Any]]:
            result = []
            for block in blocks:
                if block.kind not in kinds:
                    raise ValueError(f'Unknown block kind {block.kind}; use one of {", ".join(kinds)}')
                parts = [{'type': 'text', 'text': {'content': span.text, **({'link': {'url': span.url}} if span.url else {})},
                          'annotations': {key: getattr(span, key) for key in ('bold', 'italic', 'underline', 'strikethrough', 'code')}} for span in block.spans]
                content: dict[str, Any] = {'rich_text': parts or [{'type': 'text', 'text': {'content': block.text}}]}
                if block.kind == 'to_do':
                    content['checked'] = bool(block.checked)
                if block.children:
                    content['children'] = notion_blocks(block.children)
                result.append({'type': block.kind, block.kind: content})
            return result

        def audit(action: str, page_id: str) -> None:
            with registry._transaction() as db:
                _audit(db, page_id, action, actor, registry._clock(), None, {})

        def done(note: Any) -> Any:
            item = asdict(note)
            item['project_ids'] = [refs.identity(page) or page for page in note.project_ids]
            return Done(result={'meeting_note': item})

        taken = False  # an append's key is taken: Notion may hold the text, whatever fails from here
        try:
            source = self.data_sources['meeting_notes']
            if not self._has_custom_source() and 'T6_NOTION_TOKEN' not in os.environ:
                raise KeyError('T6_NOTION_TOKEN')
            notion = self.notion_source
            notes = MeetingNotes(notion, source)
            if verb == 'create':
                day = date.fromisoformat(inputs.meeting_date)
                pages = []
                for ref in inputs.project_ids:
                    found = refs.pages(ref)
                    if not found:
                        return Refused(rule='project', reason=f'Project {ref} not found')
                    pages.append(found[0])
                saved = notes.create(title=inputs.title, meeting_date=day, project_ids=pages, attendee_ids=inputs.attendee_ids, blocks=notion_blocks(inputs.blocks))
                if isinstance(saved, Rejected):
                    return Refused(rule='notion', reason=str(saved))
                if isinstance(saved, WriteAmbiguous):
                    if saved.page_id:
                        audit('meeting_note_create', saved.page_id)
                        self._queue_mirror_refresh(saved.page_id, data_source_key='meeting_notes', data_source_id=source)
                    return Ambiguous(candidates=[{'pending': True, 'reason': saved.reason, 'page_id': saved.page_id, 'mismatched': list(saved.mismatched)}])
                audit('meeting_note_create', saved.page_id)
                self._queue_mirror_refresh(saved.page_id, data_source_key='meeting_notes', data_source_id=source)
                return done(saved)
            key: str | None = None
            fingerprint = ''
            rendered: list[dict[str, Any]] = []
            if verb == 'append':
                key = inputs.idempotency_key
                if key is not None and not key.strip():
                    return Refused(rule='idempotency_key', reason='A nonblank idempotency key is required')
                rendered = notion_blocks(inputs.blocks)
                if key is not None:
                    fingerprint = json.dumps({'verb': 'meeting-notes append', 'actor': actor, 'note': normalize_page_id(inputs.note), 'blocks': [b.model_dump(mode='json') for b in inputs.blocks]}, sort_keys=True, separators=(',', ':'))
                    with registry._transaction() as db:
                        previous = db.execute('SELECT fingerprint, result FROM verb_requests WHERE idempotency_key = ?', (key,)).fetchone()
                    if previous:
                        if previous[0] != fingerprint:
                            return Refused(rule='idempotency_key', reason='Idempotency key was used for a different request')
                        kept = json.loads(previous[1])
                        if kept.get('pending'):
                            return Refused(rule='unconfirmed', reason='The first call may have written to the note; read the note before appending again')
                        return Done(result=kept)
            page = notion.retrieve_page(inputs.note, freshness='live')
            if normalize_page_id((page.get('parent') or {}).get('data_source_id') or '') != normalize_page_id(source):
                return Refused(rule='input', reason='Not a Meeting Notes page')
            note = note_from_page(page)
            if verb == 'mark-sent':
                if page.get('in_trash') or page.get('archived'):
                    return Refused(rule='sent', reason='The note is in the trash')
                if note.sent_at is not None:
                    return done(note)
                when = inputs.at or datetime.now(timezone(timedelta(hours=8)))
                saved = notes.mark_sent(note.page_id, when)
                if isinstance(saved, Rejected):
                    return Refused(rule='notion', reason=str(saved))
                if isinstance(saved, WriteAmbiguous):
                    self._queue_mirror_refresh(note.page_id, data_source_key='meeting_notes', data_source_id=source)
                    return Ambiguous(candidates=[{'pending': True, 'reason': saved.reason, 'page_id': note.page_id, 'mismatched': list(saved.mismatched)}])
                audit('meeting_note_sent', note.page_id)
                self._queue_mirror_refresh(note.page_id, data_source_key='meeting_notes', data_source_id=source)
                return done(saved)
            if note.sent_at is not None:
                return Refused(rule='sent', reason='The note is already sent')
            if verb == 'trash':
                notes.trash(note.page_id)
                audit('meeting_note_trash', note.page_id)
                self._queue_mirror_refresh(note.page_id, data_source_key='meeting_notes', data_source_id=source)
            else:
                if page.get('in_trash') or page.get('archived'):
                    return Refused(rule='sent', reason='The note is in the trash')
                if key is not None:
                    # Notion is not part of this database's transaction, so the key is taken before the write: a repeat never appends twice.
                    with registry._transaction() as db:
                        db.execute('INSERT INTO verb_requests VALUES (?, ?, ?)', (key, fingerprint, json.dumps({'pending': True})))
                    taken = True
                try:
                    notes.append(note.page_id, rendered)
                except BaseException:
                    audit('meeting_note_append', note.page_id)  # a refused later chunk leaves the earlier ones written
                    self._queue_mirror_refresh(note.page_id, data_source_key='meeting_notes', data_source_id=source)
                    raise
                outcome = done(note_from_page(notion.retrieve_page(note.page_id, freshness='live')))
                with registry._transaction() as db:
                    _audit(db, note.page_id, 'meeting_note_append', actor, registry._clock(), None, {})
                    if key is not None:
                        db.execute('UPDATE verb_requests SET result = ? WHERE idempotency_key = ?', (json.dumps(outcome.model_dump(mode='json')['result']), key))
                self._queue_mirror_refresh(note.page_id, data_source_key='meeting_notes', data_source_id=source)
                return outcome
            return done(note_from_page(notion.retrieve_page(note.page_id, freshness='live')))
        except (ValueError, KeyError, OSError, NotionError) as error:
            if taken:
                return Refused(rule='unconfirmed', reason=f'The note may have been written; read the note before appending again ({error})')
            return Refused(rule='input', reason=str(error))

    def _crm_tap(self, data: str, person: str, telegram_id: int, key: object) -> Response:
        """A Done or Undo button of the 10:00 CRM DM (`crm-done:<entry>:<revision>`): set the reminder's done flag.

        A billing entry can be ticked only by a billing role, which gets it in the DM, or with the `pipeline` permission.
        """
        from t6.studios.config import crm_roles
        from t6.studios.entries import STALE, EntryRefused, LogEntries, Request as EntryRequest
        action, _, rest = data.partition(':')
        entry, _, revision = rest.partition(':')
        if self.people.authorize(person, 'staff') or not revision.isdecimal() or not isinstance(key, str) or not key.strip():
            return Response(200, {'outcome': 'rejected'})
        request = EntryRequest(key, json.dumps({'verb': 'crm tap', 'actor': person, 'data': data}, sort_keys=True, separators=(',', ':')))
        billing = telegram_id in crm_roles(os.environ).billing or self.people.authorize(person, 'pipeline') is None
        try:
            LogEntries(self.people.registry, billing=billing).change(entry, actor=person, source='telegram', seen=int(revision), request=request, button=True,
                                                    done=action == 'crm-done')
        except EntryRefused as error:
            if error.reason == STALE:  # tell the person why nothing changed, in their own DM
                return self._refused_command(telegram_id, None, key, STALE)
            return Response(200, {'outcome': 'rejected'})
        return Response(200, {'outcome': 'accepted'})

    def _project_links(self, entry: Any, inputs: Any, actor: str) -> Any:
        """`project links`: an operator reads any Project; a `project_links` grant reads only what is linked to the chat it names. Never masked here."""
        from dataclasses import replace
        from t6.chat_link import ChatLinks
        role = 'operator'
        if self.people.authorize(actor, role):
            role = 'project_links'
            refusal = self.people.authorize(actor, role)
            if refusal or inputs.chat is None:
                return refusal or Refused(rule='permission', reason='needs a chat')
        if role == 'project_links' and inputs.project is not None and not ChatLinks(self.people.registry, self.people.tokens).is_linked(inputs.project, inputs.chat):
            return Refused(rule='chat_scope', reason='Project is not linked to this chat')
        return invoke(replace(entry, role=role), inputs, actor=actor, people=self.people, open_notion=self.open_notion, notion_source=self.notion_source)

    def _bay_scan_report(self, inputs: Any, actor: str) -> Any:
        """Tie a report to its Bay through the serial and the Bays rows, then keep it as that Bay's latest (`t6.bays.scan`)."""
        from t6.bays.scan import FORMAT_VERSION, BayScans, bay_for_serial
        from t6.bays.fleet import FleetSafetyError
        from t6.integrations.notion import NotionError
        report = inputs.report
        if report.format_version != FORMAT_VERSION:
            return Refused(rule='format_version', reason=f'This t6 reads bay scan report format {FORMAT_VERSION}, not {report.format_version}')
        try:
            machines = self._bays_rows()
        except (ValueError, KeyError, OSError, NotionError, FleetSafetyError) as error:
            return Refused(rule='config', reason=f'The Bays rows cannot be read: {error}')
        scans = BayScans(self.people.registry)
        bay, why = bay_for_serial(report.serial, machines, scans.bound_pages())
        return scans.ingest(report, bay, actor=actor) if bay else Refused(rule='no_bay', reason=why)

    def _bays_rows(self) -> list[Any]:
        """The Bays rows read as Machines (serial and page ID); raises when they cannot be read."""
        from t6.bays.fleet import Fleet
        source = self.data_sources['bays']
        if not self._has_custom_source() and 'T6_NOTION_TOKEN' not in os.environ:
            raise KeyError('T6_NOTION_TOKEN')
        return list(Fleet(self.notion_source, source).machines())

    def _bay_lookup(self) -> Callable[[str], tuple[str | None, str]]:
        """`_bay_of_serial` for many serials: the Bays rows are read once, on the first lookup, so a reply with no lookup reads none."""
        from t6.bays.scan import BayScans, bay_for_serial
        from t6.bays.fleet import FleetSafetyError
        from t6.integrations.notion import NotionError
        read: list[Callable[[str], tuple[str | None, str]]] = []

        def bay_of(serial: str) -> tuple[str | None, str]:
            if not read:
                try:
                    machines, bound = self._bays_rows(), BayScans(self.people.registry).bound_pages()
                    read.append(lambda wanted: bay_for_serial(wanted, machines, bound))
                except (ValueError, KeyError, OSError, NotionError, FleetSafetyError) as error:
                    why = f'The Bays rows cannot be read: {error}'
                    read.append(lambda wanted: (None, why))
            return read[0](serial)
        return bay_of

    def _bay_of_serial(self, serial: str) -> tuple[str | None, str]:
        """The Bay a machine serial belongs to, or why none does: how an agent's `resolve.observe` report is tied to a Bay (ADR 0008 decision 4)."""
        from t6.bays.scan import BayScans, bay_for_serial
        from t6.bays.fleet import FleetSafetyError
        from t6.integrations.notion import NotionError
        try:
            machines = self._bays_rows()
        except (ValueError, KeyError, OSError, NotionError, FleetSafetyError) as error:
            return None, f'The Bays rows cannot be read: {error}'
        return bay_for_serial(serial, machines, BayScans(self.people.registry).bound_pages())

    def _server_project_id(self, ref: str) -> str | None:
        """The project server's project ID for a Resolve-project Media location ref; None when the inventory is not wired, unreadable or has no ID."""
        if self.server_projects is None:
            return None
        try:
            return next((project.uuid for project in self.server_projects() if project.external_id == ref), None)
        except (OSError, ValueError):
            return None

    def _bay_drift(self, inputs: Any) -> Any:
        """Each Bay's last report against the project server's inventory. It reads and compares; nothing is written (`t6.bays.drift`)."""
        from t6.bays.drift import drift
        from t6.bays.scan import BayScans
        from t6.deliverables.media import active_links
        from t6.projects.registry.core import normalize_page_id
        if self.server_projects is None:
            return Refused(rule='config', reason='The project server inventory is not configured')
        links = active_links(self.people.registry, 'resolve-project', 'working')
        only = None
        if inputs.project is not None:
            page = normalize_page_id(inputs.project)
            mine = [link for link in links if inputs.project == link.project_id or page in {normalize_page_id(p) for p in link.pages}]
            if not mine:
                return Refused(rule='project', reason='Project has no Resolve-project Media location')
            only = mine[0].ref
        try:
            inventory = list(self.server_projects())
        except (OSError, ValueError) as error:
            return Refused(rule='config', reason=f'The project server inventory cannot be read: {error}')
        listed = BayScans(self.people.registry).list()
        assert isinstance(listed, Done)
        return Done(result=drift(listed.result['bays'], inventory, {link.ref: link.project_id for link in links}, only))

    def _agent_read(self, verb: str, inputs: BaseModel) -> Any:
        """`agent list`: every host from its last heartbeat (#858). `agent usage`: the verb-call table's weekly counts (#859)."""
        if verb == 'usage':
            from t6.apps.ops.verb_calls import USAGE_WEEKS, VerbCalls
            assert isinstance(inputs, AgentUsageInput)
            calls = VerbCalls(self.people.registry)
            result: dict[str, JsonValue] = {'weeks': USAGE_WEEKS, 'usage': cast(JsonValue, calls.weekly())}
            if inputs.include_outcomes:
                result['by_outcome'] = cast(JsonValue, calls.weekly(by_outcome=True))
            return Done(result=result)
        from t6.domain.studio_time import MANILA
        from t6.integrations.resolve.agent_heartbeats import AgentHeartbeats
        agents = [{**row, 'last_seen': datetime.fromtimestamp(row['last_seen'], MANILA).isoformat()} for row in AgentHeartbeats(self.people.registry).latest()]
        return Done(result={'agents': agents})

    def _machine(self, verb: str, inputs: Any, actor: str) -> Any:
        """`machine list` reads the Bays rows; `machine sync` previews, then on confirm writes the fleet facts (`t6.bays.fleet`)."""
        from dataclasses import asdict
        from t6.bays.fleet import Fleet, FleetSafetyError, MachineFacts
        from t6.integrations.notion import NotionError
        from t6.integrations.notion.writes import Ambiguous as WriteAmbiguous, Rejected
        from t6.verbs import MachineFactChange, MachineFactSkipped, MachineSyncResult
        if not os.environ.get('T6_PREVIEW_SIGNING_KEY') and verb == 'sync':
            return Refused(rule='config', reason='Set T6_PREVIEW_SIGNING_KEY')
        try:
            source = self.data_sources['bays']
            if not self._has_custom_source() and 'T6_NOTION_TOKEN' not in os.environ:
                raise KeyError('T6_NOTION_TOKEN')
            if verb == 'sync':
                values = inputs.model_dump(mode='json', exclude={'confirm'})
                nonce = self.people.tokens.verify(inputs.confirm, 'machine sync', actor, values) if inputs.confirm else None
                if isinstance(nonce, Refused):
                    return nonce
                facts = [MachineFacts(**{**machine.model_dump(exclude={'names'}), 'names': tuple(machine.names)}) for machine in inputs.machines]
                with self.people.registry._transaction() as db:
                    if nonce and db.execute('SELECT 1 FROM used_preview_tokens WHERE nonce=?', (nonce,)).fetchone():
                        return Refused(rule='token_used', reason='Preview token has already been used')
                    if nonce:
                        db.execute('INSERT INTO used_preview_tokens VALUES (?)', (nonce,))
            fleet = Fleet(self.notion_source, source)
            if verb == 'list':
                return Done(result={'machines': [asdict(machine) for machine in fleet.machines()]})
            results = []
            for facts_item, found in zip(facts, fleet.sync(facts, apply=nonce is not None), strict=True):
                written = found.written
                if nonce is not None and found.page_id and written is not None and not isinstance(written, Rejected):
                    self._queue_mirror_refresh(found.page_id, data_source_key='bays', data_source_id=source)
                results.append(MachineSyncResult(
                    name=found.name, status=found.status, page_id=found.page_id,
                    changes=[MachineFactChange(fact=change.fact, old=change.old, new=change.new) for change in found.changes],
                    skipped=[MachineFactSkipped(fact=fact, reason='unknown' if getattr(facts_item, fact) in (None, '') else 'stale') for fact in found.skipped],
                    written=None if written is None else 'rejected' if isinstance(written, Rejected) else 'ambiguous' if isinstance(written, WriteAmbiguous) else 'saved',
                    detail=str(written) if isinstance(written, (Rejected, WriteAmbiguous)) else None))
            plan = {'machines': [result.model_dump(mode='json') for result in results]}
            return self.people.tokens.create('machine sync', actor, values, plan) if nonce is None else Done(result=plan)
        except (ValueError, KeyError, OSError, NotionError, FleetSafetyError) as error:
            return Refused(rule='input', reason=str(error))

    def _machine_edit(self, inputs: Any, actor: str) -> Any:
        """`machine edit` previews each row's old and new values, then on confirm writes them and audits each applied row (`t6.bays.fleet`)."""
        from t6.bays.fleet import Fleet, FleetSafetyError, MachineEdit
        from t6.integrations.notion import NotionError
        from t6.integrations.notion.writes import Ambiguous as WriteAmbiguous, Rejected
        from t6.verbs import MachineEditResult, MachineFactChange
        if not os.environ.get('T6_PREVIEW_SIGNING_KEY'):
            return Refused(rule='config', reason='Set T6_PREVIEW_SIGNING_KEY')
        try:
            source = self.data_sources['bays']
            if not self._has_custom_source() and 'T6_NOTION_TOKEN' not in os.environ:
                raise KeyError('T6_NOTION_TOKEN')
            edits = [MachineEdit(names=tuple(machine.names), values=machine.values) for machine in inputs.machines]  # refuses an unlisted property or a wrong type before any read
            values = inputs.model_dump(mode='json', exclude={'confirm'})
            nonce = self.people.tokens.verify(inputs.confirm, 'machine edit', actor, values) if inputs.confirm else None
            if isinstance(nonce, Refused):
                return nonce
            with self.people.registry._transaction() as db:
                if nonce and db.execute('SELECT 1 FROM used_preview_tokens WHERE nonce=?', (nonce,)).fetchone():
                    return Refused(rule='token_used', reason='Preview token has already been used')
                if nonce:
                    db.execute('INSERT INTO used_preview_tokens VALUES (?)', (nonce,))
            results = []
            for found in Fleet(self.notion_source, source).edit(edits, apply=nonce is not None):
                written = found.written
                results.append(MachineEditResult(
                    name=found.name, status=found.status, page_id=found.page_id,
                    changes=[MachineFactChange(fact=change.fact, old=change.old, new=change.new) for change in found.changes],
                    written=None if written is None else 'rejected' if isinstance(written, Rejected) else 'ambiguous' if isinstance(written, WriteAmbiguous) else 'saved',
                    detail=str(written) if isinstance(written, (Rejected, WriteAmbiguous)) else None))
            if nonce is not None:
                with self.people.registry._transaction() as db:
                    for result in results:
                        if result.written == 'saved' and result.page_id:
                            _audit(db, result.page_id, 'machine_edit', actor, self.people.registry._clock(),
                                   {change.fact: change.old for change in result.changes}, {change.fact: change.new for change in result.changes})
                for result in results:
                    if result.written == 'saved' and result.page_id:
                        self._queue_mirror_refresh(result.page_id, data_source_key='bays', data_source_id=source)
            plan = {'machines': [result.model_dump(mode='json') for result in results]}
            return self.people.tokens.create('machine edit', actor, values, plan) if nonce is None else Done(result=plan)
        except (ValueError, KeyError, OSError, NotionError, FleetSafetyError) as error:
            return Refused(rule='input', reason=str(error))

    def _camera_enrich(self, inputs: Any, actor: str) -> Any:
        import secrets
        from t6.integrations.notion.cameras import get_cameras, validate_update, camera_to_json
        from t6.integrations.notion import NotionError
        from t6.integrations.notion.generated import CamerasRow
        from t6.integrations.notion.writes import update_row, Rejected, Ambiguous as WriteAmbiguous
        from t6.verbs import Ambiguous
        key = inputs.idempotency_key or secrets.token_hex(16)
        if not os.environ.get('T6_PREVIEW_SIGNING_KEY'):
            return Refused(rule='config', reason='Set T6_PREVIEW_SIGNING_KEY')
        if inputs.confirm and not inputs.idempotency_key:
            return Refused(rule='idempotency_key', reason='Supply the key from the preview')
        try:
            fields = validate_update(inputs.fields)
            source = self.data_sources['cameras']
            if not self._has_custom_source() and 'T6_NOTION_TOKEN' not in os.environ:
                raise KeyError('T6_NOTION_TOKEN')
            values = {'page_id': inputs.page_id, 'fields': fields, 'idempotency_key': key}
            fingerprint = json.dumps({'verb': 'camera enrich', 'actor': actor, **values}, sort_keys=True, separators=(',', ':'))
            nonce = self.people.tokens.verify(inputs.confirm, 'camera enrich', actor, values) if inputs.confirm else None
            if isinstance(nonce, Refused):
                return nonce
            with self.people.registry._transaction() as db:
                previous = db.execute('SELECT fingerprint, result FROM verb_requests WHERE idempotency_key=?', (key,)).fetchone()
                if previous and previous[0] != fingerprint:
                    return Refused(rule='idempotency_key', reason='Idempotency key was used for a different request')
                if nonce and db.execute('SELECT 1 FROM used_preview_tokens WHERE nonce=?', (nonce,)).fetchone():
                    return Refused(rule='token_used', reason='Preview token has already been used')
                if previous and nonce:
                    db.execute('INSERT INTO used_preview_tokens VALUES (?)', (nonce,))
                    result = json.loads(previous[1])
                    return Ambiguous(candidates=[result]) if result.get('pending') else Done(result=result)
            notion = self.notion_source
            before = get_cameras(notion, source, page_id=inputs.page_id)[0]
            if nonce is None:
                return self.people.tokens.create('camera enrich', actor, values, {**values, 'before': before})
            with self.people.registry._transaction() as db:
                db.execute('INSERT INTO used_preview_tokens VALUES (?)', (nonce,))
                db.execute('INSERT INTO verb_requests VALUES (?, ?, ?)', (key, fingerprint, json.dumps({'pending': True, 'reason': 'Notion write may have happened'})))
            saved = update_row(notion, CamerasRow, inputs.page_id, fields)
            if isinstance(saved, (Rejected, WriteAmbiguous)):
                if isinstance(saved, WriteAmbiguous):
                    self._queue_mirror_refresh(saved.page_id or inputs.page_id, data_source_key='cameras', data_source_id=source)
                return Ambiguous(candidates=[{'reason': str(saved)}])
            self._queue_mirror_refresh(saved.page_id, data_source_key='cameras', data_source_id=source)
            result = camera_to_json(saved)
            with self.people.registry._transaction() as db:
                db.execute('UPDATE verb_requests SET result=? WHERE idempotency_key=?', (json.dumps(result), key))
                _audit(db, inputs.page_id, 'camera_enrich', actor, self.people.registry._clock(), before, fields)
            return Done(result=result)
        except (ValueError, KeyError, OSError, NotionError) as error:
            return Refused(rule='input', reason=str(error))

    def _vendor_person(self, mention: str) -> str | None:
        """The Person an `/abang` mention names: a t6 ID, or an @handle or name found in Contacts."""
        if mention.startswith('t6n_'):
            return mention
        from t6.apps.cli import TOKEN_VARIABLE
        from t6.lookup import Index, Lookup
        from t6.integrations.notion import NotionError
        from t6.integrations.notion.reads import ContactReader
        from t6.projects.registry.core import normalize_page_id
        token, source = os.environ.get(TOKEN_VARIABLE), self.data_sources.get('contacts')
        if (not token and not self._has_custom_source()) or not source:
            return None
        try:
            found = Lookup(Index(contacts=ContactReader(self.notion_source, source).list())).contact(mention)
        except (NotionError, OSError, ValueError, KeyError):
            return None
        if found.entity is None or found.needs_review:
            return None
        person = self.people.registry.bound_entity('notion', normalize_page_id(found.entity.page_id))
        return person if isinstance(person, str) else None

    def _master_brief(self, actor: str) -> bool:
        """Whether `actor` is an active Person with `master_brief` on."""
        person = self.people.get(actor)
        return bool(person and person['active'] and person['master_brief'])

    def autoscan(self, slot: float) -> bool:
        """One autoscan run for the daily `slot` (#638): archive every Project's PM Notes, then scan them for Concerns.

        Returns True when the run completed; a refused LLM run stops it. Logs counts only, never text."""
        from t6.concerns.concern import ConcernStore
        from t6.concerns.scan import ConcernScanner
        from t6.concerns.task import ClassifyRefused, classify
        from t6.concerns.pm_notes import archive
        from t6.projects.registry import Rotation
        from t6.verbs import ProjectNotesInput
        if self.llm_service is None:
            return False
        projects = self.people.registry.list_projects(Rotation.IN)
        notes: dict[str, list[dict[str, str]]] = {}
        for project in projects:
            read = self._typed_read('project', 'notes', ProjectNotesInput(project=project.id))
            if isinstance(read, Done):
                notes[project.id] = read.result['lines']
                with self.people.registry._transaction() as db:
                    archive(db, project.id, notes[project.id], self.people.registry._clock())
        counts = f'archived={len(notes)}'
        scanned, skipped, changes = 0, 0, {'raised': 0, 'continued': 0, 'announced': 0}
        read_all: set[str] = set()  # the Projects whose every line was read in this run
        for project in projects:
            owners = sorted(self._coordinators(project.id)) if project.id in notes else []
            if not owners:
                skipped += 1  # no coordinator, or the notes could not be read: counted, never silent (#596)
                continue
            owner = owners[0]
            try:
                done = ConcernScanner(ConcernStore(self.people.registry, self.people.tokens)).process_notes(project.id, owner, notes[project.id], lambda payload: classify(self.llm_service, payload, actor=owner, registry=self.people.registry))
                scanned += 1
                if not done['unread']:
                    read_all.add(project.id)
                changes = {name: count + done[name] for name, count in changes.items()}
            except ValueError:
                continue
            except ClassifyRefused as refused:
                print(f't6.server: concern scan stopped: llm run refused rule={refused.rule} {counts} projects={scanned}', file=sys.stderr, flush=True)  # rule only: no text
                return False
        # Pending closes are applied at the end of the run, after every new line was read (#639), and only for the Projects whose lines were all read: every close made before the latest
        # Monday 08:30 Manila, the start of that PSR, on or before the slot. The Monday 21:00 run applies them; a failed run applies
        # nothing, and the next run that completes applies what it left.
        from datetime import timedelta
        from t6.domain.studio_time import MANILA
        day = datetime.fromtimestamp(slot, MANILA)
        psr = (day - timedelta(days=day.weekday())).replace(hour=8, minute=30, second=0, microsecond=0)
        if psr.timestamp() > slot:
            psr -= timedelta(days=7)
        applied = ConcernScanner(ConcernStore(self.people.registry, self.people.tokens)).apply_pending(psr.timestamp(), read_all)
        print(f't6.server: concern scan {counts} projects={scanned} skipped={skipped} ' + ' '.join(f'{name}={count}' for name, count in changes.items()) + f' applied={applied}', file=sys.stderr, flush=True)  # counts only: no text
        self._push_concerns_export()
        return True

    def _push_concerns_export(self) -> None:
        """Build the Concerns sheet export and push it to the VPS (#734). A failure is logged by its type only; it never fails the run."""
        if self.concerns_export is None:
            return
        from t6.concerns.export import concerns_export_csv
        from t6.verbs import PersonListInput, ProjectListInput
        try:
            projects, people = self._typed_read('project', 'list', ProjectListInput()), self._typed_read('person', 'list', PersonListInput())
            if not isinstance(projects, Done) or not isinstance(people, Done):
                raise LookupError('names unavailable')
            self.concerns_export(concerns_export_csv(
                self.people.registry, {p.t6_id: (p.project_code or '', p.name) for p in projects.result['projects'] if p.t6_id},
                {p['t6_id']: p['name'] for p in people.result['people'] if p['t6_id']}))
        except Exception as error:
            print(f't6.server: concerns export push failed: {type(error).__name__}', file=sys.stderr, flush=True)  # the type only: no text

    def _coordinators(self, project_id: str) -> set[str]:
        """The Persons who coordinate a Project: its Notion post coordinators and its t6 coordinator roles."""
        from t6.verbs import ProjectGetInput
        read = self._typed_read('project', 'get', ProjectGetInput(project=project_id))
        if not isinstance(read, Done):
            return set()
        project = read.result['project']
        return set(project.post_coordinator_ids) | {r['person_id'] for r in project.project_roles if r['role'].casefold() in ('coordinator', 'post coordinator', 'post-coordinator')}

    def _jo_draft(self, inputs: Any, seen: dict[str, str] | None) -> Any:
        """`jo draft`: the Project, its next JO number, the assignee and the standing cc, laid out by the formatter."""
        from datetime import date, datetime
        from t6.domain.studio_time import MANILA
        from t6.job_orders.draft import Steps, build_draft, classify_answer, line_deadline, next_number, other_names, parse_line, questions
        from t6.verbs import JoFindInput, JoListInput, PersonFindInput, PersonGetInput, ProjectResolveInput, StandingCcInput

        def read(noun: str, verb: str, request: Any) -> Any:
            return self._typed_read(noun, verb, request, seen=seen)

        try:
            today = date.fromisoformat(inputs.date) if inputs.date else datetime.fromtimestamp(self.people.registry._clock(), MANILA).date()
        except ValueError:
            return Refused(rule='input', reason='date must be YYYY-MM-DD')
        line = parse_line(inputs.line)
        if line is None:
            return Refused(rule='input', reason='Give a line: a Project Code, then the task')
        now = datetime.fromtimestamp(self.people.registry._clock(), MANILA)
        posted_at = datetime.combine(today, now.timetz())
        answered_deadline, answered_purpose = classify_answer(inputs.answer, posted_at)
        stated_deadline = answered_deadline or line_deadline(line.task, posted_at)
        steps = Steps()

        def bundle() -> Any:
            resolved = read('project', 'resolve', ProjectResolveInput(text=line.code))
            if not isinstance(resolved, Done):
                return resolved
            project = resolved.result['match']
            if project is None:
                return Refused(rule='project', reason=f'No Project has the code {line.code}')
            assigned = None
            if line.assignee is None:
                return Refused(rule='person', reason='Say who it is for, as "for <Name>"')
            found = read('person', 'find', PersonFindInput(mention=line.assignee, prefer_telegram=True))
            if not isinstance(found, Done):
                return found
            assigned = found.result['match']
            if assigned is None:
                return Refused(rule='person', reason=f'No Contact matches {line.assignee}')
            ref = project.get('t6_id') or project['page_id']
            orders = read('jo', 'list', JoListInput(project=ref))
            if not isinstance(orders, Done):
                return orders

            def taken(number: int) -> bool:
                match = read('jo', 'find', JoFindInput(project=ref, number=str(number)))
                return isinstance(match, Done) and bool(match.result['job_orders'])

            number, note = next_number([(o.get('number'), o.get('department')) for o in orders.result['job_orders']], taken)
            cc = read('standing-cc', '', StandingCcInput())
            cc_ref = cc.result['standing_cc'] if isinstance(cc, Done) else None
            cc_contact = read('person', 'get', PersonGetInput(person_id=cc_ref)) if cc_ref else None
            cc_handle = cc_contact.result['person'].get('telegram_handle') if isinstance(cc_contact, Done) else None
            return project, assigned, number, note, cc_handle, orders.result['job_orders']

        gathered = steps.run('bundle', bundle)
        if not isinstance(gathered, tuple):
            return gathered
        project, assigned, number, note, cc_handle, past = gathered
        jev: dict[str, Any] = {}
        from t6.job_orders.draft import pick_candidates
        candidates = pick_candidates(line.task, past)
        copied = steps.run('jev_match', lambda: self._jo_match(line, candidates, jev)) if candidates and self.llm_service else None
        lookups: list[str] = []
        extra: dict[str, Any] = {}
        if self.llm_service and not jev.get('failure') and (other_names(line.task, assigned.get('name')) or [o for o in candidates if o is not copied]):
            lookups = steps.run('jev_lookups', lambda: self._jo_lookups(
                line, assigned, candidates, copied, extra, jev, read))
        text, findings = steps.run('formatter', lambda: build_draft(
            line=line, project_code=project.get('project_code') or line.code.upper(), project_title=project['name'],
            number=number, assigned_handle=assigned.get('telegram_handle'), cc_handle=cc_handle, today=today, copied=copied,
            deadline=stated_deadline, purpose=answered_purpose))
        asked = questions(deadline=stated_deadline, purpose=answered_purpose or (copied or {}).get('purpose'))
        report = steps.report()
        if jev:
            report['jev'] = jev
        if extra.get('offered'):
            report['lookups'] = {'count': len(lookups), 'names': lookups, **({'jev': jev['lookups']} if 'lookups' in jev else {}),
                                 **({'failure': jev['lookups_failure']} if 'lookups_failure' in jev else {})}
        return Done(result={'text': text, 'findings': findings, 'number_note': note,
                            'copied_from': copied.get('name') if copied else None, 'questions': asked, 'report': report})

    def _jo_match(self, line: Any, candidates: Sequence[Mapping[str, Any]], jev: dict[str, Any]) -> Mapping[str, Any] | None:
        """The past Job Order Jev marks `match` for the line, or None. Any failure or no Jev gives None: the draft goes on.

        Jev sees only the line's task and each candidate's Task, Purpose and Mode of Transfer, masked
        and with links and passwords withheld. `jev` gets the model, tokens and cost for the run report.
        """
        from t6.job_orders.draft import candidate_text, pick_match
        from t6.integrations.llm.api import LLMDecideInput
        from t6.verbs import Done as _Done

        assert self.llm_service is not None
        try:
            asked = self.llm_service.decide(LLMDecideInput(
                task_name='jo-draft-match-v1', state={'request': line.task},
                question='Is the request the same kind of work as this past Job Order? {candidate}',
                criteria={'match': 'The request is the same kind of work as this past Job Order.',
                          'maybe': 'The request could be the same kind of work, but it is not clear.',
                          'no': 'The request is a different kind of work.'},
                candidates=[candidate_text(o) for o in candidates]), actor='jo-draft', registry=self.people.registry)
        except Exception:  # the draft goes on without a match, whatever went wrong with Jev
            jev['failure'] = 'error'
            return None
        if not isinstance(asked, _Done):
            jev['failure'] = asked.failure or asked.rule
            return None
        out = asked.result
        # Jev replies carry no cost, so it is "unknown".
        jev.update(model=out.model, prompt_tokens=out.tokens['prompt'], completion_tokens=out.tokens['completion'], cost='unknown')
        index = pick_match([a.model_dump() for a in out.answers])
        return candidates[index] if index is not None else None

    def _jo_lookups(self, line: Any, assigned: Mapping[str, Any], candidates: Sequence[Mapping[str, Any]], copied: Mapping[str, Any] | None,
                    extra: dict[str, Any], jev: dict[str, Any], read: Callable[..., Any]) -> list[str]:
        """A second Jev call picks extra lookups, and code runs them right away: `person find` for another name in the
        line, `jo get` for one more past Job Order in full. Their results go in `extra`. Jev failing means no lookups.

        Jev sees the line's task and the closest past Job Order, masked, and never a name to look up.
        Returns the names of the lookups that ran, for the run report.
        """
        from t6.job_orders.draft import candidate_text, other_names
        from t6.integrations.llm.api import LLMDecideInput
        from t6.verbs import Done as _Done, JoGetInput, PersonFindInput

        assert self.llm_service is not None
        names = other_names(line.task, assigned.get('name'))
        more = [o for o in candidates if o is not copied][:1]
        offered = [('person find', 'Find another person named in the request', bool(names)),
                   ('jo get', 'Read one more past Job Order in full', bool(more))]
        offered = [row for row in offered if row[2]]
        extra['offered'] = [name for name, _, _ in offered]
        if not offered:
            return []
        try:
            asked = self.llm_service.decide(LLMDecideInput(
                task_name='jo-draft-lookups-v1',
                state={'request': line.task, 'closest_past_job_order': candidate_text(copied) if copied else '(none)'},
                question='Does drafting this request need this extra lookup? {candidate}',
                criteria={'match': 'Yes, the lookup is needed.', 'maybe': 'It might help.', 'no': 'No, it is not needed.'},
                candidates=[text for _, text, _ in offered]), actor='jo-draft', registry=self.people.registry)
        except Exception:  # no lookups, whatever went wrong with Jev
            jev['lookups_failure'] = 'error'
            return []
        if not isinstance(asked, _Done):
            jev['lookups_failure'] = asked.failure or asked.rule
            return []
        out = asked.result
        jev['lookups'] = dict(model=out.model, prompt_tokens=out.tokens['prompt'], completion_tokens=out.tokens['completion'], cost='unknown')
        ran: list[str] = []
        for (name, _, _), answer in zip(offered, out.answers):
            if answer.choice != 'match':
                continue
            if name == 'person find':
                extra['person'] = read('person', 'find', PersonFindInput(mention=names[0], prefer_telegram=True))
            else:
                ref = more[0].get('t6_id') or more[0].get('page_id')
                extra['past'] = read('jo', 'get', JoGetInput(ref=str(ref)))
            ran.append(name)
        extra['ran'] = ran
        return ran

    def _typed_read(self, noun: str, verb: str, inputs: Any, seen: dict[str, str] | None = None) -> Any:
        def refuse(rule: str, reason: str, code: str) -> Refused:
            if seen is not None:
                seen['reason_code'] = code
            return Refused(rule=rule, reason=reason)

        from datetime import date, datetime
        from dataclasses import asdict, replace
        from t6.integrations.notion import NotionError, last_read_from_mirror
        from t6.integrations.notion.reads import ProjectReader, DeliverableReader, is_live
        from t6.integrations.notion.job_orders import JobOrders
        from t6.integrations.notion.meeting_notes import note_from_page
        from t6.domain.job_order_rules import status_group, is_active, is_done, health_flags, health_name
        from t6.domain import project_rules
        from t6.projects.registry import ProjectRefs, RegistryError
        from t6.projects.registry.core import normalize_page_id
        from t6.apps.cli import TOKEN_VARIABLE
        if (noun, verb) == ('concern', 'list'):
            from t6.concerns.concern import ConcernStore
            if inputs.raise_at_psr == inputs.open:
                return Refused(rule='input', reason='Pass exactly one of raise_at_psr and open')
            concerns = ConcernStore(self.people.registry, self.people.tokens)
            pending = concerns.pending_closes(inputs.project)
            if any(item['close_by'] for item in pending):
                from t6.verbs import PersonListInput
                people = self._typed_read('person', 'list', PersonListInput())
                names = {p['t6_id']: p['name'] for p in people.result['people'] if p['t6_id']} if isinstance(people, Done) else {}
                for item in pending:
                    item['close_by_name'] = names.get(item['close_by']) or (item['close_by'].removeprefix('sheet:') if item['close_by'].startswith('sheet:') else None)  # a sheet close shows the email (#735)
            return Done(result={'concerns': concerns.open_concerns(inputs.project) if inputs.open else concerns.raise_at_psr(inputs.project), 'pending': pending})
        if (noun, verb) == ('project', 'notes-history'):
            from t6.concerns.pm_notes import history
            if self.people.registry.get(inputs.project) is None:
                return refuse('project', 'Project not found', 'not_found')
            with self.people.registry._transaction() as db:
                return Done(result={'lines': history(db, inputs.project)})
        if (noun, verb) == ('concern', 'get'):
            from t6.concerns.concern import ConcernStore
            record = ConcernStore(self.people.registry, self.people.tokens).get(inputs.concern)
            return Done(result={'concern': record}) if record else Refused(rule='concern', reason='Concern not found')
        if noun == 'standing-cc':
            from t6.domain.studio_people import standing_cc
            page = standing_cc()
            return Done(result={'standing_cc': (self.people.registry.bound_entity('notion', page) or page) if page else None})
        if noun == 'version':
            from t6.deliverables.version import VersionStore
            versions = VersionStore(self.people.registry, self.people.tokens)
            if verb == 'get':
                record = versions.get(inputs.version)
                return Done(result={'version': record}) if record else Refused(rule='version', reason='Version not found')
            return Done(result={'version': versions.for_file(inputs.frameio_file)})
        if noun == 'deliverable' and verb != 'candidates':
            from t6.deliverables.deliverable import DeliverableStore
            store = DeliverableStore(self.people.registry, self.people.tokens)
            if verb == 'get':
                record = store.get(inputs.ref)
                return Done(result={'deliverable': record}) if record else Refused(rule='deliverable', reason='Deliverable not found')
            return Done(result={'deliverables': store.list(inputs.project)})
        if noun == 'external-link':
            from t6.deliverables.media import external_link_result
            return Done(result={'link': external_link_result(self.people.registry, inputs.system, inputs.kind, inputs.external_id)})
        if not self._has_custom_source() and not os.environ.get(TOKEN_VARIABLE):
            return Refused(rule='config', reason='Notion token is not configured')
        notion = self.notion_source
        refs = ProjectRefs(self.people.registry)
        def identity(page: str) -> str:
            return self.people.registry.bound_entity('notion', page) or page
        def same_project(a: str | None, b: str) -> bool:
            if refs.same(a, b):
                return True
            return a is not None and refs.identity(a) is None and refs.identity(b) is None and normalize_page_id(a) == normalize_page_id(b)
        def batch_project_results(raw_projects: Sequence[Any]) -> list[Any]:
            if not raw_projects:
                return []
            with self.people.registry._transaction() as db:
                notion_bindings: dict[str, str] = {
                    normalize_page_id(str(row[0])): str(row[1])
                    for row in db.execute("SELECT page_id, project_id FROM bindings WHERE system = 'notion'").fetchall()
                }
                registered_projects: dict[str, tuple[str | None, str]] = {
                    str(row[0]): (None if row[1] is None else str(row[1]), str(row[2]))
                    for row in db.execute('SELECT id, code, rotation FROM projects').fetchall()
                }
                roles_by_project: dict[str, list[dict[str, str]]] = {}
                for proj_id, person_id, role in db.execute(
                    'SELECT project_id, person_id, role FROM project_person_roles ORDER BY project_id, person_id, role'
                ).fetchall():
                    roles_by_project.setdefault(str(proj_id), []).append({'person_id': str(person_id), 'role': str(role)})

            def batch_identity(page: str) -> str:
                key = normalize_page_id(page)
                if not key:
                    raise RegistryError('notion_page_id must not be blank')
                return notion_bindings.get(key) or page

            def ids(pages: tuple[str, ...]) -> tuple[str, ...]:
                return tuple(batch_identity(page) for page in pages)

            batched: list[Any] = []
            for project in raw_projects:
                ref = project.page_id.strip()
                reg_id = ref if ref.startswith('t6p_') else (notion_bindings.get(normalize_page_id(ref)) if ref else None)
                reg_info = registered_projects.get(reg_id) if reg_id is not None else None
                if reg_info is not None:
                    reg_code, reg_rotation = reg_info
                    project = replace(project, t6_id=reg_id, rotation=reg_rotation, project_code=reg_code)
                roles = tuple(roles_by_project.get(project.t6_id, ())) if project.t6_id is not None else ()
                batched.append(
                    replace(
                        project,
                        project_roles=roles,
                        editor_ids=ids(project.editor_ids),
                        assistant_editor_ids=ids(project.assistant_editor_ids),
                        online_editor_ids=ids(project.online_editor_ids),
                        colorist_ids=ids(project.colorist_ids),
                        sound_tech_ids=ids(project.sound_tech_ids),
                        post_coordinator_ids=ids(project.post_coordinator_ids),
                        director_ids=ids(project.director_ids),
                        cinematographer_ids=ids(project.cinematographer_ids),
                        prod_coor_supe_ids=ids(project.prod_coor_supe_ids),
                        lead_owner_ids=ids(project.lead_owner_ids),
                        delegate_producer_ids=ids(project.delegate_producer_ids),
                        line_producer_ids=ids(project.line_producer_ids),
                    )
                )
            return batched
        def read_project(project: Any) -> Any:
            from dataclasses import fields
            from t6.verbs import ReadProject
            group = project_rules.status_gate(project.status)
            return ReadProject(**{f.name: getattr(project, f.name) for f in fields(project)},
                               status_key=project_rules.status_key(project.status), status_group=group.value if group else None,
                               snapshotted=project_rules.is_snapshotted(project.status), missing_roles=project_rules.missing_roles(project),
                               relevant_dates=project_rules.relevant_dates(project.status), health_missing=project_rules.health_missing(project),
                               health_rank=project_rules.health_rank(project.project_health), psr_group=project_rules.psr_group(project),
                               reviewed_every_psr=project_rules.reviewed_every_psr(project), status_unknown=project_rules.status_unknown(project.status))
        def order_result(order: Any) -> dict[str, Any]:
            item = asdict(order)
            group = status_group(order.status)
            item.update(status_group=group.value if group else None, active=is_active(order.status), done=is_done(order.status), health_flags=list(health_flags(order.health)), health_name=health_name(order.health))
            item['t6_id'] = self.people.registry.bound_entity('notion', order.page_id)
            item['project_id'] = refs.identity(order.project_id) or order.project_id
            item['project_ids'] = [refs.identity(page) or page for page in order.project_ids]
            for field in ('assigned_ids', 'cc_ids', 'coordinator_ids', 'deliverable_ids'):
                item[field] = [identity(page) for page in item[field]]
            return item
        try:
            if noun == 'person':
                from t6.integrations.notion.reads import ContactReader
                from t6.apps.cli_studio import _find_contacts
                from uuid import UUID
                contact_reader = ContactReader(notion, self.data_sources['contacts'])
                def contact(c: Any) -> dict[str, Any]:
                    item = asdict(c)
                    item['t6_id'] = self.people.registry.bound_entity('notion', c.page_id)
                    return item
                if verb == 'list':
                    raw_contacts = contact_reader.list()
                    with self.people.registry._transaction() as db:
                        contact_bindings: dict[str, str] = {
                            normalize_page_id(str(row[0])): str(row[1])
                            for row in db.execute("SELECT page_id, project_id FROM bindings WHERE system = 'notion'").fetchall()
                        }
                        kinds: dict[str, str] = (
                            {str(r[0]): str(r[1]) for r in db.execute('SELECT id, kind FROM persons').fetchall()}
                            if inputs.kind
                            else {}
                        )
                        master_briefs = {str(r[0]) for r in db.execute('SELECT id FROM persons WHERE master_brief = 1').fetchall()}
                    people = []
                    for c in raw_contacts:
                        key = normalize_page_id(c.page_id)
                        if not key:
                            raise RegistryError('notion_page_id must not be blank')
                        item = asdict(c)
                        item['t6_id'] = contact_bindings.get(key)
                        item['master_brief'] = item['t6_id'] in master_briefs
                        if (inputs.registered is None or (item['t6_id'] is not None) == inputs.registered) and (
                            inputs.kind is None or kinds.get(item['t6_id'] or '') == inputs.kind
                        ):
                            people.append(item)
                    return Done(result={'people': people})
                if verb == 'find':
                    try:
                        contacts = contact_reader.list()
                        used_mirror = last_read_from_mirror()
                        found_contacts = _find_contacts(contacts, contact, inputs.mention, inputs.mentions, inputs.suggest, inputs.prefer_telegram)
                        missing_match = (
                            any(entry['match'] is None for entry in found_contacts['results'])
                            if 'results' in found_contacts
                            else found_contacts['match'] is None
                        )
                        if used_mirror and missing_match:
                            contacts = contact_reader.list(freshness='live')
                            found_contacts = _find_contacts(contacts, contact, inputs.mention, inputs.mentions, inputs.suggest, inputs.prefer_telegram)
                        return Done(result=found_contacts)
                    except ValueError as error:
                        return Refused(rule='input', reason=str(error))
                person = self.people.get(identity(inputs.person_id))
                page = next((b['page_id'] for b in person['bindings'] if b['active']), None) if person else inputs.person_id
                if not page:
                    return refuse('person', 'Person has no active Contact binding', 'no_binding')
                if len(page) == 32:
                    page = str(UUID(page))
                if (notion.retrieve_page(page).get('parent') or {}).get('data_source_id') != self.data_sources['contacts']:
                    return refuse('person', 'Contact not found', 'not_found')
                item = contact(contact_reader.get(page))
                if person:
                    item.update({key: person[key] for key in ('kind', 'departments', 'roles', 'project_roles', 'shift', 'permissions', 'master_brief', 'active')})
                return Done(result={'person': item})
            if noun == 'studio':
                source = notion.retrieve_data_source(self.data_sources['projects'])
                runs = [{'text': part.get('plain_text', (part.get('text') or {}).get('content', '')),
                         'bold': bool((part.get('annotations') or {}).get('bold'))}
                        for part in source.get('description') or []]
                return Done(result={'description': ''.join(run['text'] for run in runs), 'runs': runs})
            if noun == 'departments':
                from t6.integrations.notion.departments import get_departments
                return Done(result={'departments': [{'id': d.option_id, 'name': d.name} for d in get_departments(notion, self.data_sources['job_orders'], include_misc=inputs.include_misc)]})
            if noun == 'camera':
                from t6.integrations.notion.cameras import get_cameras
                cameras = get_cameras(notion, self.data_sources['cameras'], page_id=inputs.page_id)
                return Done(result={'cameras': [{'page_id': c['id'], 'name': c['name'] or '', 'tags': c['tags']} for c in cameras]})
            if noun == 'lead':
                from t6.projects.registry.sqlite import latest_stages
                from t6.verbs import LeadListOutput, LeadRead
                now = self.people.registry._clock()
                with self.people.registry._transaction() as db:
                    current = latest_stages(db)
                from t6.integrations.notion.reads import ContactReader, StudioReader
                from t6.projects.registry.core import normalize_page_id
                raw = ProjectReader(notion, self.data_sources['projects']).list()
                contact_names = {normalize_page_id(c.page_id): c.name for c in ContactReader(notion, self.data_sources['contacts']).list()} if raw and 'contacts' in self.data_sources else {}
                studio_names = {normalize_page_id(page): name for page, name in StudioReader(notion, self.data_sources['studios']).titles().items()} if raw and 'studios' in self.data_sources else {}
                def people(pages: tuple[str, ...]) -> list[str]:
                    return [contact_names[key] for key in map(normalize_page_id, pages) if contact_names.get(key)]
                leads: list[LeadRead] = []
                for original, project in zip(raw, batch_project_results(raw)):
                    recorded, at = current.get(project.t6_id or '', (None, None))
                    stage = project_rules.crm_stage(recorded, project.status)
                    if stage is None or not project_rules.is_lead(stage):
                        continue
                    leads.append(LeadRead(project_id=project.t6_id or project.page_id, page_id=project.page_id, name=project.name, stage=stage.value,
                                          lead_owner_ids=list(project.lead_owner_ids), studio_id=project.studio_id,
                                          delegate_producer_ids=list(project.delegate_producer_ids), line_producer_ids=list(project.line_producer_ids),
                                          prod_coor_supe_ids=list(project.prod_coor_supe_ids),
                                          lead_owners=people(original.lead_owner_ids), delegate_producers=people(original.delegate_producer_ids),
                                          line_producers=people(original.line_producer_ids), prod_coor_supes=people(original.prod_coor_supe_ids),
                                          studio=studio_names.get(normalize_page_id(original.studio_id or '')) or None,
                                          days_in_stage=None if at is None else int((now - at) // 86400)))
                return Done(result=LeadListOutput(leads=leads).model_dump(mode='json'))
            if noun == 'crm':
                from t6.integrations.notion.reads import ContactReader
                from t6.projects.registry.core import normalize_page_id
                from t6.studios.pipeline import pipeline
                every_project = ProjectReader(notion, self.data_sources['projects']).list()
                names = {normalize_page_id(c.page_id): c.name for c in ContactReader(notion, self.data_sources['contacts']).list()}
                return Done(result=pipeline(self.people.registry, every_project, names, inputs.lead_owner))
            if noun == 'project':
                project_reader = ProjectReader(notion, self.data_sources['projects'])
                projects = batch_project_results(project_reader.list())
                used_mirror = last_read_from_mirror()
                def flags_of(project: Any, stated_dates: Mapping[str, Any]) -> dict[str, Any]:
                    from dataclasses import replace
                    from t6.domain.project_rules import date_flags, date_sanity, health_missing, missing_roles
                    from t6.domain.studio_time import MANILA
                    today = inputs.as_of or datetime.fromtimestamp(self.people.registry._clock(), MANILA).date()
                    stated = {name: day for name, day in stated_dates.items() if getattr(project, name) is None}
                    judged = replace(project, **{name: day for name, day in stated.items() if day is not None})
                    flags = [{'kind': 'data_gap' if f.kind == 'missing' else f.kind, 'field': f.field, 'detail': f.kind, **({'days': f.days} if f.days is not None else {})}
                             for f in date_flags(judged, today, inputs.lead_warning_days) if not (f.kind == 'missing' and f.field in stated)]
                    if health_missing(project):
                        flags.append({'kind': 'data_gap', 'field': 'health', 'detail': 'missing health update'})
                    sanity = [{'kind': kind, 'first': first, 'second': second, 'first_date': first_date, 'second_date': second_date,
                               'from_notes': stated.get(first) is not None or stated.get(second) is not None}
                              for kind, first, second, first_date, second_date in date_sanity({name: getattr(judged, name) for name in ('playdate', 'submission_deadline', 'archival_deadline')})]
                    return {'flags': flags, 'missing_roles': list(missing_roles(project)), 'sanity': sanity}
                if verb == 'flags' and inputs.projects:
                    def build_flags(items: Sequence[Any]) -> list[dict[str, Any]]:
                        by_page = {p.page_id.replace('-', '').lower(): p for p in items}
                        several_items: list[dict[str, Any]] = []
                        for item in inputs.projects:
                            pages = refs.pages(item.project)
                            found_proj = by_page.get((pages[0] if pages else item.project).replace('-', '').lower())
                            several_items.append({'project': item.project, 'found': True, **flags_of(found_proj, item.stated)} if found_proj else {'project': item.project, 'found': False})
                        return several_items

                    several = build_flags(projects)
                    if used_mirror and any(not item['found'] for item in several):
                        projects = batch_project_results(project_reader.list(freshness='live'))
                        several = build_flags(projects)
                    return Done(result={'projects': several})
                if verb in ('get', 'notes', 'flags'):
                    def find_single(items: Sequence[Any]) -> Any:
                        pages = refs.pages(inputs.project)
                        active = (pages[0] if pages else inputs.project).replace('-', '').lower()
                        return next((p for p in items if p.page_id.replace('-', '').lower() == active), None)

                    project = find_single(projects)
                    if project is None and used_mirror:
                        projects = batch_project_results(project_reader.list(freshness='live'))
                        project = find_single(projects)
                    if verb == 'notes' and project:
                        from t6.concerns.pm_notes import dated_lines
                        from t6.domain.studio_time import MANILA
                        return Done(result={'lines': dated_lines(project.pm_notes, datetime.fromtimestamp(self.people.registry._clock(), MANILA).date())})
                    if verb == 'flags' and project:
                        return Done(result=flags_of(project, inputs.stated))
                    return Done(result={'project': read_project(project)}) if project else refuse('project', 'Project not found', 'not_found')
                if verb == 'resolve':
                    from t6.lookup import Index, Lookup
                    from t6.apps.cli_studio import _resolution

                    def resolve_in(items: Sequence[Any]) -> Any:
                        lookup = Lookup(Index(projects=tuple(items)))
                        if inputs.in_text:
                            return lookup.project_in_text(inputs.text)
                        resolved = lookup.project(inputs.text)
                        if resolved.entity is None and not resolved.candidates:
                            resolved = lookup.project(None, name=inputs.text)
                        return resolved

                    found = resolve_in(projects)
                    if found.entity is None and used_mirror:
                        projects = batch_project_results(project_reader.list(freshness='live'))
                        found = resolve_in(projects)
                    return Done(result=_resolution(found, asdict))
                return Done(result={'projects': [read_project(p) for p in projects if (inputs.rotation is None or p.rotation == inputs.rotation)
                            and (inputs.status is None or p.status == inputs.status)
                            and (inputs.status_group is None or getattr(project_rules.status_gate(p.status), 'value', None) == inputs.status_group)]})
            if noun == 'jo':
                jo_reader = JobOrders(notion, self.data_sources['job_orders'])
                if verb == 'get':
                    from t6.job_orders.job_order import JobOrderStore
                    from t6.preview import PreviewTokens
                    from uuid import UUID
                    record = JobOrderStore(self.people.registry, PreviewTokens('read-only')).get(inputs.ref)
                    if record:
                        page = next((b['page_id'] for b in record['bindings'] if b['active']), None)
                        if page is None:
                            # No Notion page yet (the poll after `jo raise`): the rule results come from the stored status.
                            status = record['state']['status']
                            group = status_group(status)
                            return Done(result={'job_order': {
                                **record['fields'], **record, 't6_id': record['id'],
                                'status_group': group.value if group else None, 'active': is_active(status), 'done': is_done(status),
                                'health_flags': list(health_flags(record['fields'].get('health'))),
                                'health_name': health_name(record['fields'].get('health')),
                                'project_ids': [record['project_id']] if record['project_id'] else []}})
                    else:
                        from t6.domain.job_order_rules import parse_telegram_key
                        if parse_telegram_key(inputs.ref) is not None:
                            matching_orders = jo_reader.find_all_by_telegram_key(inputs.ref, freshness='live')
                            if len(matching_orders) > 1:
                                from t6.verbs import Ambiguous
                                return Ambiguous(candidates=[identity(o.page_id) for o in matching_orders])
                            page = matching_orders[0].page_id if matching_orders else None
                        else:
                            page = inputs.ref
                    if not page:
                        return refuse('job_order', 'Job Order has no active Notion page', 'no_binding')
                    if len(page) == 32:
                        page = str(UUID(page))
                    page_json = notion.retrieve_page(page, freshness='live')
                    if (page_json.get('parent') or {}).get('data_source_id') != self.data_sources['job_orders']:
                        return refuse('job_order', 'Job Order not found', 'not_found')
                    order = jo_reader.from_page(page_json)  # one retrieve, not two (#592)
                    result = order_result(order)
                    if record:
                        result['notion_notes'] = result.get('notes')
                        result.update(id=record['id'], t6_id=record['id'], page_id=page,
                                      assignee_id=record['assignee_id'], notes=record['notes'],
                                      state=record['state'], history=record['history'])
                    return Done(result={'job_order': result})
                if verb == 'find':
                    from t6.job_orders.job_order import find_forms
                    located = find_forms(jo_reader, self.people.registry, inputs)
                    if isinstance(located, Refused):
                        return located
                    orders = located
                else:
                    orders = jo_reader.list(oldest_first=bool(inputs.no_project))
                if verb == 'list':
                    if inputs.no_project and inputs.project:
                        return Refused(rule='input', reason='Give project or no_project, not both')
                    orders = tuple(o for o in orders if (not inputs.project or same_project(o.project_id, inputs.project))
                        and (not inputs.no_project or not o.project_id)
                        and (not inputs.assignee or any(normalize_page_id(identity(p)) == normalize_page_id(identity(inputs.assignee)) for p in o.assigned_ids))
                        and (not inputs.status_group or (is_active(o.status) if inputs.status_group == 'active' else status_group(o.status) == inputs.status_group)))
                items = []
                for order in orders:
                    items.append(order_result(order))
                return Done(result={'job_orders': items})
            if noun == 'deliverable':
                pages = refs.pages(inputs.project)
                known = {d.page_id: d for page in pages for d in DeliverableReader(notion, self.data_sources['deliverables']).for_project(page)}
                return Done(result={'candidates': [{'page_id': d.page_id, 'name': d.name, 'status': d.status, 'deliverable_class': d.deliverable_class} for d in known.values()]})
            since = date.fromisoformat(inputs.since) if inputs.since else None
            notes = [note_from_page(p) for p in notion.query_data_source(self.data_sources['meeting_notes']) if is_live(p)]
            before = date.fromisoformat(inputs.before) if inputs.before else None
            def matches_note(n: Any) -> bool:
                day = n.meeting_date.date() if isinstance(n.meeting_date, datetime) else n.meeting_date
                return bool((not inputs.project or any(same_project(p, inputs.project) for p in n.project_ids))
                    and (since is None or (day is not None and day >= since))
                    and (before is None or (day is not None and day < before))
                    and (inputs.title is None or n.name == inputs.title)
                    and (inputs.title_prefix is None or n.name.startswith(inputs.title_prefix))
                    and (inputs.ready_to_send is None or (n.ready_to_send and n.sent_at is None) == inputs.ready_to_send))
            notes = [n for n in notes if matches_note(n)]
            if inputs.latest:
                def meeting_day(n: Any) -> Any:
                    return n.meeting_date.date() if isinstance(n.meeting_date, datetime) else n.meeting_date
                dated = [n for n in notes if meeting_day(n) is not None]
                notes = [max(dated, key=lambda n: (meeting_day(n), n.last_edited.timestamp() if n.last_edited else 0))] if dated else []
            def blocks(parent: str) -> list[dict[str, Any]]:
                result = []
                for block in notion.list_block_children(parent, freshness='live'):
                    kind = block.get('type', '')
                    content = block.get(kind) or {}
                    parts = content.get('rich_text') or []
                    text = ''.join(part.get('plain_text', (part.get('text') or {}).get('content', '')) for part in parts)
                    spans = []
                    for part in parts:
                        annotations = part.get('annotations') or {}
                        spans.append({'text': part.get('plain_text', (part.get('text') or {}).get('content', '')),
                                      **{key: bool(annotations.get(key)) for key in ('bold', 'italic', 'underline', 'strikethrough', 'code')},
                                      'url': part.get('href') or ((part.get('text') or {}).get('link') or {}).get('url')})
                    result.append({'kind': kind, 'text': text, 'spans': spans,
                                   'checked': content.get('checked') if kind == 'to_do' else None,
                                   'children': blocks(block['id']) if block.get('has_children') else []})
                return result
            items = []
            for note in notes:
                item = asdict(note)
                item['project_ids'] = [refs.identity(page) or page for page in note.project_ids]
                item['body'] = blocks(note.page_id) if inputs.include_body else []
                items.append(item)
            return Done(result={'meeting_notes': items})
        except (KeyError, ValueError, OSError, NotionError) as error:
            return refuse('read', 'Read failed; check the input and server configuration', _read_error_code(error))

    def _legacy_read(self, noun: str, verb: str, inputs: Any, seen: dict[str, str] | None = None) -> Any:
        # The legacy write commands do not have signed previews yet.
        if (noun, verb) in (('camera', 'enrich'), ('person', 'create')):
            return Refused(rule='verb', reason='This legacy write does not support preview and confirm')
        try:
            from t6.apps.cli import TOKEN_VARIABLE, _read_data_sources
            from t6.apps.cli_jo import _format, _get
            from t6.apps.cli_studio import _contacts_find, _projects_resolve
            from datetime import date
            from pathlib import Path
            if (noun, verb) == ('jo', 'format'):
                return Done(result=_format(inputs.file.read_text(encoding='utf-8'), date.fromisoformat(inputs.date) if inputs.date else None))
            if not self._has_custom_source() and not os.environ.get(TOKEN_VARIABLE):
                return Refused(rule='credentials', reason=f'set {TOKEN_VARIABLE}')
            notion = self.notion_source
            sources = _read_data_sources(inputs.data_sources)
            result: Any
            if (noun, verb) == ('jo', 'get'):
                result = _get(notion, sources['job_orders'], inputs.ref)
            elif (noun, verb) == ('person', 'find'):
                result = _contacts_find(notion, sources['contacts'], inputs.mention, inputs.mentions, inputs.suggest, inputs.prefer_telegram)
                for found in result.get('results', [result]):
                    for item in ([found['match']] if found['match'] else []) + found['candidates']:
                        item['t6_id'] = self.people.registry.bound_entity('notion', item['id'])
            elif (noun, verb) == ('project', 'resolve'):
                result = _projects_resolve(notion, sources['projects'], inputs.text,
                                           inputs.registry_db or Path(os.environ.get('T6_REGISTRY_DB', 't6-registry.sqlite')), inputs.in_text)
            elif (noun, verb) == ('camera', 'get'):
                from t6.integrations.notion.cameras import get_cameras
                result = get_cameras(notion, sources['cameras'], page_id=inputs.page_id)
            else:
                return Refused(rule='verb', reason='Verb has no registered handler')
            return Done(result=result)
        except (OSError, ValueError, KeyError, ImportError) as error:
            if seen is not None:
                seen['reason_code'] = _read_error_code(error)
            return Refused(rule='read', reason=str(error))

    @staticmethod
    def refused(rule: str, reason: str) -> Response:
        return Response(200, Refused(rule=rule, reason=reason).model_dump())

    def _refused_command(self, chat: object, topic: object, key: object, text: str) -> Response:
        """Answer a refused command in its chat and topic with one job per pushed command; a push that a real gateway cannot send gets no reply."""
        if self.tap_app is not None and type(chat) is int and (topic is None or type(topic) is int) and isinstance(key, str) and key:
            self.tap_app._inside.submit(MAIN_QUEUE, JobKind.CHAT_REPLY.value, f'chat.reply:{key}', {'chat': chat, 'topic': topic, 'text': text, 'key': key})
        return Response(200, {'outcome': 'rejected'})

    def _reply(self, chat: object, topic: object, key: str, text: str) -> None:
        """One plain-text message to a chat and topic. The key makes a pushed command send it once."""
        import html
        if self.tap_app is not None and type(chat) is int and (topic is None or type(topic) is int):
            self.tap_app._inside.submit(MAIN_QUEUE, JobKind.CHAT_REPLY.value, f'chat.reply:{key}', {'chat': chat, 'topic': topic, 'text': html.escape(text, quote=False), 'key': key})

    def _jo_command(self, body: dict[str, Any], person: str, telegram_id: int, key: object) -> Response:
        """`/jo <line>` in the operator's own DM: the draft as one message, then the run report as a second (spec #791)."""
        args, chat, topic = body.get('args'), body.get('chat'), body.get('topic')
        if self.people.authorize(person, 'operator'):
            return self._refused_command(chat, topic, key, 'Only an operator can use /jo.')
        if chat != telegram_id:
            return self._refused_command(chat, topic, key, 'Use /jo in a DM with the bot.')
        if not isinstance(args, str) or not args.strip() or not isinstance(key, str) or not key:
            return self._refused_command(chat, topic, key, 'Usage: /jo PROJECT CODE, what to do, for NAME')
        response = self._dispatch(self.routes['/v1/jo/draft'], {'line': args.strip()}, person)
        if response.body.get('outcome') != 'done':
            return self._refused_command(chat, topic, key, f"/jo: {response.body.get('reason') or 'refused'}")
        result = cast(dict[str, Any], response.body['result'])
        lines = [str(result['text']).rstrip()]
        if result.get('number_note'):
            lines += ['', f"Number: {result['number_note']}"]
        lines += [f"Check: {finding['code']}" for finding in result.get('findings') or []]
        if result.get('questions'):
            lines += ['', ' '.join(str(question) for question in result['questions'])]
        self._reply(chat, topic, key, '\n'.join(lines))
        report = cast(dict[str, Any], result.get('report') or {})
        steps = [f"{step['step']}: {step['ms']} ms" for step in report.get('steps') or []]
        jev = cast(dict[str, Any], report.get('jev') or {})
        if jev.get('failure'):
            steps.append(f"Jev: failed ({jev['failure']}), no match")
        elif jev:
            steps.append(f"Jev: {jev.get('model')}, {jev.get('prompt_tokens')} in / {jev.get('completion_tokens')} out tokens, cost {jev.get('cost')}")
        looked = cast(dict[str, Any], report.get('lookups') or {})
        if looked:
            steps.append(f"Lookups: {looked['count']} ({', '.join(looked['names']) or 'none'})")
            if looked.get('failure'):
                steps.append(f"Jev lookups: failed ({looked['failure']}), no lookups")
            elif looked.get('jev'):
                steps.append(f"Jev lookups: {looked['jev']['model']}, {looked['jev']['prompt_tokens']} in / {looked['jev']['completion_tokens']} out tokens, cost {looked['jev']['cost']}")
        self._reply(chat, topic, f'{key}:report', '\n'.join([f"Run report: {report.get('total_ms', 0)} ms", *steps]))
        return Response(200, {'outcome': 'accepted'})

    def _tap(self, request: Request, actor: str) -> Response:
        if actor != 'gateway':
            return Response(403, {'error': 'only the gateway may push taps'})
        if request.method != 'POST':
            return Response(405)
        try:
            telegram_id = int(request.header('x-telegram-user-id'))
            body = json.loads(request.body)
            sender = body.get('from') if isinstance(body, dict) else None
            if not isinstance(sender, dict) or type(sender.get('id')) is not int or sender['id'] != telegram_id:
                raise ValueError('Telegram identity does not match payload')
        except (ValueError, UnicodeDecodeError):
            return Response(400, {'error': 'invalid Telegram identity or body'})
        if isinstance(body.get('data'), str) and body['data'].startswith('drive:'):
            from t6.drives.notifications import tap_inputs
            with self.people.registry._transaction() as db:
                keeper = db.execute('SELECT id FROM persons WHERE telegram_id=? AND active=1', (telegram_id,)).fetchone()
            if keeper is None or keeper[0] != os.environ.get('T6_DRIVE_CUSTODIAN_PERSON_ID') or self.people.authorize(keeper[0], 'drives'):
                return Response(200, {'outcome': 'rejected'})
            drive_values = tap_inputs(self.people.registry, body['data'])
            if drive_values is None:
                return Response(200, {'outcome': 'rejected'})
            if body['data'].endswith(':type'):
                return Response(200, {'outcome': 'needs_person', 'reason': 'Type a Drive label or serial',
                                      'verb': 'drive approve', 'inputs': drive_values})
            undo = body['data'].rsplit(':', 1)[1].startswith('u')
            return self._dispatch(self.routes['/v1/drive/approve' + ('/undo' if undo else '')], drive_values, keeper[0])
        if self.tap_app is None:
            return Response(503, {'error': 'tap service not configured'})
        from t6.apps.server.list_commands import COLOR_PREFIX, DESTINATION_PREFIX, HOST_PREFIX, LIST_COMMANDS, MENU_PREFIX, SYNC_HOST_PREFIX, TIMELINE_PREFIX, handle_command, handle_destination_tap, handle_menu_tap, handle_sync_host_tap, handle_timeline_tap
        key = request.header('idempotency-key') or body.get('idempotency_key')
        if body.get('kind') == 'command':
            crm_cards.close_questions(self, self.crm_cards, body, telegram_id, key)
        if body.get('kind') == 'command' and body.get('command') in LIST_COMMANDS:
            # Anyone in a linked chat may type a list command; the Person is found and refused there, with one line.
            return handle_command(self, body, key)
        if body.get('kind') == 'reply':
            return crm_cards.reply(self, self.crm_cards, body, telegram_id, key)
        if body.get('kind') == 'command' and body.get('command') in ('leads', 'log', 'bills', 'snooze'):
            return crm_cards.command(self, self.crm_cards, body, telegram_id, key)
        if isinstance(body.get('data'), str) and body['data'].startswith(CRM_CARD_PREFIX):
            return crm_cards.tap(self, self.crm_cards, body, telegram_id, key)
        with self.people.registry._transaction() as db:
            person = db.execute('SELECT id FROM persons WHERE telegram_id = ? AND active = 1', (telegram_id,)).fetchone()
        if person is None:
            if self.tap_app._operator is not None:
                self.tap_app._operator.store.reject('no_person', operator=telegram_id, token=None)
            with self.people.registry._transaction() as db:
                _audit(db, f'telegram:{telegram_id}', 'tap_rejected', 'gateway', self.people.registry._clock(), None,
                       {'reason': 'no_person'})
            return Response(200, {'outcome': 'rejected'})
        if body.get('kind') == 'command' and body.get('command') == 'jo':
            return self._jo_command(body, person[0], telegram_id, request.header('idempotency-key') or body.get('idempotency_key'))
        if body.get('kind') == 'command' and body.get('command') == 'abang':
            # Typed in the source chat, where the freelancer is. The coordinator then taps a destination.
            args, chat, topic = body.get('args'), body.get('chat'), body.get('topic')
            key = request.header('idempotency-key') or body.get('idempotency_key')
            if self.people.authorize(person[0], 'coordinator'):
                return self._refused_command(chat, topic, key, 'Only a coordinator can use /abang.')
            if not isinstance(args, str) or not args.strip() or type(chat) is not int or (topic is not None and type(topic) is not int) or not isinstance(key, str) or not key:
                return self._refused_command(chat, topic, key, 'Usage: /abang @person note')
            mention, _, note = args.strip().partition(' ')
            vendor = self._vendor_person(mention)
            if vendor is None:
                return self._refused_command(chat, topic, key, 'No Person matches that mention.')
            from t6.abang import start_draft
            return Response(200, {'outcome': 'accepted' if isinstance(start_draft(self.people.registry, person[0], vendor, chat, topic, note.strip() or None, key), Done) else 'rejected'})
        if body.get('kind') == 'command' and body.get('command') in ('link', 'unlink'):
            args = body.get('args')
            chat, topic = body.get('chat'), body.get('topic')
            key = request.header('idempotency-key') or body.get('idempotency_key')
            if self.people.authorize(person[0], 'coordinator'):
                return self._refused_command(chat, topic, key, f"Only a coordinator can use /{body['command']}.")
            if isinstance(args, str) and not args.strip() and body['command'] == 'link' and type(chat) is int and type(topic) is int:
                from t6.chat_link import topic_code
                with self.people.registry._transaction() as db:
                    row = db.execute('SELECT name FROM linked_chat_topics WHERE chat_id = ? AND topic_id = ?', (chat, topic)).fetchone()
                args = topic_code(row[0] if row else None) or args
            if not isinstance(args, str) or len(args.split()) != 1 or type(chat) is not int or (topic is not None and type(topic) is not int) or not isinstance(key, str) or not key:
                return self._refused_command(chat, topic, key, f"Usage: /{body['command']} CODE")
            entry = self.routes['/v1/project/' + ('link-chat' if body['command'] == 'link' else 'unlink-chat')]
            response = self._dispatch(entry, {'project': args.strip(), 'chat': chat, 'topic': topic, 'idempotency_key': key}, person[0])
            if response.body.get('outcome') in ('preview', 'done'):
                return Response(200, {'outcome': 'accepted'})
            return self._refused_command(chat, topic, key, f"/{body['command']} {args.strip()}: {response.body.get('reason') or 'refused'}")
        data = body.get('data')
        if isinstance(data, str) and data.startswith(('crm-done:', 'crm-undo:')):
            return self._crm_tap(data, person[0], telegram_id, request.header('idempotency-key') or body.get('idempotency_key'))
        if isinstance(data, str) and data.startswith(DESTINATION_PREFIX):
            return handle_destination_tap(self, data, person[0], request.header('idempotency-key') or body.get('idempotency_key'))
        if isinstance(data, str) and data.startswith(MENU_PREFIX):
            return handle_menu_tap(self, data, person[0])
        if isinstance(data, str) and data.startswith(SYNC_HOST_PREFIX):
            return handle_sync_host_tap(self, data, person[0], request.header('idempotency-key') or body.get('idempotency_key'))
        if isinstance(data, str) and data.startswith((TIMELINE_PREFIX, HOST_PREFIX, COLOR_PREFIX)):
            return handle_timeline_tap(self, data, person[0], request.header('idempotency-key') or body.get('idempotency_key'))
        if isinstance(data, str) and data.startswith('abang-dest:'):
            parts = data.split(':')
            key = request.header('idempotency-key') or body.get('idempotency_key')
            with self.people.registry._transaction() as db:
                draft = db.execute("SELECT d.id, d.actor, d.person_id, d.source_chat, d.source_topic, d.note, o.chat, o.topic FROM abang_drafts d JOIN abang_draft_options o ON o.draft_id = d.id WHERE d.id = ? AND o.n = ? AND d.state = 'open'", (parts[1], parts[2] if len(parts) == 3 and parts[2].isdigit() else -1)).fetchone() if len(parts) == 3 else None
                if draft is None or draft[1] != person[0] or not isinstance(key, str) or not key:
                    _audit(db, person[0], 'tap_rejected', person[0], self.people.registry._clock(), None, {'reason': 'not_allowed', 'data': data})
                    return Response(200, {'outcome': 'rejected'})
            values: dict[str, JsonValue] = {'person': draft[2], 'source': str(draft[3]) + (f'/{draft[4]}' if draft[4] is not None else ''), 'destination': str(draft[6]) + (f'/{draft[7]}' if draft[7] is not None else ''), 'note': draft[5], 'idempotency_key': key}
            entry = self.routes['/v1/abang/request']
            response = self._settle_decided(entry, self._dispatch(entry, values, person[0]))
            if response.body.get('outcome') == 'preview':
                values['confirm'] = response.body['token']
                response = self._settle_decided(entry, self._dispatch(entry, values, person[0]))
            done = response.body.get('outcome') == 'done'
            if done:
                with self.people.registry._transaction() as db:
                    db.execute("UPDATE abang_drafts SET state = 'used' WHERE id = ?", (draft[0],))
                    _audit(db, person[0], 'tap_accepted', person[0], self.people.registry._clock(), None, {'key': key, 'data': data, 'outcome': 'accepted'})
            return Response(200, {'outcome': 'accepted' if done else 'rejected'})
        if isinstance(data, str) and data.startswith('abang:'):
            parts = data.split(':')
            candidate = parts[1] if len(parts) == 3 else ''
            decision = parts[2] if len(parts) == 3 else ''
            with self.people.registry._transaction() as db:
                row = db.execute("SELECT r.person_id FROM abang_candidates c JOIN abang_requests r ON r.id = c.request_id WHERE c.id = ?", (candidate,)).fetchone()
                allowed = bool(row and self.people._allows(db, person[0], 'person:' + row[0]))
                if not allowed:
                    _audit(db, person[0], 'tap_rejected', person[0], self.people.registry._clock(), None, {'reason': 'not_allowed', 'data': data})
            if not allowed:
                return Response(200, {'outcome': 'rejected'})
            key = request.header('idempotency-key') or body.get('idempotency_key')
            if not isinstance(key, str) or not key or decision not in ('yes', 'no'):
                return Response(200, {'outcome': 'rejected'})
            values = {'candidate': candidate, 'decision': decision, 'idempotency_key': key}
            entry = self.routes['/v1/abang/accept']
            response = self._settle_decided(entry, self._dispatch(entry, values, person[0]))
            if response.body.get('outcome') == 'preview':
                values['confirm'] = response.body['token']
                response = self._settle_decided(entry, self._dispatch(entry, values, person[0]))
            decided = 'accepted' if response.body.get('outcome') == 'done' else 'rejected'
            if decided == 'accepted':
                with self.people.registry._transaction() as db:
                    _audit(db, person[0], 'tap_accepted', person[0], self.people.registry._clock(), None, {'key': key, 'data': data, 'outcome': decided})
            return Response(200, {'outcome': decided})
        if body.get('kind') != 'command' and (not isinstance(data, str) or not data.startswith('op:')):
            action, separator, target = data.partition(':') if isinstance(data, str) else ('', '', '')
            if action not in {'approve', 'retry'} or not separator or not target or not self.people.allows_telegram(telegram_id, 'permission:operator'):
                with self.people.registry._transaction() as db:
                    _audit(db, person[0], 'tap_rejected', person[0], self.people.registry._clock(), None, {'reason': 'not_allowed', 'data': data})
                return Response(200, {'outcome': 'rejected'})
        card_action = None
        if isinstance(data, str) and data.startswith('op:') and self.tap_app._operator:
            card_action = self.tap_app._operator.store.get(data[3:].partition(':')[0])
        response = self.tap_app._tap(request, authenticated=True)
        outcome = response.body.get('outcome')
        if response.status == 200 and outcome in ('granted', 'denied') and card_action and card_action.kind == 'approval':
            self.agent_taps.approval_decided(str(card_action.params['approval_id']))
        if response.status == 200 and outcome == 'granted' and card_action and card_action.kind == 'approval':
            from t6.chat_link import ChatLinks
            with self.people.registry._transaction() as db:
                rows = db.execute("SELECT p.request FROM chat_link_previews p JOIN approvals a ON a.id = p.approval_id WHERE a.state = 'granted' AND a.id = ? AND p.nonce NOT IN (SELECT nonce FROM used_preview_tokens)", (card_action.params['approval_id'],)).fetchall()
            for row in rows:
                pending = json.loads(row[0])
                if AgentChanges(self.people.registry).is_agents(pending['idempotency_key']):
                    continue  # an AI agent's link is written by its change, once the agent has confirmed it
                if not self.people.authorize(pending['actor'], 'coordinator'):
                    ChatLinks(self.people.registry, self.people.tokens).write(**pending)
        if response.status == 200 and outcome is not None and outcome not in {'rejected', 'ignored', 'already_handled', 'busy', 'expired'}:
            key = request.header('idempotency-key') or body.get('idempotency_key')
            with self.people.registry._transaction() as db:
                recorded = db.execute("SELECT 1 FROM audit WHERE action = 'tap_accepted' AND json_extract(after, '$.key') = ?", (key,)).fetchone()
                if not recorded:
                    _audit(db, person[0], 'tap_accepted', person[0], self.people.registry._clock(), None,
                           {'key': key, 'data': body.get('data'), 'outcome': outcome})
        return response


_FIXED_PATHS = {'/tap': 'tap', '/v1/commands': 'commands', '/v1/admin/media/migrate': 'admin.media.migrate'}


def _read_error_code(error: BaseException) -> str:
    """Map a read failure to a short, fixed, data-free token for the request log."""
    from t6.integrations.notion import NotionError
    if isinstance(error, NotionError):
        if error.code == 'timeout':
            return 'notion_timeout'
        if error.status == 429 or error.code == 'rate_limited':
            return 'notion_rate_limited'
        if error.code == 'network_error':
            return 'notion_network_error'
        return 'notion_error'
    if isinstance(error, KeyError):
        return 'missing_source'
    if isinstance(error, ValueError):
        return 'invalid_input'
    if isinstance(error, OSError):
        return 'io_error'
    return 'read_error'


def request_line(path: str, identity: str | None, response: Response, seconds: float, routes: Mapping[str, Any], *, reason_code: str | None = None,
                 agent: str | None = None) -> str:
    """The request log line: `t6.server: request time=<UTC> identity=<service or T6 Person ID> [agent=<AI agent name>] verb=<noun.verb> outcome=<kind> ms=<n>`.

    `outcome` is `done`, `preview`, `refused:<rule>` (or `refused:<rule>:<reason_code>` for fixed read codes) or `error:<HTTP status>`. The line holds no input,
    result, secret, name or path: the verb comes from the route table, never from the request text.
    """
    verb, outcome = request_outcome(path, response, routes, reason_code=reason_code)
    stamp = datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')
    return f't6.server: request time={stamp} identity={identity or "-"}{f" agent={agent}" if agent else ""} verb={verb} outcome={outcome} ms={round(seconds * 1000)}'


def request_outcome(path: str, response: Response, routes: Mapping[str, Any], *, reason_code: str | None = None) -> tuple[str, str]:
    """The `verb` and `outcome` of the request line, also the verb-call row's (#859)."""
    entry = routes.get(path)
    verb = '.'.join(part for part in (entry.noun, entry.verb.replace(' ', '.')) if part) if entry else \
        'transcribe' if path.startswith('/v1/transcribe/') else 'agent' if path.startswith('/v1/agent/') else _FIXED_PATHS.get(path, 'unknown')
    body = response.body if isinstance(response.body, Mapping) else {}
    kind = body.get('outcome')
    if response.status == 401:
        outcome = 'refused:unauthorized'
    elif response.status == 200 and kind in {None, 'done', 'preview'}:
        outcome = str(kind or 'done')
    elif response.status == 200 and kind == 'refused':
        rule = (re.fullmatch(r'[a-z0-9_-]{1,40}', str(body.get('rule'))) or ['other'])[0]
        code = re.fullmatch(r'[a-z0-9_]{1,40}', reason_code) if reason_code else None
        outcome = f'refused:{rule}:{code[0]}' if code else f'refused:{rule}'
    else:
        outcome = f'error:{response.status}'
    return verb, outcome


def secrets_from_env(environ: Mapping[str, str]) -> dict[str, str]:
    """Read JSON mapping bearer secrets to their identities."""
    value = json.loads(environ.get('T6_API_SECRETS', '{}'))
    if not isinstance(value, dict) or any(not isinstance(k, str) or not isinstance(v, str) for k, v in value.items()):
        raise ValueError('T6_API_SECRETS must be a JSON object mapping secrets to identities')
    return value


def service_permissions_from_env(environ: Mapping[str, str]) -> dict[str, frozenset[str]]:
    """Read service role grants; all named services already have reader access."""
    value = json.loads(environ.get('T6_API_SERVICE_PERMISSIONS', '{}'))
    if not isinstance(value, dict):
        raise ValueError('T6_API_SERVICE_PERMISSIONS must map service names to lists of roles')
    grants: dict[str, frozenset[str]] = {}
    for name, roles in value.items():
        if (name not in SERVICES or not isinstance(roles, list)
                or any(not isinstance(role, str) or role not in SERVICE_PERMISSIONS for role in roles)):
            raise ValueError('Invalid service or permission in T6_API_SERVICE_PERMISSIONS')
        grants[name] = frozenset(roles)
    return grants


def _read_privacy_names_with_format(path: str) -> tuple[PrivacyRegistry, str]:
    """Load `privacy_registry.json` and report whether it uses the legacy array format or the object format."""
    with open(path, encoding='utf-8') as file:
        return parse_privacy_registry_with_format(json.load(file))


def _read_privacy_names(path: str) -> PrivacyRegistry:
    """Load `privacy_registry.json`: `{"people": [...], "projects": [...], "ids": [...]}`; the old array of names still loads."""
    return _read_privacy_names_with_format(path)[0]


def parse_privacy_registry_with_format(names: Any) -> tuple[PrivacyRegistry, str]:
    registry = parse_privacy_registry(names)
    return registry, 'legacy format' if isinstance(names, list) else 'object'


def parse_privacy_registry(names: Any) -> PrivacyRegistry:
    from t6.privacy import Person, Project

    def text(value: Any) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ValueError('privacy_registry.json holds names that are not text')
        return value

    def texts(value: Any) -> list[str]:
        if not isinstance(value, list):
            raise ValueError('privacy_registry.json lists must be arrays')
        return [text(item) for item in value]

    if isinstance(names, list):  # the first format: client names only
        return PrivacyRegistry(people=[Person(name=text(name)) for name in names])
    if not isinstance(names, dict) or not names or set(names) - {'people', 'projects', 'ids'}:
        raise ValueError('privacy_registry.json must be an object with people, projects and ids')
    if any(not isinstance(names.get(key, []), list) for key in ('people', 'projects')):
        raise ValueError('privacy_registry.json people and projects must be arrays')
    people = [Person(name=text(entry)) if isinstance(entry, str) else
              Person(name=text(entry.get('name')), aliases=texts(entry.get('aliases', [])), handles=texts(entry.get('handles', [])))
              for entry in names.get('people', []) if isinstance(entry, (str, dict))]
    projects = [Project(name=text(entry)) if isinstance(entry, str) else
                Project(name=text(entry.get('name')), code=text(entry['code']) if entry.get('code') is not None else None)
                for entry in names.get('projects', []) if isinstance(entry, (str, dict))]
    if len(people) != len(names.get('people', [])) or len(projects) != len(names.get('projects', [])):
        raise ValueError('privacy_registry.json entries must be names or objects')
    return PrivacyRegistry(people=people, projects=projects, ids=texts(names.get('ids', [])))


LEGACY_FORMAT_WARNING = 't6.server: privacy registry uses legacy array format; rebuild it with `t6 admin privacy-registry`'


class PrivacyList:
    """The client-name file of masked reads, read again when it changes (no restart).

    A file that cannot be read (missing, bad JSON, wrong shape) keeps the last good list and logs one
    line for that state of the file; the next change is tried again. `status` is shown by `/health`.
    """

    def __init__(self, path: str, registry: PrivacyRegistry, log: Callable[[str], None] | None = None,
                 clock: Callable[[], float] = time.time, *, format: str | None = None) -> None:
        self.path, self._registry, self._log, self._clock = path, registry, log, clock
        self._lock = threading.Lock()
        self._seen: tuple[int, int] | None = None  # (mtime_ns, size) of the file last tried
        self._loaded: tuple[int, int] | None = None  # the same, of the list in use
        self._failed = False
        if format is None:
            try:
                _, detected = _read_privacy_names_with_format(self.path)
            except (OSError, ValueError):
                detected = 'legacy format' if (not registry.projects and not registry.ids and registry.people) else 'object'
            self._format = detected
        else:
            self._format = format
        if self._format == 'legacy format' and self._log is not None:
            self._log(LEGACY_FORMAT_WARNING)
        try:
            self._seen = self._loaded = self._stamp()
        except OSError:
            pass

    def _stamp(self) -> tuple[int, int]:
        info = os.stat(self.path)
        return info.st_mtime_ns, info.st_size

    def current(self) -> PrivacyRegistry:
        with self._lock:
            stamp: tuple[int, int] | None = None
            failure: str | None = None
            try:
                stamp = self._stamp()
            except OSError as error:
                failure = type(error).__name__
            if stamp != self._seen:
                self._seen = stamp
                if stamp is not None:
                    try:
                        registry, fmt = _read_privacy_names_with_format(self.path)
                        self._registry, self._format = registry, fmt
                        self._loaded, self._failed = stamp, False
                        if fmt == 'legacy format' and self._log is not None:
                            self._log(LEGACY_FORMAT_WARNING)
                        return self._registry
                    except (OSError, ValueError) as error:  # JSONDecodeError is a ValueError
                        failure = type(error).__name__
                self._failed = True
                if self._log is not None:
                    self._log(f't6.server: read privacy registry not reloaded ({failure}); the last good list stays in use')
            return self._registry

    def status(self) -> dict[str, Any]:
        """How many people and projects are in use, the file format, its age, and whether a later file was refused."""
        self.current()
        with self._lock:
            age = None if self._loaded is None else max(0, round(self._clock() - self._loaded[0] / 1e9))
            return {
                'people': len(self._registry.people),
                'projects': len(self._registry.projects),
                'format': self._format,
                'age_seconds': age,
                'reload_failed': self._failed,
            }


def read_data_source_configs_from_env(environ: Mapping[str, str]) -> dict[str, DataSourceConfig]:
    """Load API-owned Notion data source configs (ID and optional `max_age_seconds`) from `T6_READ_DATA_SOURCES`."""
    from t6.apps.cli import read_data_source_configs

    source_path = (environ.get('T6_READ_DATA_SOURCES') or '').strip()
    return read_data_source_configs(Path(source_path)) if source_path else {}


def read_config_from_env(environ: Mapping[str, str]) -> tuple[dict[str, str], PrivacyRegistry | None]:
    """Load API-owned Notion source IDs and client-name masking terms."""
    from t6.apps.cli import _read_data_sources
    source_path = environ.get('T6_READ_DATA_SOURCES')
    privacy_path = environ.get('T6_READ_PRIVACY_REGISTRY')
    sources = _read_data_sources(Path(source_path)) if source_path else {}
    if not privacy_path:
        return sources, None
    return sources, _read_privacy_names(privacy_path)
