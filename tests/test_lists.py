"""Ad-hoc lists (spec #739, tracer #741), driven from outside: the gateway's pushed commands, the verbs, the worker tick and a fake gateway."""
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from test_abang import Gateway, MemoryRegistry
from t6.deliverables.lists.lists import Lists
from t6.integrations.notion.testing import FakeNotion
from t6.deliverables.package import PackageStore, delivery_kasado_since
from t6.persons.person import People
from t6.preview import PreviewTokens
from t6.apps.server import Request, ServerConfig, WebhookApp
from t6.apps.server.queue import JobQueue
from t6.apps.server.verbs import VerbAPI
from t6.verbs import VERBS, Ambiguous, Done, Refused, invoke
from t6.apps.worker.gateway import GatewayClient
from t6.domain.list_rules import visible_length
from t6.apps.worker.__main__ import ConfigError, list_limit
from t6.deliverables.lists.lists import Lists
from t6.apps.agent.agent import Agent, run_inline
from t6.apps.agent.fake_resolve import FakeResolve
from t6.apps.agent.home import AgentHome
from t6.apps.agent.resolve_adapter import ResolveAdapter
from t6.integrations.resolve.agent_heartbeats import AgentHeartbeats
from t6.integrations.resolve.agent_jobs import ResolveAgentJobs, agent_identity
from t6.integrations.resolve.markers import ResolveMarker
from t6.apps.worker.lists import ListCopies
from test_resolve_agent import HEARTBEAT, InProcessClient

MAKER, OTHER, STRANGER = 't6n_' + '1' * 32, 't6n_' + '2' * 32, 9
CHAT, TOPIC = -100, 7
STAMP, REF = 't6t_' + 'a' * 32, 'db1/Shows/show'
HOST = 'edit-a'


class ResolveOnMac:
    """The fake Resolve on the agent's Mac, with the project REF open: its stamped timelines and their markers, as the editor left them.
    `reads` records every markers read the agent claimed, as `(resolve project, stamp)`."""

    def __init__(self) -> None:
        self.resolve = FakeResolve(project_name=REF.rsplit('/', 1)[-1], fps=24.0)
        self.reads: list[tuple[str, str]] = []
        self._markers: dict[str, list[ResolveMarker]] = {}

    def add(self, resolve_project: str, stamp: str, name: str, markers: list[ResolveMarker]) -> None:
        """The timeline `name` in the open project carries `stamp` and exactly these markers now (a timecode is Resolve's own)."""
        assert resolve_project == REF
        project = self.resolve.project
        timeline = next((t for t in project.timelines if t.name == name), None) or self.resolve._make_timeline(name, '01:00:00:00')
        timeline.markers = {0: {'color': 'Blue', 'name': 'T6', 'note': 'T6 Timeline stamp', 'duration': 1, 'customData': stamp},
                            **{m.frame: {'color': m.color, 'name': m.name, 'note': m.note, 'duration': m.duration, 'customData': ''} for m in markers}}
        self._markers[stamp] = list(markers)

    def markers_of(self, stamp: str) -> list[ResolveMarker]:
        return list(self._markers[stamp])


class AgentOnMac(InProcessClient):
    """The agent's API calls through the `/v1/agent/*` routes. Its heartbeat is the test's (`ListCase.beat`): the host pick reads it."""

    def __init__(self, api: VerbAPI, secret: str, mac: ResolveOnMac) -> None:
        super().__init__(api, secret)
        self.mac = mac

    def agent_claim(self, kinds: Any = None) -> dict[str, Any] | None:
        job = super().agent_claim(kinds)
        if job is not None and job['kind'] == 'resolve.markers':
            self.mac.reads.append((job['payload']['resolve_project'], job['payload']['stamp']))
        return job

    def agent_heartbeat(self, report: dict[str, Any]) -> None:
        pass


class ListGateway(Gateway):
    """The test gateway with a Telegram message id for every sent ref: 1000 plus the ref."""

    def send(self, method: str, path: str, headers: Any, body: bytes) -> tuple[int, dict[str, Any]]:
        if method == 'GET' and path.startswith('/notify/'):
            self.calls.append((method, path, {}))
            return 200, {'state': 'sent', 'telegram_message_id': 1000 + int(path.rsplit('/', 1)[1])}
        return super().send(method, path, headers, body)

    def sent(self, path: str) -> list[dict[str, Any]]:
        return [call[2] for call in self.calls if call[1] == path]


class ListCase(unittest.TestCase):
    def setUp(self) -> None:
        self.registry = MemoryRegistry()
        self.addCleanup(self.registry.db.close)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, {'T6_PREVIEW_SIGNING_KEY': 'test'})
        env.start()
        self.addCleanup(env.stop)
        self.registry._clock = lambda: 1000.0
        with self.registry._transaction() as db:
            db.execute('DELETE FROM chat_links')
            db.execute("INSERT INTO persons VALUES (?, 'staff', '[]', '[]', 7, 0, 1)", (MAKER,))
            db.execute("INSERT INTO persons VALUES (?, 'staff', '[]', '[]', 8, 0, 1)", (OTHER,))
            db.execute("INSERT INTO projects (id, revision, code, code_form, rotation, created_at) VALUES ('p1', 1, 'ABC123', 'abc123', 'in', 0)")
            db.execute("INSERT INTO chat_links VALUES ('link', 'p1', ?, ?, 'active')", (CHAT, TOPIC))
            db.execute("INSERT INTO deliverables (id, project_id, code, episode) VALUES ('t6v_trailer', 'p1', 'TLR', NULL)")
            db.execute("INSERT INTO deliverables (id, project_id, code, episode) VALUES ('t6v_ep1', 'p1', 'EPS', '1')")
            db.execute("INSERT INTO deliverables (id, project_id, code, episode) VALUES ('t6v_ep2', 'p1', 'EPS', '2')")
        self.queue = JobQueue(tmp.name + '/queue')
        self.api = VerbAPI(People(self.registry, PreviewTokens('test')), self.queue, {'gateway': 'gateway', 'agent-secret': agent_identity(HOST)}, lambda _: FakeNotion().client(),
                           WebhookApp(self.queue, ServerConfig(), registry=self.registry))
        self.gateway = ListGateway()
        self.worker = ListCopies(self.registry, GatewayClient(self.gateway, 'secret'))
        self.updates = 0
        self.home = AgentHome(Path(tmp.name) / 'agent')
        self.beat()


    def beat(self, host: str = HOST, *resolve_projects: str) -> None:
        """The agent on `host` reports that it is up, with these Resolve projects open (REF by default)."""
        AgentHeartbeats(self.registry).record(agent_identity(host), {**HEARTBEAT, 'projects': {'resolve': list(resolve_projects or [REF]), 'premiere': []}})


    def command(self, who: int, command: str, args: str, *, reply_to: int | None = None, chat: int = CHAT, topic: int | None = TOPIC, message: int = 500, key: str | None = None) -> Any:
        self.updates += 1
        body = {'kind': 'command', 'command': command, 'args': args, 'chat': chat, 'topic': topic, 'message_id': message,
                'reply_to_message_id': reply_to, 'from': {'id': who}, 'text': f'/{command} {args}'}
        key = key or f'cmd-{self.updates}'
        return self.api(Request('POST', '/tap', {'Authorization': 'Bearer gateway', 'X-Telegram-User-Id': str(who), 'Idempotency-Key': key}, json.dumps(body).encode()))


    def replies(self) -> list[str]:
        return [str(job.payload['text']) for job in self.queue.waiting('main') if job.kind == 'chat.reply']


    def make(self, args: str = 'TLR VFX shots\n- shot a\n2. shot b\n[ ] shot c', who: int = 7) -> int:
        """Make a list, let the worker post it, and return the Telegram message id of its copy."""
        self.assertEqual(self.command(who, 'list', args).body['outcome'], 'accepted')
        self.worker.tick()
        with self.registry._transaction() as db:
            return int(db.execute('SELECT message_id FROM list_copies ORDER BY id DESC').fetchone()[0])


    def text(self) -> str:
        with self.registry._transaction() as db:
            ref = db.execute('SELECT notify_ref FROM list_copies').fetchone()[0]
        for call in reversed(self.gateway.calls):
            if call[1] in ('/notify', '/edit') and (call[2].get('message_ref') == ref or call[2]['idempotency_key'].startswith('list:post')):
                return str(call[2]['text'])
        raise AssertionError('no copy sent')


    def history(self) -> list[tuple[Any, ...]]:
        with self.registry._transaction() as db:
            return db.execute('SELECT action, actor, at, item_number FROM list_history ORDER BY id').fetchall()


    def stamped(self, stamp: str = STAMP, label: str = 'Ep1 v3', state: str = 'stamped') -> None:
        with self.registry._transaction() as db:
            db.execute("INSERT OR IGNORE INTO media_locations VALUES ('t6m_r', 'p1', 'p1', 'resolve-project', ?, 'working', 1, NULL)", (REF,))
            db.execute("INSERT INTO timelines (id, project_id, resolve_media_id, label, stamp_state) VALUES (?, 'p1', 't6m_r', ?, ?)", (stamp, label, state))


    def agent(self, mac: ResolveOnMac) -> Agent:
        """The T6 agent on HOST, its Resolve adapter on the fake Resolve `mac`; `run_once` claims and runs one job through the agent routes."""
        return Agent(AgentOnMac(self.api, 'agent-secret', mac), [ResolveAdapter(mac.resolve.scriptapp)], self.home, runner=run_inline, version='0.0.0')


    def tap(self, who: int, data: str, key: str) -> Any:
        return self.api(Request('POST', '/tap', {'Authorization': 'Bearer gateway', 'X-Telegram-User-Id': str(who), 'Idempotency-Key': key},
                                json.dumps({'kind': 'tap', 'data': data, 'from': {'id': who}}).encode()))


    def reader(self) -> ResolveOnMac:
        def marker(frame: int, color: str, name: str, note: str = '', timecode: str = '') -> ResolveMarker:
            return ResolveMarker(frame=frame, color=color, name=name, note=note, duration=1, timecode=timecode or f'01:00:{frame // 24:02d}:{frame % 24:02d}')
        reader = ResolveOnMac()
        reader.add(REF, STAMP, 'Ep1 v3', [marker(48, 'Cyan', 'Fix flicker'), marker(96, 'Red', 'Wrong plate'), marker(120, 'Cyan', '', 'Roto edge'),
                                          marker(240, 'Cyan', 'Fix flicker')])
        return reader


    @staticmethod
    def mk(frame: int, color: str, name: str, note: str = '') -> ResolveMarker:
        return ResolveMarker(frame=frame, color=color, name=name, note=note, duration=1, timecode=f'01:00:{frame // 24:02d}:{frame % 24:02d}')


    def attach(self, reader: ResolveOnMac, copy: int, color: int = 0) -> None:
        """`/tl`, pick the one Timeline, pick the color at index `color` (Cyan first): items 2, 3, 4 of the standard reader."""
        n = self.updates + 1000
        self.beat()
        self.command(7, 'tl', '', reply_to=copy, key=f'tl-{n}')
        self.worker.tick()
        read = self.gateway.sent('/notify')[-1]['buttons'][0][0]['payload'].split(':')[1]
        self.tap(7, f'list-tl:{read}:0', f'pick-{n}')
        self.agent(reader).run_once()
        self.worker.tick()
        self.tap(7, f'list-tc:{read}:{color}', f'color-{n}')
        self.worker.tick()


    def sync(self, reader: ResolveOnMac, copy: int, who: int = 8, key: str | None = None) -> Any:
        self.beat()
        response = self.command(who, 'tlsync', '', reply_to=copy, key=key)
        self.worker.tick()
        self.agent(reader).run_once()
        self.worker.tick()
        self.worker.tick()
        return response


    def items(self) -> list[tuple[Any, ...]]:
        with self.registry._transaction() as db:
            return db.execute('SELECT number, text, ticked_at IS NOT NULL, marker_removed_at IS NOT NULL, marker_frame FROM list_items ORDER BY number').fetchall()


    def link(self, link: str, chat: int, topic: int | None, project: str = 'p1') -> None:
        with self.registry._transaction() as db:
            if not db.execute('SELECT 1 FROM projects WHERE id = ?', (project,)).fetchone():
                db.execute("INSERT INTO projects (id, revision, code, code_form, rotation, created_at) VALUES (?, 1, ?, ?, 'in', 0)", (project, project.upper(), project))
            db.execute("INSERT OR REPLACE INTO chat_links VALUES (?, ?, ?, ?, 'active')", (link, project, chat, topic))


    def unlink(self, link: str) -> None:
        with self.registry._transaction() as db:
            db.execute("UPDATE chat_links SET state = 'inactive' WHERE id = ?", (link,))


    def copy_in(self, chat: int) -> int:
        with self.registry._transaction() as db:
            return int(db.execute('SELECT message_id FROM list_copies WHERE chat_id = ? AND state = ?', (chat, 'live')).fetchone()[0])


    def history_rows(self, list_id: str | None = None) -> list[tuple[Any, ...]]:
        with self.registry._transaction() as db:
            return db.execute("SELECT action, actor, item_number, detail FROM list_history WHERE (? IS NULL OR list_id = ?) AND action NOT IN ('make', 'add', 'tick', 'untick') ORDER BY id",
                              (list_id, list_id)).fetchall()


    def list_id(self) -> str:
        with self.registry._transaction() as db:
            return str(db.execute("SELECT id FROM packages WHERE kind = 'list' ORDER BY rowid LIMIT 1").fetchone()[0])


    def chat_copies(self, chat: int) -> list[tuple[Any, ...]]:
        with self.registry._transaction() as db:
            return db.execute('SELECT id, state, pinned, message_id, moved_to FROM list_copies WHERE chat_id = ? ORDER BY id', (chat,)).fetchall()



class ListTests(ListCase):
    def test_a_known_person_makes_a_list_that_is_posted_where_it_was_made(self) -> None:
        copy = self.make()
        post = self.gateway.sent('/notify')[0]
        self.assertEqual((post['to'], post['topic']), (CHAT, TOPIC))
        self.assertEqual(post['text'], '<b>TLR · VFX shots</b> · 0/3\n\n1. ☐ shot a\n2. ☐ shot b\n3. ☐ shot c\n\n'
                                       '<i>Reply to this list: /add text · /done 3 5 · /undo 3 · /drop 4 · /sync · /history</i>')
        self.assertGreater(copy, 1000)
        self.assertEqual(self.gateway.sent('/react'), [{'chat': CHAT, 'message_id': 500, 'emoji': '👍', 'idempotency_key': 'list:ack:cmd-1'}])
        with self.registry._transaction() as db:
            self.assertEqual(db.execute('SELECT kind, from_person, state FROM packages').fetchone(), ('list', MAKER, 'open'))
            self.assertEqual(db.execute('SELECT name, owner FROM lists').fetchone(), ('VFX shots', MAKER))
            self.assertEqual(db.execute("SELECT deliverable_id FROM packages WHERE kind = 'list'").fetchone()[0], 't6v_trailer')
        self.worker.tick()
        self.assertEqual((len(self.gateway.sent('/notify')), len(self.gateway.sent('/react'))), (1, 1))


    def test_ticked_boxes_start_ticked_and_bullets_are_stripped(self) -> None:
        self.make('TLR VFX shots\n- [x] done already\n• bullet\n3) numbered\n\n[X] also done')
        self.assertIn('1. ☑ done already\n2. ☐ bullet\n3. ☐ numbered\n4. ☑ also done', self.text())
        self.assertIn('2/4', self.text())


    def test_replies_tick_and_untick_edit_the_copy_and_react(self) -> None:
        copy = self.make()
        self.assertEqual(self.command(8, 'done', '1 3', reply_to=copy, message=501).body['outcome'], 'accepted')
        self.worker.tick()
        self.assertEqual(self.gateway.sent('/react')[-1]['message_id'], 501)
        self.assertIn('1. ☑ shot a\n2. ☐ shot b\n3. ☑ shot c', self.text())
        self.assertEqual(len(self.gateway.sent('/edit')), 1)
        self.command(7, 'undo', '3', reply_to=copy, message=502)
        self.command(7, 'done', '2-3', reply_to=copy, message=503)
        self.worker.tick()
        self.assertTrue(self.text().startswith('<b>TLR · VFX shots</b> · 3/3 · ✅ Done\n'))
        self.assertEqual([call['message_id'] for call in self.gateway.sent('/react')], [500, 501, 502, 503])
        self.assertEqual(self.history(), [('make', MAKER, 1000.0, None), ('add', MAKER, 1000.0, 1), ('add', MAKER, 1000.0, 2), ('add', MAKER, 1000.0, 3),
                                          ('tick', OTHER, 1000.0, 1), ('tick', OTHER, 1000.0, 3), ('untick', MAKER, 1000.0, 3), ('tick', MAKER, 1000.0, 2), ('tick', MAKER, 1000.0, 3)])
        self.assertEqual(len(self.history()), 9)


    def test_ranges_and_repeats_and_missing_numbers(self) -> None:
        copy = self.make('TLR VFX shots\n' + '\n'.join(f'shot {n}' for n in range(1, 9)))
        self.command(7, 'done', '3-7', reply_to=copy)
        self.command(7, 'done', '3-4', reply_to=copy)  # already ticked: no new history
        self.assertEqual([row[3] for row in self.history() if row[0] == 'tick'], [3, 4, 5, 6, 7])
        self.command(7, 'done', '2 9 12', reply_to=copy, key='missing')
        self.assertEqual(self.replies(), ['/done: There are no items 9, 12'])
        self.assertEqual([row[3] for row in self.history() if row[0] == 'tick'], [3, 4, 5, 6, 7])


    def test_add_keeps_numbers_stable_one_item_per_line(self) -> None:
        copy = self.make()
        self.command(8, 'add', '\n- shot d\n[x] shot e', reply_to=copy)
        self.command(7, 'done', '2', reply_to=copy)
        self.worker.tick()
        self.assertIn('1. ☐ shot a\n2. ☑ shot b\n3. ☐ shot c\n4. ☐ shot d\n5. ☑ shot e', self.text())
        self.assertEqual([row for row in self.history() if row[3] in (4, 5)], [('add', OTHER, 1000.0, 4), ('add', OTHER, 1000.0, 5), ('tick', OTHER, 1000.0, 5)])


    def test_the_same_command_twice_changes_once(self) -> None:
        copy = self.make()
        self.command(7, 'done', '1', reply_to=copy, key='same')
        self.command(7, 'done', '1', reply_to=copy, key='same')
        self.command(7, 'list', 'TLR again', key='same-list-1')
        self.command(7, 'list', 'TLR again', key='same-list-1')
        self.assertEqual([row[0] for row in self.history()].count('tick'), 1)
        with self.registry._transaction() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM lists').fetchone()[0], 2)


    def test_refusals_are_one_line_and_change_nothing(self) -> None:
        copy = self.make()
        self.command(STRANGER, 'list', 'TLR nope', key='r1')
        self.command(7, 'list', 'TLR nope', chat=-555, topic=None, key='r2')
        self.command(7, 'list', 'TLR nope', reply_to=copy, key='r3')
        self.command(7, 'done', '1', key='r4')
        self.command(7, 'done', '1', reply_to=4242, key='r5')
        self.command(7, 'done', 'banana', reply_to=copy, key='r6')
        self.command(7, 'add', '  ', reply_to=copy, key='r7')
        self.command(7, 'list', '', key='r8')
        self.assertEqual(self.replies(), [
            "I don't know you yet. Ask a coordinator to add you before you use lists.",
            "This chat isn't linked to a Project, so there are no lists here.",
            'Send /list as a new message, not as a reply.',
            'Reply to a list with /add /done /undo /drop /owner /close /copy /up /sync /history /tl /tlsync /tloff.',
            'Reply to a list with /add /done /undo /drop /owner /close /copy /up /sync /history /tl /tlsync /tloff.',
            'Usage: reply /done 3 5 or /done 3-7 to a list',
            'Usage: reply /add to a list, with one item per line',
            'Usage: /list CODE name, then one item per line',
        ])
        self.assertEqual(len(self.history()), 4)
        with self.registry._transaction() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM lists').fetchone()[0], 1)
        self.worker.tick()
        self.assertEqual(len(self.gateway.sent('/react')), 1)


    def test_a_code_that_matches_none_or_several_deliverables_asks_with_buttons(self) -> None:
        self.assertEqual(self.command(7, 'list', 'EPS Colour\n- one', message=600, key='cmd-eps').body['outcome'], 'accepted')
        self.assertEqual(self.command(7, 'list', 'Colour\n- one', message=601, key='cmd-none').body['outcome'], 'accepted')
        with self.registry._transaction() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM lists').fetchone()[0], 0)
            drafts = db.execute('SELECT id FROM list_drafts ORDER BY rowid').fetchall()
        self.worker.tick()
        asked = [call for call in self.gateway.sent('/notify')]
        self.assertEqual([[row[0]['text'] for row in call['buttons']] for call in asked], [['EPS · 1', 'EPS · 2'], ['TLR', 'EPS · 1', 'EPS · 2']])
        def tap(who: int, draft: str, n: int, key: str) -> Any:
            return self.api(Request('POST', '/tap', {'Authorization': 'Bearer gateway', 'X-Telegram-User-Id': str(who), 'Idempotency-Key': key},
                                    json.dumps({'kind': 'tap', 'data': f'list-dest:{draft}:{n}', 'from': {'id': who}}).encode()))

        self.assertEqual(tap(8, drafts[0][0], 1, 'tap-other').body['outcome'], 'rejected')
        self.assertEqual(tap(7, drafts[0][0], 1, 'tap-1').body['outcome'], 'accepted')
        self.assertEqual(tap(7, drafts[0][0], 1, 'tap-2').body['outcome'], 'rejected')
        with self.registry._transaction() as db:
            self.assertEqual(db.execute("SELECT p.deliverable_id, l.name FROM packages p JOIN lists l ON l.package_id = p.id").fetchall(), [('t6v_ep2', 'Colour')])
        self.worker.tick()
        self.assertEqual(self.gateway.sent('/react')[-1]['message_id'], 600)


    def test_the_verbs_refuse_what_a_person_may_not_do(self) -> None:
        entry = next(v for v in VERBS if (v.noun, v.verb) == ('list', 'make'))
        outcome = invoke(entry, entry.input_model(text='TLR x', project='p1'), actor='nobody', people=self.api.people, open_notion=lambda _: None)
        self.assertEqual(outcome.model_dump()['rule'], 'person')
        def make(**values: Any) -> Any:
            return invoke(entry, entry.input_model(**values), actor=MAKER, people=self.api.people, open_notion=lambda _: None)

        self.assertIsInstance(make(text='TLR x\n- one', project='p1'), Done)
        self.assertIsInstance(make(text='Colour', project='ABC123'), Ambiguous)
        self.assertIsInstance(make(text='TLR x'), Refused)
        tick = next(v for v in VERBS if (v.noun, v.verb) == ('list', 'tick'))
        with self.registry._transaction() as db:
            list_id = db.execute('SELECT id FROM packages').fetchone()[0]
        done = invoke(tick, tick.input_model(list_id=list_id, numbers=[1]), actor=OTHER, people=self.api.people, open_notion=lambda _: None)
        self.assertIsInstance(done, Done, done)
        self.assertEqual(done.result['changed'], [1])  # type: ignore[union-attr]
        with self.registry._transaction() as db:
            db.execute("UPDATE packages SET state = 'closed'")
        again = invoke(tick, tick.input_model(list_id=list_id, numbers=[1]), actor=OTHER, people=self.api.people, open_notion=lambda _: None)
        self.assertEqual(again.model_dump()['reason'], 'This list is closed')


    def test_floor_reads_and_package_reads_ignore_lists(self) -> None:
        copy = self.make('TLR VFX shots\n- a')
        self.command(7, 'done', '1', reply_to=copy)
        with self.registry._transaction() as db:
            list_id = db.execute('SELECT id FROM packages').fetchone()[0]
            self.assertIsNone(delivery_kasado_since(db, 't6v_trailer'))
        store = PackageStore(self.registry, PreviewTokens('test'))
        self.assertEqual(store.list(), [])
        self.assertIsNone(store.get(list_id))
        outcome = store.write('check', {'package': list_id, 'item': 'a'}, actor=MAKER, idempotency_key='k')
        self.assertEqual(outcome.model_dump()['rule'], 'package')


    def test_tl_asks_for_the_timeline_then_the_color_and_imports_that_color(self) -> None:
        self.stamped()
        self.stamped('t6t_' + 'b' * 32, 'Ep2', state='pending')  # not stamped yet: not offered
        copy = self.make('TLR VFX shots\n- shot a')
        reader = self.reader()
        self.assertEqual(self.command(8, 'tl', '', reply_to=copy, message=510, key='tl-1').body['outcome'], 'accepted')
        self.worker.tick()
        ask = self.gateway.sent('/notify')[-1]
        self.assertEqual((ask['text'], [row[0]['text'] for row in ask['buttons']]), ('Which Timeline?', ['Ep1 v3']))
        self.assertEqual(self.gateway.sent('/react')[-1]['message_id'], 510)
        read = ask['buttons'][0][0]['payload'].split(':')[1]
        self.assertEqual(self.tap(7, f'list-tl:{read}:0', 'tap-a').body['outcome'], 'rejected')  # only who typed /tl
        self.assertEqual(self.tap(8, f'list-tl:{read}:0', 'tap-b').body['outcome'], 'accepted')
        self.assertEqual(self.tap(8, f'list-tl:{read}:0', 'tap-c').body['outcome'], 'rejected')  # one read per /tl
        self.worker.tick()
        self.assertEqual(self.gateway.sent('/notify')[-1]['text'], 'Which Timeline?')  # the Resolve worker has not answered yet
        self.assertTrue(self.agent(reader).run_once())
        self.assertEqual(reader.reads, [(REF, STAMP)])
        self.worker.tick()
        colors = self.gateway.sent('/notify')[-1]
        self.assertEqual((colors['text'], [row[0]['text'] for row in colors['buttons']]), ('Ep1 v3: Cyan 3 · Red 1\nImport which color?', ['Cyan 3', 'Red 1']))
        self.assertEqual(self.gateway.sent('/edit')[-1]['text'], 'Timeline: Ep1 v3')
        self.assertEqual(self.tap(7, colors['buttons'][0][0]['payload'], 'tap-d').body['outcome'], 'rejected')
        self.assertEqual(self.tap(8, colors['buttons'][0][0]['payload'], 'tap-e').body['outcome'], 'accepted')
        self.assertEqual(self.tap(8, colors['buttons'][0][0]['payload'], 'tap-e').body['outcome'], 'accepted')  # the same tap again changes nothing
        self.assertEqual(self.tap(8, colors['buttons'][1][0]['payload'], 'tap-f').body['outcome'], 'rejected')  # already imported
        self.worker.tick()
        self.assertIn('1. ☐ shot a\n2. ☐ 01:00:02:00 · Fix flicker\n3. ☐ 01:00:05:00 · Roto edge\n4. ☐ 01:00:10:00 · Fix flicker', self.text())
        self.assertEqual(self.gateway.sent('/edit')[-1]['text'], 'Imported 3 Cyan markers from Ep1 v3.')
        with self.registry._transaction() as db:
            rows = db.execute('SELECT number, source, timecode, source_timeline, marker_frame, marker_color, marker_name, marker_note, marker_duration, added_by FROM list_items WHERE number > 1 ORDER BY number').fetchall()
            self.assertEqual(db.execute("SELECT action, item_number, detail FROM list_history WHERE item_number > 1 ORDER BY id").fetchall(), [('add', n, f'timeline {STAMP}') for n in (2, 3, 4)])
        self.assertEqual(rows, [(2, 'timeline', '01:00:02:00', STAMP, 48, 'Cyan', 'Fix flicker', '', 1, OTHER), (3, 'timeline', '01:00:05:00', STAMP, 120, 'Cyan', '', 'Roto edge', 1, OTHER),
                                (4, 'timeline', '01:00:10:00', STAMP, 240, 'Cyan', 'Fix flicker', '', 1, OTHER)])


    def test_a_second_import_skips_markers_already_on_the_list(self) -> None:
        self.stamped()
        copy = self.make('TLR VFX shots\n- shot a')
        reader = self.reader()
        for n in (1, 2):
            self.command(7, 'tl', '', reply_to=copy, key=f'tl-{n}')
            self.worker.tick()
            read = self.gateway.sent('/notify')[-1]['buttons'][0][0]['payload'].split(':')[1]
            self.tap(7, f'list-tl:{read}:0', f'pick-{n}')
            self.agent(reader).run_once()
            self.worker.tick()
            self.tap(7, f'list-tc:{read}:1', f'color-{n}')  # Red
            self.worker.tick()
        self.assertEqual(self.gateway.sent('/edit')[-1]['text'], 'Imported 0 Red markers from Ep1 v3 (1 already on the list).')
        with self.registry._transaction() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM list_items').fetchone()[0], 2)


    def test_tl_refuses_without_a_stamped_timeline_and_tells_a_failed_read(self) -> None:
        copy = self.make('TLR VFX shots\n- shot a')
        self.command(7, 'tl', '', reply_to=copy, key='tl-none')
        self.assertEqual(self.replies(), ['/tl: This Project has no stamped Timelines. Link one with `timeline link` first.'])
        self.command(7, 'tl', '', key='tl-bare')
        self.assertEqual(self.replies()[-1], 'Reply to a list with /add /done /undo /drop /owner /close /copy /up /sync /history /tl /tlsync /tloff.')
        self.stamped()
        self.command(7, 'tl', '', reply_to=copy, key='tl-ok')
        self.worker.tick()
        read = self.gateway.sent('/notify')[-1]['buttons'][0][0]['payload'].split(':')[1]
        self.tap(7, f'list-tl:{read}:0', 'pick')
        self.agent(ResolveOnMac()).run_once()  # Resolve has no such timeline
        self.worker.tick()
        self.assertEqual(self.gateway.sent('/notify')[-1]['text'], 'Nothing to import from Ep1 v3. No timeline of the Resolve project carries that stamp')
        with self.registry._transaction() as db:
            self.assertEqual(db.execute('SELECT state FROM list_tl_reads').fetchone()[0], 'failed')
            self.assertEqual(db.execute('SELECT COUNT(*) FROM list_items').fetchone()[0], 1)


    def test_the_markers_read_writes_nothing_and_leaves_the_timelines_alone(self) -> None:
        self.stamped()
        copy = self.make('TLR VFX shots\n- shot a')
        self.command(7, 'tl', '', reply_to=copy, key='tl-1')
        self.worker.tick()
        read = self.gateway.sent('/notify')[-1]['buttons'][0][0]['payload'].split(':')[1]
        with self.registry._transaction() as db:
            before = db.execute('SELECT * FROM timelines').fetchall()
        self.tap(7, f'list-tl:{read}:0', 'pick')
        mac = self.reader()
        in_resolve = {t.name: dict(t.markers) for t in mac.resolve.project.timelines}
        self.assertEqual(self.agent(mac).run_once(), 'done')
        self.assertEqual(({t.name: dict(t.markers) for t in mac.resolve.project.timelines}, mac.resolve.saves), (in_resolve, 0))  # Resolve is unchanged and not saved
        with self.registry._transaction() as db:
            self.assertEqual(db.execute('SELECT * FROM timelines').fetchall(), before)
            self.assertEqual(db.execute("SELECT kind, state FROM internal_jobs").fetchall(), [('resolve.markers', 'done')])


    def jobs(self) -> list[tuple[Any, ...]]:
        with self.registry._transaction() as db:
            return db.execute("SELECT queue, kind, state, json_extract(payload, '$.host'), json_extract(payload, '$.stamp') FROM internal_jobs ORDER BY id").fetchall()


    def test_tl_and_tlsync_queue_the_read_to_the_mac_picked_from_the_heartbeats(self) -> None:
        self.stamped()
        self.beat('edit-b', 'db1/Shows/another show')  # observed, but with another Project open
        copy = self.make('TLR VFX shots\n- shot a')
        reader = self.reader()
        self.attach(reader, copy)
        self.sync(reader, copy, key='sync-1')
        self.assertEqual(self.jobs(), [('agent-edit-a', 'resolve.markers', 'done', HOST, STAMP)] * 2)
        self.assertEqual(reader.reads, [(REF, STAMP)] * 2)
        self.assertEqual(self.gateway.sent('/notify')[-1]['text'], 'Ep1 v3 is up to date.')


    def test_with_no_mac_that_has_the_project_open_tl_and_tlsync_refuse_at_once_and_nothing_stays_reading(self) -> None:
        self.stamped()
        copy = self.make('TLR VFX shots\n- shot a')
        self.attach(self.reader(), copy)
        self.beat(HOST, 'db1/Shows/another show')
        self.command(7, 'tl', '', reply_to=copy, key='tl-closed')
        self.worker.tick()
        read = self.gateway.sent('/notify')[-1]['buttons'][0][0]['payload'].split(':')[1]
        self.assertEqual(self.tap(7, f'list-tl:{read}:0', 'pick-closed').body['outcome'], 'rejected')
        self.assertEqual(self.replies()[-1], '/tl: No observed Mac has this Project open in Resolve. Open it in Resolve, then try again.')
        self.assertEqual(self.command(8, 'tlsync', '', reply_to=copy, key='sync-closed').body['outcome'], 'rejected')
        self.assertEqual(self.replies()[-1], '/tlsync: No observed Mac has this Project open in Resolve. Open it in Resolve, then try again.')
        self.assertEqual(self.tap(7, f'list-tl:{read}:0', 'pick-again').body['outcome'], 'rejected')  # the read is over
        self.registry._clock = lambda: 1000.0 + 91  # a Mac with no heartbeat for 90 s is unobserved, never picked
        self.beat('edit-b', 'db1/Shows/another show')
        self.assertEqual(self.command(8, 'tlsync', '', reply_to=copy, key='sync-unobserved').body['outcome'], 'rejected')
        self.assertEqual(self.replies()[-1], '/tlsync: No observed Mac has this Project open in Resolve. Open it in Resolve, then try again.')
        with self.registry._transaction() as db:
            self.assertEqual(db.execute("SELECT id, state FROM list_tl_reads WHERE state = 'reading'").fetchall(), [])
            self.assertEqual(db.execute("SELECT state, summary FROM list_tl_reads WHERE id = ?", (read,)).fetchone(),
                             ('failed', 'No observed Mac has this Project open in Resolve. Open it in Resolve, then try again.'))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM list_tl_syncs").fetchone()[0], 0)
        self.assertEqual(len(self.jobs()), 1)  # only the attach's read


    def test_with_two_macs_that_have_the_project_open_tl_and_tlsync_ask_which_mac(self) -> None:
        self.stamped()
        self.beat('edit-b', REF)
        copy = self.make('TLR VFX shots\n- shot a')
        self.command(7, 'tl', '', reply_to=copy, key='tl-two')
        self.worker.tick()
        read = self.gateway.sent('/notify')[-1]['buttons'][0][0]['payload'].split(':')[1]
        self.assertEqual(self.tap(7, f'list-tl:{read}:0', 'pick-two').body['outcome'], 'accepted')
        self.assertEqual(self.jobs(), [])
        self.worker.tick()
        ask = self.gateway.sent('/edit')[-1]
        self.assertEqual((ask['text'], [row[0]['text'] for row in ask['buttons']]),
                         ('Timeline: Ep1 v3\nMore than one Mac has this Project open in Resolve. Which Mac?', ['edit-a', 'edit-b']))
        self.assertEqual(self.tap(8, ask['buttons'][0][0]['payload'], 'mac-other').body['outcome'], 'rejected')  # only who typed /tl
        self.assertEqual(self.tap(7, ask['buttons'][0][0]['payload'], 'mac-a').body['outcome'], 'accepted')
        self.assertEqual(self.tap(7, ask['buttons'][1][0]['payload'], 'mac-b').body['outcome'], 'rejected')  # one read per /tl
        self.assertEqual(self.jobs(), [('agent-edit-a', 'resolve.markers', 'queued', HOST, STAMP)])
        self.assertEqual(self.agent(self.reader()).run_once(), 'done')
        self.worker.tick()
        self.assertEqual(self.gateway.sent('/notify')[-1]['text'], 'Ep1 v3: Cyan 3 · Red 1\nImport which color?')
        self.tap(7, f'list-tc:{read}:0', 'color-two')
        self.assertEqual(self.command(8, 'tlsync', '', reply_to=copy, key='sync-two').body['outcome'], 'accepted')  # it asks which Mac (#876)
        self.assertEqual(self.replies(), [])
        with self.registry._transaction() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM list_tl_syncs").fetchone()[0], 0)
        lists = Lists(self.registry)
        outcome = lists.sync({'list_id': self.list_id(), 'chat': None, 'topic': None}, actor=OTHER, idempotency_key='sync-verb')
        self.assertEqual(outcome.model_dump(), {'outcome': 'needs_person', 'reason': 'Not exactly one observed Mac has this Project open in Resolve; choose the Mac',
                                                'choices': [{'host': 'edit-a', 'label': 'edit-a'}, {'host': 'edit-b', 'label': 'edit-b'}]})


    def test_a_read_the_agent_fails_ends_the_tl_and_the_tlsync_with_its_reason(self) -> None:
        self.stamped()
        copy = self.make('TLR VFX shots\n- shot a')
        reader = self.reader()
        self.attach(reader, copy)
        before = self.items()
        reader.resolve.project.name = 'another show'  # the heartbeat is older than the editor's switch
        self.sync(reader, copy, key='sync-switched')
        self.assertEqual(self.gateway.sent('/notify')[-1]['text'],
                         "Could not read Ep1 v3: project_not_open: The Resolve project open on this Mac is 'another show', not 'db1/Shows/show'; the agent never loads a project")
        self.assertEqual(self.items(), before)
        self.command(7, 'tl', '', reply_to=copy, key='tl-switched')
        self.worker.tick()
        read = self.gateway.sent('/notify')[-1]['buttons'][0][0]['payload'].split(':')[1]
        self.tap(7, f'list-tl:{read}:0', 'pick-switched')
        self.assertEqual(self.agent(reader).run_once(), 'failed')
        self.worker.tick()
        self.assertEqual(self.gateway.sent('/notify')[-1]['text'],
                         "Nothing to import from Ep1 v3. project_not_open: The Resolve project open on this Mac is 'another show', not 'db1/Shows/show'; the agent never loads a project")
        with self.registry._transaction() as db:
            self.assertEqual(db.execute("SELECT state FROM list_tl_reads WHERE id = ?", (read,)).fetchone()[0], 'failed')
            self.assertEqual(db.execute("SELECT state FROM list_tl_syncs").fetchall(), [('closed',)])


    def test_a_legacy_read_the_retirement_dismisses_ends_the_tl_and_the_tlsync_with_its_reason(self) -> None:
        """#870, #861: a `/tl` or `/tlsync` read queued to the legacy worker before the upgrade is dismissed by migration 83; the read
        ends with the reason and never stays "reading"."""
        from t6.projects.registry.sqlite import RESOLVE_WORKER_RETIRED, _retire_resolve_worker
        self.stamped()
        copy = self.make('TLR VFX shots\n- shot a')
        reader = self.reader()
        self.attach(reader, copy)
        before = self.items()
        self.beat()
        self.command(8, 'tlsync', '', reply_to=copy, key='sync-legacy')
        self.command(7, 'tl', '', reply_to=copy, key='tl-legacy')
        self.worker.tick()
        read = self.gateway.sent('/notify')[-1]['buttons'][0][0]['payload'].split(':')[1]
        self.tap(7, f'list-tl:{read}:0', 'pick-legacy')
        with self.registry._transaction() as db:
            self.assertEqual(db.execute("SELECT state FROM list_tl_reads WHERE id = ?", (read,)).fetchone()[0], 'reading')
            self.assertEqual(db.execute("SELECT state FROM list_tl_syncs").fetchall(), [('reading',)])
            # As the legacy worker's queue held them before the upgrade, then the retirement migration.
            db.execute("UPDATE internal_jobs SET queue = 'resolve' WHERE kind = 'resolve.markers' AND state = 'queued'")
            _retire_resolve_worker(db)
        self.worker.tick()
        self.worker.tick()
        self.assertIn(f'Nothing to import from Ep1 v3. {RESOLVE_WORKER_RETIRED}', [m['text'] for m in self.gateway.sent('/notify')])
        self.assertIn(f'Could not read Ep1 v3: {RESOLVE_WORKER_RETIRED}', '\n'.join(m['text'] for m in self.gateway.sent('/notify')))
        self.assertEqual(self.items(), before)
        with self.registry._transaction() as db:
            self.assertEqual(db.execute("SELECT state FROM list_tl_reads WHERE id = ?", (read,)).fetchone()[0], 'failed')
            self.assertEqual(db.execute("SELECT state FROM list_tl_syncs").fetchall(), [('closed',)])


    def test_tlsync_adds_new_markers_strikes_removed_ones_and_follows_a_moved_one(self) -> None:
        self.stamped()
        copy = self.make('TLR VFX shots\n- shot a')
        reader = self.reader()
        self.attach(reader, copy)
        self.command(7, 'done', '2 3', reply_to=copy)
        reads = len(reader.reads)
        self.worker.tick()
        self.assertEqual(len(reader.reads), reads)  # nothing reads Resolve until someone asks
        # In Resolve: the first Fix flicker moved from frame 48 to 72, the unnamed Roto edge marker is gone, a Cyan and a Red marker are new.
        reader.add(REF, STAMP, 'Ep1 v3', [self.mk(72, 'Cyan', 'Fix flicker'), self.mk(96, 'Red', 'Wrong plate'), self.mk(240, 'Cyan', 'Fix flicker'),
                                          self.mk(300, 'Cyan', 'New shot'), self.mk(310, 'Red', 'Other plate')])
        self.assertEqual(self.sync(reader, copy, key='sync-1').body['outcome'], 'accepted')
        self.assertEqual(self.gateway.sent('/notify')[-1]['text'], 'Synced Ep1 v3: 1 added, 1 removed, 1 changed.')
        self.assertEqual(self.gateway.sent('/react')[-1]['message_id'], 500)
        self.assertEqual(self.items(), [(1, 'shot a', 0, 0, None), (2, '01:00:03:00 · Fix flicker', 1, 0, 72), (3, '01:00:05:00 · Roto edge', 1, 1, 120),
                                        (4, '01:00:10:00 · Fix flicker', 0, 0, 240), (5, '01:00:12:12 · New shot', 0, 0, 300)])
        self.assertEqual(self.gateway.sent('/edit')[-1]['text'].splitlines()[:7],
                         ['<b>TLR · VFX shots</b> · 1/4', '', '1. ☐ shot a', '2. ☑ 01:00:03:00 · Fix flicker', '3. ☑ <s>01:00:05:00 · Roto edge</s>',
                          '4. ☐ 01:00:10:00 · Fix flicker', '5. ☐ 01:00:12:12 · New shot'])
        with self.registry._transaction() as db:
            self.assertEqual(db.execute("SELECT action, actor, item_number FROM list_history WHERE id > (SELECT MAX(id) FROM list_history WHERE action = 'tick') ORDER BY id").fetchall(),
                             [('marker_moved', OTHER, 2), ('marker_removed', OTHER, 3), ('add', OTHER, 5), ('sync', OTHER, None)])
            self.assertEqual(db.execute("SELECT detail FROM list_history WHERE action = 'marker_moved'").fetchone()[0], '01:00:02:00 → 01:00:03:00')
        # A second sync with nothing new changes nothing.
        self.sync(reader, copy, key='sync-2')
        self.assertEqual(self.gateway.sent('/notify')[-1]['text'], 'Ep1 v3 is up to date.')
        self.assertEqual(len(self.items()), 5)


    def test_a_struck_item_keeps_its_tick_comes_back_with_its_marker_and_a_dropped_item_stays_dropped(self) -> None:
        self.stamped()
        copy = self.make('TLR VFX shots\n- shot a')
        reader = self.reader()
        self.attach(reader, copy)
        full = reader.markers_of(STAMP)
        with self.registry._transaction() as db:
            db.execute('UPDATE list_items SET dropped_at = 5 WHERE number = 4')
        reader.add(REF, STAMP, 'Ep1 v3', [full[0]])  # only Fix flicker at 48 is left
        self.sync(reader, copy, key='sync-1')
        self.assertEqual([row[3] for row in self.items()], [0, 0, 1, 0])  # Roto edge struck; the dropped item is neither struck nor counted twice
        reader.add(REF, STAMP, 'Ep1 v3', full)
        self.sync(reader, copy, key='sync-2')
        self.assertEqual(self.gateway.sent('/notify')[-1]['text'], 'Synced Ep1 v3: 1 back.')
        self.assertEqual([row[3] for row in self.items()], [0, 0, 0, 0])
        self.assertEqual(len(self.items()), 4)  # the dropped item's marker is not added again
        with self.registry._transaction() as db:
            self.assertEqual(db.execute("SELECT item_number FROM list_history WHERE action IN ('marker_removed', 'marker_back') ORDER BY id").fetchall(), [(3,), (3,)])


    def test_a_struck_item_cannot_be_ticked_or_unticked_but_the_owner_can_drop_it(self) -> None:
        copy = self.make('TLR VFX shots\n- a\n- [x] b\n- c')
        with self.registry._transaction() as db:
            db.execute('UPDATE list_items SET marker_removed_at = 5 WHERE number IN (2, 3)')
        self.command(8, 'done', '3', reply_to=copy, message=560)
        self.assertEqual(self.replies()[-1], '/done: Item 3 was removed from the Timeline')
        self.command(8, 'undo', '2', reply_to=copy, message=561)
        self.assertEqual(self.replies()[-1], '/undo: Item 2 was removed from the Timeline')
        self.command(8, 'done', '1 2 3', reply_to=copy, message=562)
        self.assertEqual(self.replies()[-1], '/done: Items 2, 3 were removed from the Timeline')
        with self.registry._transaction() as db:
            self.assertEqual(db.execute('SELECT number FROM list_items WHERE ticked_at IS NOT NULL').fetchall(), [(2,)])  # nothing changed
        self.assertEqual(self.command(7, 'drop', '3', reply_to=copy, message=563).body['outcome'], 'accepted')
        with self.registry._transaction() as db:
            db.execute('UPDATE list_items SET marker_removed_at = NULL WHERE number = 2')  # the marker came back
        self.assertEqual(self.command(8, 'undo', '2', reply_to=copy, message=564).body['outcome'], 'accepted')


    def test_copy_and_the_lists_index_ignore_a_struck_item(self) -> None:
        copy = self.make('TLR VFX shots\n- a\n- b\n- [x] c')
        with self.registry._transaction() as db:
            db.execute('UPDATE list_items SET marker_removed_at = 5 WHERE number IN (2, 3)')
        self.assertEqual([(row.ticked, row.total) for row in Lists(self.registry).index_rows(1000.0)], [(0, 1)])
        self.command(7, 'close', '', reply_to=copy, message=552)
        self.command(7, 'copy', '', reply_to=copy, message=553)
        with self.registry._transaction() as db:
            new = db.execute("SELECT list_id FROM list_items ORDER BY rowid DESC").fetchone()[0]
            self.assertEqual(db.execute('SELECT text FROM list_items WHERE list_id = ?', (new,)).fetchall(), [('a',)])


    def test_the_text_of_an_item_that_was_edited_is_kept_when_its_marker_moves(self) -> None:
        self.stamped()
        copy = self.make('TLR VFX shots\n- shot a')
        reader = self.reader()
        self.attach(reader, copy)
        with self.registry._transaction() as db:
            db.execute("UPDATE list_items SET text = 'Fix the flicker in the sky' WHERE number = 2")
        reader.add(REF, STAMP, 'Ep1 v3', [self.mk(72, 'Cyan', 'Fix flicker'), self.mk(120, 'Cyan', '', 'Roto edge'), self.mk(240, 'Cyan', 'Fix flicker')])
        self.sync(reader, copy)
        self.assertEqual(self.items()[1], (2, 'Fix the flicker in the sky', 0, 0, 72))


    def test_a_failed_read_is_told_and_changes_nothing(self) -> None:
        self.stamped()
        copy = self.make('TLR VFX shots\n- shot a')
        self.attach(self.reader(), copy)
        before = self.items()
        self.sync(ResolveOnMac(), copy)  # Resolve has no timeline with that stamp
        self.assertEqual(self.gateway.sent('/notify')[-1]['text'], 'Could not read Ep1 v3: No timeline of the Resolve project carries that stamp')
        self.assertEqual(self.items(), before)
        with self.registry._transaction() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM list_history WHERE action = 'sync'").fetchone()[0], 0)


    def test_tlsync_is_refused_on_a_list_with_no_timeline_and_the_same_key_syncs_once(self) -> None:
        copy = self.make('TLR VFX shots\n- shot a')
        self.command(8, 'tlsync', '', reply_to=copy, key='s-1')
        self.command(8, 'tloff', '', reply_to=copy, key='o-1')
        self.assertEqual(self.replies(), ['/tlsync: This list has no Timeline attached. Reply /tl to it to import one.', '/tloff: This list has no Timeline attached.'])
        self.command(8, 'tlsync', '', key='s-2')
        self.assertEqual(self.replies()[-1], 'Reply to a list with /add /done /undo /drop /owner /close /copy /up /sync /history /tl /tlsync /tloff.')
        self.stamped()
        reader = self.reader()
        self.attach(reader, copy)
        self.sync(reader, copy, key='s-3')
        self.command(8, 'tlsync', '', reply_to=copy, key='s-3')  # the same command again
        with self.registry._transaction() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM list_tl_syncs').fetchone()[0], 1)
        self.command(STRANGER, 'tlsync', '', reply_to=copy, key='s-4')
        self.assertEqual(self.replies()[-1], "I don't know you yet. Ask a coordinator to add you before you use lists.")


    def test_tloff_detaches_the_timeline_and_keeps_the_items(self) -> None:
        self.stamped()
        copy = self.make('TLR VFX shots\n- shot a')
        reader = self.reader()
        self.attach(reader, copy)
        self.command(7, 'done', '2', reply_to=copy)
        before = self.items()
        self.assertEqual(self.command(8, 'tloff', '', reply_to=copy, key='off-1').body['outcome'], 'accepted')
        self.worker.tick()
        self.assertEqual(self.items(), before)
        self.assertEqual(self.gateway.sent('/react')[-1]['message_id'], 500)
        with self.registry._transaction() as db:
            self.assertEqual(db.execute("SELECT action, actor, item_number, detail FROM list_history WHERE action = 'detach'").fetchall(), [('detach', OTHER, None, f'timeline {STAMP}')])
        reads = len(reader.reads)
        self.command(8, 'tlsync', '', reply_to=copy, key='sync-after')
        self.assertEqual(self.replies()[-1], '/tlsync: This list has no Timeline attached. Reply /tl to it to import one.')
        self.assertEqual(len(reader.reads), reads)
        self.command(8, 'tloff', '', reply_to=copy, key='off-2')
        self.assertEqual(self.replies()[-1], '/tloff: This list has no Timeline attached.')
        self.attach(reader, copy)  # attached again: the detached items do not count as already on the list
        self.assertEqual(len(self.items()), 7)


    def test_a_sync_in_flight_when_the_timeline_is_detached_changes_nothing(self) -> None:
        self.stamped()
        copy = self.make('TLR VFX shots\n- shot a')
        reader = self.reader()
        self.attach(reader, copy)
        before = self.items()
        self.command(8, 'tlsync', '', reply_to=copy, key='sync-1')
        self.command(8, 'tloff', '', reply_to=copy, key='off-1')
        reader.add(REF, STAMP, 'Ep1 v3', [])
        self.agent(reader).run_once()
        self.worker.tick()
        self.worker.tick()
        self.assertEqual(self.items(), before)
        self.assertEqual(self.gateway.sent('/notify')[-1]['text'], 'Ep1 v3 is up to date.')


    def test_tlsync_leaves_a_closed_list_alone(self) -> None:
        self.stamped()
        copy = self.make('TLR VFX shots\n- shot a')
        reader = self.reader()
        self.attach(reader, copy)
        before = self.items()
        self.command(8, 'tlsync', '', reply_to=copy, key='sync-1')
        with self.registry._transaction() as db:
            db.execute("UPDATE packages SET state = 'closed'")
        reader.add(REF, STAMP, 'Ep1 v3', [])
        self.agent(reader).run_once()
        self.worker.tick()
        self.worker.tick()
        self.assertEqual(self.items(), before)
        self.assertEqual(self.gateway.sent('/notify')[-1]['text'], 'This list is closed, so nothing changed.')


    def verb(self, name: str, **values: Any) -> dict[str, Any]:
        """`list <name>` as the Person OTHER, through the verb catalogue."""
        entry = next(v for v in VERBS if (v.noun, v.verb) == ('list', name))
        return invoke(entry, entry.input_model(list_id=self.list_id(), **values), actor=OTHER, people=self.api.people, open_notion=lambda _: None).model_dump()


    def attached_on_two_macs(self) -> ResolveOnMac:
        """A list with a Timeline attached, and then the Project open on both `edit-a` and `edit-b`."""
        self.stamped()
        copy = self.make('TLR VFX shots\n- shot a')
        reader = self.reader()
        self.attach(reader, copy)
        self.beat('edit-b', REF)
        reader.add(REF, STAMP, 'Ep1 v3', [self.mk(48, 'Cyan', 'Fix flicker'), self.mk(300, 'Cyan', 'New shot')])
        return reader


    def test_list_sync_needs_a_host_with_two_macs_and_reads_on_the_one_named(self) -> None:
        reader = self.attached_on_two_macs()
        self.assertEqual(self.verb('sync', idempotency_key='k'),
                         {'outcome': 'needs_person', 'reason': 'Not exactly one observed Mac has this Project open in Resolve; choose the Mac',
                          'choices': [{'host': 'edit-a', 'label': 'edit-a'}, {'host': 'edit-b', 'label': 'edit-b'}]})
        self.assertEqual(self.verb('sync', host='edit-a', idempotency_key='k')['outcome'], 'done')  # the same call, now with the answer
        self.assertEqual(self.jobs()[1:], [('agent-edit-a', 'resolve.markers', 'queued', HOST, STAMP)])
        self.assertEqual(self.agent(reader).run_once(), 'done')
        self.worker.tick()
        self.assertIn((5, '01:00:12:12 · New shot', 0, 0, 300), self.items())


    def test_list_sync_sends_the_read_to_the_named_mac_not_the_first(self) -> None:
        self.attached_on_two_macs()
        self.assertEqual(self.verb('sync', host='edit-b')['outcome'], 'done')
        self.assertEqual(self.jobs()[1:], [('agent-edit-b', 'resolve.markers', 'queued', 'edit-b', STAMP)])


    def test_a_host_that_cannot_read_is_refused_with_why_and_no_other_mac_is_asked(self) -> None:
        self.attached_on_two_macs()
        self.beat('edit-b', 'db1/Shows/another show')  # only edit-a has the Project open now
        self.registry._clock = lambda: 1000.0 - 91
        self.beat('edit-c', REF)  # last heard more than 90 s ago
        self.registry._clock = lambda: 1000.0
        for name in ('sync', 'resync'):
            for host, rule, reason in (
                    ('edit-z', 'host', "No T6 agent has reported from a Mac named 'edit-z'."),
                    ('edit-c', 'host', 'edit-c is unobserved: its T6 agent has sent no heartbeat for more than 90 s.'),
                    ('edit-b', 'project_not_open', 'edit-b does not have this Project open in Resolve. Open it there, then try again.')):
                with self.subTest(verb=name, host=host):
                    self.assertEqual(self.verb(name, host=host), {'outcome': 'refused', 'rule': rule, 'reason': reason})
        self.assertEqual(len(self.jobs()), 1)  # only the attach's read
        self.assertNotIn('sync', [row[0] for row in self.history()])


    def test_list_resync_follows_the_host_rules_of_sync(self) -> None:
        reader = self.attached_on_two_macs()
        before = self.history()
        self.assertEqual(self.verb('resync')['outcome'], 'needs_person')
        self.assertEqual(self.history(), before)
        self.assertEqual(self.verb('resync', host='edit-a')['outcome'], 'done')
        self.assertEqual([row[0] for row in self.history()[len(before):]], ['sync'])
        self.assertEqual(self.agent(reader).run_once(), 'done')
        self.worker.tick()
        self.assertIn((5, '01:00:12:12 · New shot', 0, 0, 300), self.items())


    def test_a_sync_or_resync_recorded_before_the_host_input_is_still_answered_on_a_retry(self) -> None:
        self.make()
        for name in ('sync', 'resync'):
            with self.subTest(verb=name):
                # The fingerprint as written before `host` existed.
                fingerprint = json.dumps({'verb': f'list {name}', 'actor': OTHER, 'list_id': self.list_id(), 'chat': None, 'message': None,
                                          'idempotency_key': f'old-{name}'}, sort_keys=True, separators=(',', ':'))
                with self.registry._transaction() as db:
                    db.execute('INSERT INTO verb_requests VALUES (?, ?, ?)', (f'old-{name}', fingerprint, json.dumps({'revision': 41})))
                self.assertEqual(self.verb(name, idempotency_key=f'old-{name}'), {'outcome': 'done', 'result': {'revision': 41}})


    def test_a_command_key_that_asked_which_mac_is_refused_for_a_different_request(self) -> None:
        self.attached_on_two_macs()
        with self.registry._transaction() as db:
            copy = int(db.execute('SELECT message_id FROM list_copies').fetchone()[0])
        self.command(8, 'tlsync', '', reply_to=copy, message=580, key='ask')
        for who, command, message in ((8, 'sync', 580), (8, 'tlsync', 581), (7, 'tlsync', 580)):
            with self.subTest(who=who, command=command, message=message):
                self.assertEqual(self.command(who, command, '', reply_to=copy, message=message, key='ask').body['outcome'], 'rejected')
        self.assertEqual(self.command(8, 'tlsync', '', reply_to=copy, message=580, key='ask').body['outcome'], 'accepted')  # the same push
        self.assertEqual(self.replies(), ['/sync: Idempotency key was used for a different request'])  # one reply per key
        self.worker.tick()
        self.assertEqual(len([m for m in self.gateway.sent('/notify') if 'Which Mac?' in m['text']]), 1)


    def test_tlsync_with_two_macs_asks_which_mac_and_one_tap_sends_the_read_there(self) -> None:
        for command in ('tlsync', 'sync'):
            with self.subTest(command=command):
                self.setUp()
                reader = self.attached_on_two_macs()
                with self.registry._transaction() as db:
                    copy = int(db.execute('SELECT message_id FROM list_copies').fetchone()[0])
                self.assertEqual(self.command(8, command, '', reply_to=copy, message=580, key='ask').body['outcome'], 'accepted')
                self.command(8, command, '', reply_to=copy, message=580, key='ask')  # the same push twice
                self.worker.tick()
                self.worker.tick()
                asks = [m for m in self.gateway.sent('/notify') if 'Which Mac?' in m['text']]
                self.assertEqual([(m['text'], m['to'], m['topic'], [row[0]['text'] for row in m['buttons']]) for m in asks],
                                 [('More than one Mac has this Project open in Resolve. Which Mac?', CHAT, TOPIC, ['edit-a', 'edit-b'])])
                self.assertEqual((len(self.jobs()), self.replies()), (1, []))
                button = asks[0]['buttons'][0][0]['payload']
                self.assertEqual(self.tap(7, button, 'mac-other').body['outcome'], 'rejected')  # only who typed the command
                self.assertEqual(self.tap(8, button, 'mac-a').body['outcome'], 'accepted')
                self.assertEqual(self.tap(8, asks[0]['buttons'][1][0]['payload'], 'mac-b').body['outcome'], 'rejected')  # one read per command
                self.assertEqual(self.jobs()[1:], [('agent-edit-a', 'resolve.markers', 'queued', HOST, STAMP)])
                self.assertEqual(self.agent(reader).run_once(), 'done')
                self.worker.tick()
                self.worker.tick()
                self.assertIn((5, '01:00:12:12 · New shot', 0, 0, 300), self.items())
                self.assertIn(580, [m['message_id'] for m in self.gateway.sent('/react')])
                picked = [m for m in self.gateway.sent('/edit') if m['idempotency_key'].startswith('list:sh-picked:')]
                self.assertEqual([(m['text'], m['buttons']) for m in picked], [('Mac: edit-a', [])])


    def test_a_mac_tapped_after_it_closed_the_project_is_refused_in_the_chat(self) -> None:
        self.attached_on_two_macs()
        with self.registry._transaction() as db:
            copy = int(db.execute('SELECT message_id FROM list_copies').fetchone()[0])
        self.command(8, 'tlsync', '', reply_to=copy, key='ask')
        self.worker.tick()
        ask = self.gateway.sent('/notify')[-1]
        self.beat(HOST, 'db1/Shows/another show')
        self.assertEqual(self.tap(8, ask['buttons'][0][0]['payload'], 'mac-a').body['outcome'], 'rejected')
        self.assertEqual(self.replies(), ['/tlsync: edit-a does not have this Project open in Resolve. Open it there, then try again.'])
        self.assertEqual(len(self.jobs()), 1)


    def ask_which_mac(self, command: str = 'tlsync', key: str = 'ask') -> tuple[int, str]:
        """Type `/tlsync` or `/sync` with two Macs open; return the list copy and the first Mac button."""
        with self.registry._transaction() as db:
            copy = int(db.execute('SELECT message_id FROM list_copies').fetchone()[0])
        self.assertEqual(self.command(8, command, '', reply_to=copy, message=580, key=key).body['outcome'], 'accepted')
        self.worker.tick()
        return copy, str(self.gateway.sent('/notify')[-1]['buttons'][0][0]['payload'])


    def test_a_retry_of_a_command_that_asked_which_mac_reads_nothing_after_a_mac_closed(self) -> None:
        for command in ('tlsync', 'sync'):
            with self.subTest(command=command):
                self.setUp()
                self.attached_on_two_macs()
                copy, button = self.ask_which_mac(command)
                before = self.history()
                self.beat('edit-b', 'db1/Shows/another show')  # one Mac is left, so a new command would read on it at once
                self.assertEqual(self.command(8, command, '', reply_to=copy, message=580, key='ask').body['outcome'], 'accepted')
                self.assertEqual((len(self.jobs()), self.history()), (1, before))
                self.assertEqual(self.tap(8, button, 'mac-a').body['outcome'], 'accepted')
                self.assertEqual(len(self.jobs()), 2)  # one read per command


    def test_a_tap_with_a_key_used_for_a_different_request_leaves_the_question_open(self) -> None:
        self.attached_on_two_macs()
        copy, button = self.ask_which_mac()
        self.assertEqual(self.command(8, 'done', '1', reply_to=copy, key='used').body['outcome'], 'accepted')
        self.assertEqual(self.tap(8, button, 'used').body['outcome'], 'rejected')
        self.assertEqual(self.replies(), ['/tlsync: Idempotency key was used for a different request'])
        self.assertEqual(len(self.jobs()), 1)
        self.assertEqual(self.tap(8, button, 'mac-a').body['outcome'], 'accepted')
        self.assertEqual(len(self.jobs()), 2)


    def test_a_tap_key_that_answered_one_question_is_refused_on_another(self) -> None:
        self.attached_on_two_macs()
        _, first = self.ask_which_mac(key='ask-1')
        _, second = self.ask_which_mac(key='ask-2')
        self.beat(HOST, 'db1/Shows/another show')
        self.assertEqual(self.tap(8, first, 'mac').body['outcome'], 'rejected')  # refused, so no verb request records the key
        self.beat(HOST, REF)
        self.assertEqual(self.tap(8, second, 'mac').body['outcome'], 'rejected')
        self.assertEqual(len(self.jobs()), 1)
        self.assertEqual(self.tap(8, second, 'mac-again').body['outcome'], 'accepted')


    def test_the_same_tap_pushed_twice_gets_the_same_answer_and_one_read(self) -> None:
        self.attached_on_two_macs()
        _, button = self.ask_which_mac()
        self.assertEqual(self.tap(8, button, 'mac-a').body['outcome'], 'accepted')
        self.assertEqual(self.tap(8, button, 'mac-a').body['outcome'], 'accepted')
        self.worker.tick()
        self.assertEqual(self.tap(8, button, 'mac-a').body['outcome'], 'accepted')
        self.assertEqual((len(self.jobs()), self.replies()), (2, []))


    def test_a_retry_that_overlaps_the_tap_waits_and_gets_the_first_answer(self) -> None:
        self.attached_on_two_macs()
        _, button = self.ask_which_mac()
        shared = sqlite3.connect(':memory:', check_same_thread=False)  # the server answers each push on its own thread
        self.addCleanup(shared.close)
        self.registry.db.backup(shared)
        self.registry.db = shared
        self.beat(HOST, 'db1/Shows/another show')  # the first push of the tap is refused
        dispatch, dispatched, finish = VerbAPI._dispatch, threading.Event(), threading.Event()
        answers: list[str] = []

        def slow(*args: Any) -> Any:
            response = dispatch(*args)
            if not dispatched.is_set():
                dispatched.set()
                finish.wait(5)
            return response

        def tap() -> None:
            answers.append(self.tap(8, button, 'mac-a').body['outcome'])

        with patch.object(VerbAPI, '_dispatch', autospec=True, side_effect=slow):
            first, retry = threading.Thread(target=tap), threading.Thread(target=tap)
            first.start()
            self.assertTrue(dispatched.wait(5))
            self.beat(HOST, REF)  # the Mac has the Project open again before the retry arrives
            retry.start()
            retry.join(0.5)  # time to overtake the first push, if nothing holds it back
            finish.set()
            first.join(5)
            retry.join(5)
        self.assertEqual(answers, ['rejected', 'rejected'])
        self.assertEqual(self.tap(8, button, 'mac-a').body['outcome'], 'rejected')
        self.assertEqual(len(self.jobs()), 1)


    def test_a_tap_whose_read_could_not_be_queued_can_be_tapped_again(self) -> None:
        for error, key in ((RuntimeError, 'same'), (RuntimeError, 'new'), (KeyboardInterrupt, 'same')):  # KeyboardInterrupt: the server died
            with self.subTest(error=error.__name__, key=key):
                self.setUp()
                self.attached_on_two_macs()
                _, button = self.ask_which_mac()
                with patch.object(ResolveAgentJobs, 'enqueue_markers', side_effect=error):
                    try:
                        self.tap(8, button, 'same')
                    except error:
                        pass
                self.assertEqual(len(self.jobs()), 1)
                self.assertEqual(self.tap(8, button, key).body['outcome'], 'accepted')
                self.assertEqual(len(self.jobs()), 2)


    def test_a_command_key_that_asked_which_mac_cannot_write_to_the_list(self) -> None:
        self.attached_on_two_macs()
        copy, button = self.ask_which_mac()
        before = (self.items(), self.history())
        self.assertEqual(self.command(8, 'done', '1', reply_to=copy, key='ask').body['outcome'], 'rejected')
        self.assertEqual(self.replies(), ['/done: Idempotency key was used for a different request'])
        self.assertEqual((self.items(), self.history()), before)
        self.assertEqual(self.tap(8, button, 'mac-a').body['outcome'], 'accepted')

    def test_a_refused_tap_stays_refused_and_its_key_writes_nothing_else(self) -> None:
        self.attached_on_two_macs()
        copy, button = self.ask_which_mac()
        self.beat(HOST, 'db1/Shows/another show')
        self.assertEqual(self.tap(8, button, 'mac-a').body['outcome'], 'rejected')
        before = (self.items(), self.history())
        self.assertEqual(self.command(8, 'done', '1', reply_to=copy, key='mac-a').body['outcome'], 'rejected')
        self.assertEqual((self.items(), self.history()), before)
        self.beat(HOST, REF)
        self.assertEqual(self.tap(8, button, 'mac-a').body['outcome'], 'rejected')
        self.assertEqual(len(self.jobs()), 1)

    def test_only_sync_and_resync_take_a_host(self) -> None:
        fields = {v.verb: set(v.input_model.model_json_schema()['properties']) for v in VERBS if v.noun == 'list'}
        self.assertEqual({verb for verb, names in fields.items() if 'host' in names}, {'sync', 'resync'})


    def test_tlsync_is_in_the_verb_catalogue(self) -> None:
        self.assertTrue({('list', 'sync'), ('list', 'detach')} <= {(verb.noun, verb.verb) for verb in VERBS})


    def test_sync_edits_every_live_copy_again_reacts_and_writes_a_history_row(self) -> None:
        copy = self.make()
        edits = len(self.gateway.sent('/edit'))
        with self.registry._transaction() as db:
            before = db.execute("SELECT revision FROM packages WHERE kind = 'list'").fetchone()[0]
        self.assertEqual(self.command(8, 'sync', '', reply_to=copy, message=560, key='sync-a').body['outcome'], 'accepted')
        self.command(8, 'sync', '', reply_to=copy, message=560, key='sync-a')  # the same push twice
        self.worker.tick()
        self.assertEqual(len(self.gateway.sent('/edit')), edits + 1)
        self.assertEqual(self.gateway.sent('/react')[-1]['message_id'], 560)
        with self.registry._transaction() as db:
            self.assertEqual(db.execute("SELECT revision FROM packages WHERE kind = 'list'").fetchone()[0], before + 1)
            self.assertEqual(db.execute("SELECT action, actor FROM list_history WHERE action = 'sync'").fetchall(), [('sync', OTHER)])
            self.assertEqual(db.execute('SELECT COUNT(*) FROM list_tl_syncs').fetchone()[0], 0)  # no Timeline, no read
        self.command(8, 'sync', '', key='nolist')
        self.assertIn('Reply to a list with', self.replies()[-1])


    def test_sync_with_a_timeline_also_reads_it_like_tlsync(self) -> None:
        self.stamped()
        copy = self.make('TLR VFX shots\n- shot a')
        reader = self.reader()
        self.attach(reader, copy)
        reader.add(REF, STAMP, 'Ep1 v3', [self.mk(72, 'Cyan', 'Fix flicker'), self.mk(300, 'Cyan', 'New shot')])
        self.assertEqual(self.command(8, 'sync', '', reply_to=copy, key='sync-tl').body['outcome'], 'accepted')
        self.worker.tick()
        self.agent(reader).run_once()
        self.worker.tick()
        self.worker.tick()
        self.assertEqual(self.gateway.sent('/notify')[-1]['text'].split(':')[0], 'Synced Ep1 v3')
        self.assertIn((5, '01:00:12:12 · New shot', 0, 0, 300), self.items())


    def test_copy_carries_the_timeline_so_tlsync_and_tloff_work_on_it_and_the_header_says_what_it_continues(self) -> None:
        self.stamped()
        copy = self.make('TLR VFX shots\n- shot a')
        reader = self.reader()
        self.attach(reader, copy)
        self.registry._clock = lambda: 2000.0
        self.command(7, 'close', '', reply_to=copy, message=570)
        self.command(7, 'copy', '', reply_to=copy, message=571, key='copy-tl')
        self.worker.tick()
        with self.registry._transaction() as db:
            old, new = [row[0] for row in db.execute("SELECT id FROM packages WHERE kind = 'list' ORDER BY rowid")]
            rows = db.execute('SELECT number, text, source, timecode, source_timeline, marker_frame, marker_color, marker_name, marker_note, marker_duration '
                              'FROM list_items WHERE list_id = ? ORDER BY number', (new,)).fetchall()
        self.assertEqual([row[4:7] for row in rows[1:]], [(STAMP, 48, 'Cyan'), (STAMP, 120, 'Cyan'), (STAMP, 240, 'Cyan')])
        self.assertEqual((rows[1][2], rows[1][3]), ('timeline', '01:00:02:00'))
        with self.registry._transaction() as db:
            new_copy = int(db.execute('SELECT message_id FROM list_copies WHERE list_id = ?', (new,)).fetchone()[0])
        self.assertEqual(self.gateway.sent('/notify')[-1]['text'].splitlines()[:2], ['<b>TLR · VFX shots</b> · 0/4', '<i>Continues VFX shots, closed 1 Jan</i>'])
        reader.add(REF, STAMP, 'Ep1 v3', [self.mk(48, 'Cyan', 'Fix flicker'), self.mk(300, 'Cyan', 'New shot')])
        self.sync(reader, new_copy, key='sync-copy')
        self.assertEqual(self.gateway.sent('/notify')[-1]['text'], 'Synced Ep1 v3: 1 added, 2 removed.')
        self.assertEqual(self.command(7, 'tloff', '', reply_to=new_copy, key='off-copy').body['outcome'], 'accepted')
        with self.registry._transaction() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM list_items WHERE list_id = ? AND timeline_detached_at IS NOT NULL', (new,)).fetchone()[0], 4)


    def test_the_read_verbs_history_and_lists(self) -> None:
        self.assertTrue({('list', 'history'), ('list', 'lists'), ('list', 'resync')} <= {(v.noun, v.verb) for v in VERBS})
        self.assertTrue(all(v.read_only for v in VERBS if (v.noun, v.verb) in {('list', 'history'), ('list', 'lists')}))
        copy = self.make()
        self.command(8, 'done', '1', reply_to=copy)
        list_id = self.list_id()

        def run(verb: str, **values: Any) -> Any:
            entry = next(v for v in VERBS if (v.noun, v.verb) == ('list', verb))
            return invoke(entry, entry.input_model(**values), actor=OTHER, people=self.api.people, open_notion=lambda _: None)

        done = run('history', list_id=list_id)
        self.assertIsInstance(done, Done)
        self.assertEqual([(row['action'], row['item_number'], row['item_text']) for row in done.result['rows']],
                         [('make', None, None), ('add', 1, 'shot a'), ('add', 2, 'shot b'), ('add', 3, 'shot c'), ('tick', 1, 'shot a')])
        self.assertEqual(run('history', list_id='t6p_none').model_dump()['rule'], 'list')
        found = run('lists', project='p1')
        self.assertEqual([(row['code'], row['name'], row['ticked'], row['total']) for row in found.result['lists']], [('TLR', 'VFX shots', 1, 3)])
        self.assertEqual(run('lists', project='p1', word='nothing').result['lists'], [])
        self.assertEqual(run('lists', project='ZZZ999').model_dump()['rule'], 'project')


    def test_only_command_input_is_stored_from_a_chat(self) -> None:
        self.make('TLR VFX shots\n- shot a')
        with self.registry._transaction() as db:
            dump = '\n'.join(db.iterdump())
            self.assertEqual(db.execute('SELECT COUNT(*) FROM linked_chat_messages').fetchone()[0], 0)
        self.assertIn('shot a', dump)  # the item is the command's input, kept in the list's own table
        self.assertNotIn('/list', dump)  # the message around it is not


    def test_a_long_list_folds_in_the_posted_and_the_edited_copy(self) -> None:
        body = 'TLR VFX shots\n' + '\n'.join(f'[x] done shot number {n:02d} with a long note' for n in range(1, 31)) + '\n' + '\n'.join(f'open shot {n:02d} needs a long note too' for n in range(1, 31))
        self.assertGreater(len(body), 2000)
        copy = self.make(body)
        post = self.text()
        self.assertIn('30 done, see /history', post)
        self.assertNotIn('done shot number', post)
        self.assertIn('· 30/60', post)
        self.assertRegex(post, r'\+\d+ more')
        self.assertLessEqual(visible_length(post), 1000)
        self.assertEqual(self.command(7, 'done', '31', reply_to=copy).body['outcome'], 'accepted')
        self.worker.tick()
        edit = self.text()
        self.assertIn('· 31/60', edit)
        self.assertNotIn('31. ', edit)
        self.assertLessEqual(visible_length(edit), 1000)


    def test_the_limit_is_a_setting_and_telegram_caps_it(self) -> None:
        self.worker.limit = 99_999
        self.make('TLR big\n' + '\n'.join(f'shot {n:03d} ' + 'x' * 80 for n in range(1, 120)))
        self.assertLessEqual(visible_length(self.text()), 4096)
        self.assertIn('+', self.text())
        self.assertEqual(list_limit({}), 1000)
        self.assertEqual(list_limit({'T6_LIST_LIMIT': '2500'}), 2500)
        for bad in ('0', 'abc', '-3'):
            with self.assertRaises(ConfigError):
                list_limit({'T6_LIST_LIMIT': bad})


    def test_a_list_is_posted_and_pinned_in_every_linked_chat_and_topic(self) -> None:
        self.link('whole', -200, None)
        self.link('topic', -300, 9)
        self.link('other', -400, 3, 'p2')
        self.make()
        self.worker.tick()
        self.assertEqual(sorted((post['to'], post.get('topic')) for post in self.gateway.sent('/notify')), [(-300, 9), (-200, None), (CHAT, TOPIC)])
        with self.registry._transaction() as db:
            self.assertEqual(db.execute('SELECT chat_id, pinned FROM list_copies ORDER BY id').fetchall(), [(CHAT, 1), (-200, 1), (-300, 1)])
        pins = self.gateway.sent('/pin')
        self.assertEqual([pin['idempotency_key'] for pin in pins], ['list:pin:1', 'list:pin:2', 'list:pin:3'])
        self.assertEqual(sorted(pin['message_ref'] for pin in pins), sorted(post for post in range(1, 4)))
        self.worker.tick()
        self.assertEqual((len(self.gateway.sent('/notify')), len(self.gateway.sent('/pin'))), (3, 3))


    def test_a_reply_in_any_copy_edits_every_copy(self) -> None:
        self.link('whole', -200, None)
        self.link('topic', -300, 9)
        self.make()
        self.worker.tick()
        self.assertEqual(self.command(8, 'done', '2', reply_to=self.copy_in(-200), chat=-200, topic=5, message=77).body['outcome'], 'accepted')
        self.worker.tick()
        edits = self.gateway.sent('/edit')
        self.assertEqual(len(edits), 3)
        self.assertTrue(all('2. ☑ shot b' in edit['text'] for edit in edits))
        self.assertEqual(self.gateway.sent('/react')[-1], {'chat': -200, 'message_id': 77, 'emoji': '👍', 'idempotency_key': 'list:ack:cmd-2'})
        self.command(7, 'add', 'shot d', reply_to=self.copy_in(-300), chat=-300, topic=9, message=78)
        self.worker.tick()
        self.assertEqual(len(self.gateway.sent('/edit')), 6)


    def test_a_chat_linked_later_gets_the_open_lists_and_not_the_closed_ones(self) -> None:
        self.make()
        self.make('TLR second list\n- x')
        with self.registry._transaction() as db:
            db.execute("UPDATE packages SET state = 'closed' WHERE id = (SELECT package_id FROM lists WHERE name = 'second list')")
        self.link('late', -200, None)
        self.worker.tick()
        posts = [post for post in self.gateway.sent('/notify') if post['to'] == -200]
        self.assertEqual(len(posts), 1)
        self.assertIn('VFX shots', posts[0]['text'])
        self.worker.tick()
        self.assertEqual(len([post for post in self.gateway.sent('/notify') if post['to'] == -200]), 1)


    def test_unlinking_says_no_longer_synced_once_unpins_and_stops_editing(self) -> None:
        self.link('whole', -200, None)
        self.make()
        self.worker.tick()
        copy, gone = self.copy_in(CHAT), self.copy_in(-200)
        self.unlink('whole')
        self.worker.tick()
        notices = [edit for edit in self.gateway.sent('/edit') if edit['idempotency_key'].startswith('list:unsync')]
        self.assertEqual(len(notices), 1)
        self.assertIn('No longer synced', notices[0]['text'])
        self.assertNotIn('Reply to this list', notices[0]['text'])
        self.assertEqual(len(self.gateway.sent('/unpin')), 1)
        self.command(7, 'done', '1', reply_to=copy, message=90)
        self.worker.tick()
        self.assertEqual((len(self.gateway.sent('/unpin')), len([edit for edit in self.gateway.sent('/edit') if edit['idempotency_key'].startswith('list:unsync')])), (1, 1))
        self.assertEqual(len(self.gateway.sent('/edit')), 2)  # the notice and the edit of the one copy still synced
        self.command(7, 'done', '2', reply_to=gone, chat=-200, topic=None, message=91)
        self.assertIn('no lists here', self.replies()[-1])
        # Linked again: the chat gets a fresh copy of the list.
        self.link('whole', -200, None)
        self.worker.tick()
        self.assertEqual(len([post for post in self.gateway.sent('/notify') if post['to'] == -200]), 2)
        self.assertEqual(len(self.gateway.sent('/pin')), 3)


    def test_a_refused_pin_is_not_retried_and_a_busy_gateway_is(self) -> None:
        refusals = [(403, {'detail': 'not enough rights to pin'})]

        class Refusing(ListGateway):
            def send(self, method: str, path: str, headers: Any, body: bytes) -> tuple[int, dict[str, Any]]:
                if path == '/pin' and refusals:
                    self.calls.append((method, path, json.loads(body)))
                    return refusals[0]
                return super().send(method, path, headers, body)

        self.gateway = Refusing()
        self.worker = ListCopies(self.registry, GatewayClient(self.gateway, 'secret'))
        self.make()
        self.worker.tick()
        self.assertEqual(len(self.gateway.sent('/pin')), 1)
        with self.registry._transaction() as db:
            self.assertEqual(db.execute('SELECT pinned FROM list_copies').fetchone()[0], -1)
        self.assertEqual(self.gateway.sent('/edit'), [])  # the copy is still kept in sync
        self.command(7, 'done', '1', reply_to=self.copy_in(CHAT), message=95)
        self.worker.tick()
        self.assertEqual((len(self.gateway.sent('/pin')), len(self.gateway.sent('/edit'))), (1, 1))


    def test_a_busy_gateway_pin_is_tried_again(self) -> None:
        busy = [True]

        class Busy(ListGateway):
            def send(self, method: str, path: str, headers: Any, body: bytes) -> tuple[int, dict[str, Any]]:
                if path == '/pin' and busy:
                    self.calls.append((method, path, json.loads(body)))
                    return 503, {}
                return super().send(method, path, headers, body)

        self.gateway = Busy()
        self.worker = ListCopies(self.registry, GatewayClient(self.gateway, 'secret'))
        self.make()
        busy.clear()
        self.worker.tick()
        self.assertEqual(len(self.gateway.sent('/pin')), 2)
        with self.registry._transaction() as db:
            self.assertEqual(db.execute('SELECT pinned FROM list_copies').fetchone()[0], 1)


    def test_gateway_client_call_shapes_for_pin_unpin_and_delete(self) -> None:
        client = GatewayClient(self.gateway, 'secret')
        client.pin(5, 'k1')
        client.unpin(5, 'k2')
        client.delete(5, 600, 'k3')
        self.assertEqual(self.gateway.calls, [('POST', '/pin', {'message_ref': 5, 'idempotency_key': 'k1'}),
                                              ('POST', '/unpin', {'message_ref': 5, 'idempotency_key': 'k2'}),
                                              ('POST', '/delete', {'message_ref': 5, 'after_seconds': 600, 'idempotency_key': 'k3'})])


    def test_the_owner_drops_items_and_anyone_else_gets_one_line(self) -> None:
        copy = self.make()
        self.command(8, 'drop', '2', reply_to=copy, message=510)
        self.assertEqual(self.replies(), ['/drop: Only the owner of this list can do that'])
        self.assertEqual(self.history_rows(), [])
        self.assertEqual(self.command(7, 'drop', '2', reply_to=copy, message=511).body['outcome'], 'accepted')
        self.worker.tick()
        self.assertEqual(self.gateway.sent('/react')[-1]['message_id'], 511)
        self.assertEqual(self.text().split('\n')[0], '<b>TLR · VFX shots</b> · 0/2')
        self.assertNotIn('shot b', self.text())
        self.assertIn('3. ☐ shot c', self.text())
        self.assertEqual(self.history_rows(), [('drop', MAKER, 2, None)])
        self.assertEqual([row['item_text'] for row in Lists(self.registry).history(self.list_id()) if row['action'] == 'drop'], ['shot b'])
        self.command(7, 'drop', '2', reply_to=copy, message=512, key='again')
        self.assertEqual(self.replies()[-1], '/drop: There is no item 2')
        self.command(7, 'done', '2', reply_to=copy, message=513, key='dropped')
        self.assertEqual(self.replies()[-1], '/done: There is no item 2')


    def test_the_owner_hands_the_list_over_and_the_old_owner_loses_the_commands(self) -> None:
        copy = self.make()
        self.command(8, 'owner', OTHER, reply_to=copy, message=520)
        self.assertEqual(self.replies(), ['/owner: Only the owner of this list can do that'])
        self.command(7, 'owner', 't6n_' + '9' * 32, reply_to=copy, message=521, key='nobody')
        self.assertEqual(self.replies()[-1], '/owner: The new owner must be a known Person')
        self.assertEqual(self.command(7, 'owner', OTHER, reply_to=copy, message=522).body['outcome'], 'accepted')
        self.worker.tick()
        self.assertEqual(self.gateway.sent('/react')[-1]['message_id'], 522)
        self.assertEqual(self.history_rows(), [('owner', MAKER, None, OTHER)])
        self.command(7, 'close', '', reply_to=copy, message=523, key='old')
        self.assertEqual(self.replies()[-1], '/close: Only the owner of this list can do that')
        self.assertEqual(self.command(8, 'drop', '1', reply_to=copy, message=524).body['outcome'], 'accepted')
        with self.registry._transaction() as db:
            self.assertEqual(db.execute('SELECT owner FROM lists').fetchone()[0], OTHER)


    def test_an_at_name_is_looked_up_like_abang_does(self) -> None:
        copy = self.make()
        with patch.object(VerbAPI, '_vendor_person', lambda _self, mention: OTHER if mention == '@sam' else None):
            self.command(7, 'owner', '@nobody', reply_to=copy, message=530)
            self.assertEqual(self.replies(), ['/owner: No Person matches that mention.'])
            self.assertEqual(self.command(7, 'owner', '@sam', reply_to=copy, message=531).body['outcome'], 'accepted')
        self.assertEqual(self.history_rows(), [('owner', MAKER, None, OTHER)])


    def test_close_edits_and_unpins_every_copy_once_and_later_replies_get_no_reaction(self) -> None:
        self.link('whole', -200, None)
        self.make()
        self.worker.tick()
        copy, other = self.copy_in(CHAT), self.copy_in(-200)
        self.command(8, 'close', '', reply_to=copy, message=540)
        self.assertEqual(self.replies(), ['/close: Only the owner of this list can do that'])
        self.assertEqual(len(self.gateway.sent('/unpin')), 0)
        self.assertEqual(self.command(7, 'close', '', reply_to=other, chat=-200, topic=None, message=541).body['outcome'], 'accepted')
        self.worker.tick()
        closed = [edit for edit in self.gateway.sent('/edit') if 'Closed' in edit['text']]
        self.assertEqual(len(closed), 2)
        self.assertEqual(closed[0]['text'], '<b>TLR · VFX shots</b> · 0/3\n\n<i>Closed · see Notion</i>')
        self.assertEqual(sorted(unpin['idempotency_key'] for unpin in self.gateway.sent('/unpin')), ['list:unpin:1', 'list:unpin:2'])
        self.assertEqual(self.gateway.sent('/react')[-1]['message_id'], 541)
        self.assertEqual(self.history_rows(), [('close', MAKER, None, None)])
        with self.registry._transaction() as db:
            self.assertEqual(db.execute('SELECT closed_by FROM lists').fetchone()[0], MAKER)
            self.assertIsNotNone(db.execute('SELECT closed_at FROM lists').fetchone()[0])
        reacts, edits, replies = len(self.gateway.sent('/react')), len(self.gateway.sent('/edit')), len(self.replies())
        for command, args in (('done', '1'), ('add', 'more'), ('drop', '1'), ('owner', OTHER), ('close', '')):
            self.assertEqual(self.command(7, command, args, reply_to=copy, message=600, key=f'late-{command}').body['outcome'], 'rejected')
        self.assertEqual(len(self.replies()), replies)  # silence: no refusal line either
        self.worker.tick()
        self.worker.tick()
        self.assertEqual((len(self.gateway.sent('/react')), len(self.gateway.sent('/edit')), len(self.gateway.sent('/unpin')), len(self.gateway.sent('/pin'))), (reacts, edits, 2, 2))
        self.assertEqual(len(self.history_rows()), 1)


    def test_closing_before_the_copy_is_pinned_never_pins_it(self) -> None:
        self.assertEqual(self.command(7, 'list', 'TLR x\n- a').body['outcome'], 'accepted')
        self.worker.tick()
        with self.registry._transaction() as db:
            db.execute('UPDATE list_copies SET pinned = 0')
            db.execute("UPDATE packages SET state = 'closed', revision = revision + 1")
        self.worker.tick()
        self.assertEqual(len(self.gateway.sent('/pin')), 1)
        self.assertEqual(len(self.gateway.sent('/unpin')), 0)
        self.assertIn('Closed', self.gateway.sent('/edit')[-1]['text'])


    def test_copy_makes_a_new_open_list_with_only_the_unticked_items_linked_back(self) -> None:
        copy = self.make('TLR VFX shots\n- [x] a\n- b\n- c\n- d\n- e')
        self.command(7, 'drop', '5', reply_to=copy, message=550)
        self.command(7, 'copy', '', reply_to=copy, message=551, key='early')
        self.assertEqual(self.replies()[-1], '/copy: This list is still open. Close it first, then /copy it')
        self.command(7, 'close', '', reply_to=copy, message=552)
        self.command(8, 'copy', '', reply_to=copy, message=553, key='intruder')
        self.assertEqual(self.replies()[-1], '/copy: Only the owner of this list can do that')
        self.assertEqual(self.command(7, 'copy', '', reply_to=copy, message=554, key='copy-once').body['outcome'], 'accepted')
        self.command(7, 'copy', '', reply_to=copy, message=554, key='copy-once')  # the same push twice
        self.worker.tick()
        with self.registry._transaction() as db:
            rows = db.execute("SELECT p.id, p.state, l.copied_from, l.owner, l.name, p.deliverable_id FROM packages p JOIN lists l ON l.package_id = p.id ORDER BY p.rowid").fetchall()
            items = db.execute('SELECT number, text FROM list_items WHERE list_id = ? ORDER BY number', (rows[1][0],)).fetchall()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0][1:3], ('closed', None))
        self.assertEqual(rows[1][1:], ('open', rows[0][0], MAKER, 'VFX shots', 't6v_trailer'))
        self.assertEqual(items, [(1, 'b'), (2, 'c'), (3, 'd')])
        new = self.gateway.sent('/notify')[-1]
        self.assertEqual((new['to'], new['topic']), (CHAT, TOPIC))
        self.assertEqual(new['text'].split('\n\n')[1], '1. ☐ b\n2. ☐ c\n3. ☐ d')
        self.assertEqual(self.gateway.sent('/react')[-1]['message_id'], 554)
        self.assertEqual(self.history_rows(rows[0][0])[-1], ('copy', MAKER, None, rows[1][0]))
        self.assertEqual(self.history_rows(rows[0][0])[:2], [('drop', MAKER, 5, None), ('close', MAKER, None, None)])
        with self.registry._transaction() as db:
            self.assertEqual(db.execute("SELECT action, detail FROM list_history WHERE list_id = ? AND action = 'make'", (rows[1][0],)).fetchall(), [('make', f'copy of {rows[0][0]}')])
        # The new list is an ordinary open list: its copy is the reply target now.
        with self.registry._transaction() as db:
            new_copy = int(db.execute('SELECT message_id FROM list_copies WHERE list_id = ?', (rows[1][0],)).fetchone()[0])
        self.assertEqual(self.command(8, 'done', '1', reply_to=new_copy, message=555).body['outcome'], 'accepted')


    def test_nothing_to_copy_when_every_item_is_ticked_or_dropped(self) -> None:
        copy = self.make('TLR x\n- [x] a\n- b')
        self.command(7, 'drop', '2', reply_to=copy, message=560)
        self.command(7, 'close', '', reply_to=copy, message=561)
        self.command(7, 'copy', '', reply_to=copy, message=562, key='empty')
        self.assertEqual(self.replies()[-1], '/copy: Nothing to copy: every item is ticked or dropped')
        with self.registry._transaction() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM lists').fetchone()[0], 1)


    def test_owner_verbs_through_the_studio_verbs(self) -> None:
        names = {(v.noun, v.verb) for v in VERBS}
        self.assertTrue({('list', 'drop'), ('list', 'owner'), ('list', 'close'), ('list', 'copy')} <= names)
        self.make()
        list_id = self.list_id()

        def run(verb: str, actor: str, **values: Any) -> Any:
            entry = next(v for v in VERBS if (v.noun, v.verb) == ('list', verb))
            return invoke(entry, entry.input_model(list_id=list_id, **values), actor=actor, people=self.api.people, open_notion=lambda _: None)

        self.assertEqual(run('close', OTHER).model_dump()['rule'], 'owner')
        self.assertIsInstance(run('close', MAKER), Done)
        self.assertEqual(run('close', MAKER).model_dump()['reason'], 'This list is closed')


    def test_up_posts_and_pins_a_fresh_copy_and_moves_the_old_one(self) -> None:
        self.link('whole', -1002, None)
        self.make()
        self.worker.tick()
        old, other = self.copy_in(CHAT), self.copy_in(-1002)
        self.assertEqual(self.command(8, 'up', '', reply_to=old, message=60).body['outcome'], 'accepted')
        self.worker.tick()
        self.worker.tick()
        copies = self.chat_copies(CHAT)
        self.assertEqual([(row[1], row[2]) for row in copies], [('moved', 0), ('live', 1)])
        self.assertEqual(copies[0][4], copies[1][0])
        moved = [edit for edit in self.gateway.sent('/edit') if edit['idempotency_key'] == 'list:moved:1']
        self.assertEqual(len(moved), 1)
        self.assertTrue(moved[0]['text'].endswith('\nMoved ↓'))  # this test chat has no supergroup id, so no link
        self.assertNotIn('Reply to this list', moved[0]['text'])
        self.assertEqual([pin['idempotency_key'] for pin in self.gateway.sent('/unpin')], ['list:unpin:1'])
        self.assertIn('list:pin:3', [pin['idempotency_key'] for pin in self.gateway.sent('/pin')])
        self.assertEqual(self.gateway.sent('/react')[-1], {'chat': CHAT, 'message_id': 60, 'emoji': '👍', 'idempotency_key': 'list:ack:cmd-2'})
        # The other chat's copy is untouched: still live, pinned, not edited or unpinned.
        self.assertEqual([(row[1], row[2]) for row in self.chat_copies(-1002)], [('live', 1)])
        self.assertEqual(self.copy_in(-1002), other)
        self.assertEqual([edit['idempotency_key'] for edit in self.gateway.sent('/edit')], ['list:moved:1'])
        # Later edits go to the new copy (and the other chat's), not the moved one.
        self.command(7, 'done', '1', reply_to=copies[1][3], message=61)
        self.worker.tick()
        keys = [edit['idempotency_key'] for edit in self.gateway.sent('/edit')]
        self.assertEqual(sorted(keys), ['list:edit:2:2', 'list:edit:3:2', 'list:moved:1'])
        # Nothing repeats.
        self.worker.tick()
        self.assertEqual((len(self.gateway.sent('/edit')), len(self.gateway.sent('/unpin')), len(self.gateway.sent('/notify'))), (3, 1, 3))


    def test_the_moved_line_links_to_the_new_copy_in_a_supergroup(self) -> None:
        from t6.apps.worker.lists import _link
        self.assertEqual(_link(-1001234567, 9, 55), 'https://t.me/c/1234567/9/55')
        self.assertEqual(_link(-1001234567, None, 55), 'https://t.me/c/1234567/55')
        self.assertIsNone(_link(-5, None, 55))
        self.link('big', -1001234567, None)
        self.make()
        self.worker.tick()
        old = self.copy_in(-1001234567)
        self.command(8, 'up', '', reply_to=old, chat=-1001234567, topic=None, message=60)
        self.worker.tick()
        self.worker.tick()
        moved = [edit for edit in self.gateway.sent('/edit') if edit['idempotency_key'].startswith('list:moved:')]
        with self.registry._transaction() as db:
            new = db.execute("SELECT message_id FROM list_copies WHERE chat_id = -1001234567 AND state = 'live'").fetchone()[0]
        self.assertEqual(len(moved), 1)
        self.assertIn(f'<a href="https://t.me/c/1234567/{new}">Moved ↓</a>', moved[0]['text'])


    def test_up_on_a_moved_copy_wakes_again_and_the_same_command_twice_wakes_once(self) -> None:
        old = self.make()
        self.worker.tick()
        self.command(7, 'up', '', reply_to=old, key='same')
        self.command(7, 'up', '', reply_to=old, key='same')
        self.worker.tick()
        self.assertEqual(len(self.chat_copies(CHAT)), 2)
        self.command(7, 'up', '', reply_to=old, message=62)  # the moved copy still answers /up
        self.worker.tick()
        self.assertEqual([row[1] for row in self.chat_copies(CHAT)], ['moved', 'moved', 'live'])
        self.assertEqual({row[4] for row in self.chat_copies(CHAT)[:2]}, {3})
        self.command(7, 'done', '1', reply_to=old, message=63)  # but it no longer takes edits
        self.assertIn('Reply to a list', self.replies()[-1])


    def test_a_copy_not_posted_yet_is_replaced_without_an_edit(self) -> None:
        old = self.make()
        self.worker.tick()
        self.command(7, 'up', '', reply_to=old, key='k1')
        self.command(7, 'up', '', reply_to=old, key='k2')  # second wake before the worker ran
        self.worker.tick()
        self.worker.tick()
        self.assertEqual([row[1] for row in self.chat_copies(CHAT)], ['moved', 'moved', 'live'])
        self.assertEqual(len([post for post in self.gateway.sent('/notify') if post['to'] == CHAT]), 2)
        self.assertEqual([edit['idempotency_key'] for edit in self.gateway.sent('/edit')], ['list:moved:1'])


    def test_make_and_copy_refuse_a_chat_not_linked_to_the_lists_project_and_work_with_no_chat(self) -> None:
        lists = Lists(self.registry)
        for values in ({'deliverable': 't6v_trailer'}, {'project': 'p1'}):
            refused = lists.make({'text': 'TLR x\n- one', 'chat': -555, 'topic': None, **values}, actor=MAKER, idempotency_key=None)
            self.assertEqual((type(refused), getattr(refused, 'rule', None), getattr(refused, 'reason', None)),
                             (Refused, 'chat', "This chat isn't linked to the list's Project"))
        self.assertIsInstance(lists.make({'text': 'TLR x\n- one', 'chat': CHAT, 'topic': 999, 'deliverable': 't6v_trailer'}, actor=MAKER, idempotency_key=None), Refused)
        done = lists.make({'text': 'TLR x\n- one', 'deliverable': 't6v_trailer'}, actor=MAKER, idempotency_key=None)
        self.assertIsInstance(done, Done)
        assert isinstance(done, Done)
        with self.registry._transaction() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM list_copies').fetchone()[0], 0)  # no chat, nothing to post
            self.assertEqual(db.execute('SELECT COUNT(*) FROM lists').fetchone()[0], 1)
        list_id = done.result['list_id']
        self.assertIsInstance(lists.close({'list_id': list_id}, actor=MAKER, idempotency_key=None), Done)
        refused = lists.copy({'list_id': list_id, 'chat': -555, 'topic': None}, actor=MAKER, idempotency_key=None)
        self.assertEqual(getattr(refused, 'rule', None), 'chat')
        self.assertIsInstance(lists.copy({'list_id': list_id}, actor=MAKER, idempotency_key=None), Done)
        with self.registry._transaction() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM list_copies').fetchone()[0], 0)


    def test_wake_service_function_and_its_refusals(self) -> None:
        self.make()
        self.worker.tick()
        lists = Lists(self.registry)
        with self.registry._transaction() as db:
            list_id = db.execute('SELECT package_id FROM lists').fetchone()[0]
        refused = lists.wake(list_id, -555, None, MAKER)
        self.assertEqual((type(refused), getattr(refused, 'rule', None)), (Refused, 'chat'))
        self.assertEqual(getattr(lists.wake(list_id, CHAT, TOPIC, 't6n_' + '9' * 32), 'rule', None), 'person')
        done = lists.wake(list_id, CHAT, TOPIC, OTHER)
        self.assertIsInstance(done, Done)
        assert isinstance(done, Done)
        self.assertEqual(done.result['moved'], [1])
        with self.registry._transaction() as db:
            db.execute("UPDATE packages SET state = 'closed'")
        self.assertEqual(getattr(lists.wake(list_id, CHAT, TOPIC, OTHER), 'rule', None), 'state')



if __name__ == '__main__':
    unittest.main()
