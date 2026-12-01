"""Ad-hoc lists (spec #739, tracer #741), driven from outside: the gateway's pushed commands, the verbs, the worker tick and a fake gateway."""
import json
import os
import tempfile
import unittest
from typing import Any
from unittest.mock import patch

from test_abang import Gateway, MemoryRegistry
from t6.notion.testing import FakeNotion
from t6.package import PackageStore, delivery_kasado_since
from t6.person import People
from t6.preview import PreviewTokens
from t6.server import Request, ServerConfig, WebhookApp
from t6.server.queue import JobQueue
from t6.server.verbs import VerbAPI
from t6.verbs import VERBS, Ambiguous, Done, Refused, invoke
from t6.worker.gateway import GatewayClient
from t6.resolve.markers import ResolveMarker
from t6.resolve.testing import FakeMarkerReader
from t6.resolve.worker import ResolveQueue, markers_handler
from t6.worker.lists import ListCopies
from t6.worker.runner import Worker

MAKER, OTHER, STRANGER = 't6n_' + '1' * 32, 't6n_' + '2' * 32, 9
CHAT, TOPIC = -100, 7
STAMP, REF = 't6t_' + 'a' * 32, 'db1/Shows/show'


class ListGateway(Gateway):
    """The test gateway with a Telegram message id for every sent ref: 1000 plus the ref."""

    def send(self, method: str, path: str, headers: Any, body: bytes) -> tuple[int, dict[str, Any]]:
        if method == 'GET' and path.startswith('/notify/'):
            self.calls.append((method, path, {}))
            return 200, {'state': 'sent', 'telegram_message_id': 1000 + int(path.rsplit('/', 1)[1])}
        return super().send(method, path, headers, body)

    def sent(self, path: str) -> list[dict[str, Any]]:
        return [call[2] for call in self.calls if call[1] == path]


class ListTests(unittest.TestCase):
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
        self.api = VerbAPI(People(self.registry, PreviewTokens('test')), self.queue, {'gateway': 'gateway', 'resolve-secret': 'resolve'}, lambda _: FakeNotion().client(),
                           WebhookApp(self.queue, ServerConfig(), registry=self.registry))
        self.gateway = ListGateway()
        self.worker = ListCopies(self.registry, GatewayClient(self.gateway, 'secret'))
        self.updates = 0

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
            'Reply to a list with /add, /done or /undo.',
            'Reply to a list with /add, /done or /undo.',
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

    # `/tl` (#751): timelines, a Resolve read job that only reads, and marker colors imported as items.

    def stamped(self, stamp: str = STAMP, label: str = 'Ep1 v3', state: str = 'stamped') -> None:
        with self.registry._transaction() as db:
            db.execute("INSERT OR IGNORE INTO media_locations VALUES ('t6m_r', 'p1', 'p1', 'resolve-project', ?, 'working', 1, NULL)", (REF,))
            db.execute("INSERT INTO timelines (id, project_id, resolve_media_id, label, stamp_state) VALUES (?, 'p1', 't6m_r', ?, ?)", (stamp, label, state))

    def resolve_worker(self, reader: FakeMarkerReader) -> Worker:
        api = self.api

        class InProcess:
            def send(self, method: str, path: str, headers: Any, body: bytes) -> tuple[int, dict[str, Any]]:
                response = api(Request(method, path, headers, body))
                return response.status, dict(response.body) if response.body else {}
        return Worker(ResolveQueue(InProcess(), 'resolve-secret'), 'resolve', {'resolve.markers': markers_handler(reader)})

    def tap(self, who: int, data: str, key: str) -> Any:
        return self.api(Request('POST', '/tap', {'Authorization': 'Bearer gateway', 'X-Telegram-User-Id': str(who), 'Idempotency-Key': key},
                                json.dumps({'kind': 'tap', 'data': data, 'from': {'id': who}}).encode()))

    def reader(self) -> FakeMarkerReader:
        def marker(frame: int, color: str, name: str, note: str = '', timecode: str = '') -> ResolveMarker:
            return ResolveMarker(frame=frame, color=color, name=name, note=note, duration=1, timecode=timecode or f'01:00:{frame // 24:02d}:{frame % 24:02d}')
        reader = FakeMarkerReader()
        reader.add(REF, STAMP, 'Ep1 v3', [marker(48, 'Cyan', 'Fix flicker'), marker(96, 'Red', 'Wrong plate'), marker(120, 'Cyan', '', 'Roto edge'),
                                          marker(240, 'Cyan', 'Fix flicker')])
        return reader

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
        self.assertTrue(self.resolve_worker(reader).run_once())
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
            self.resolve_worker(reader).run_once()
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
        self.assertEqual(self.replies()[-1], 'Reply to a list with /add, /done or /undo.')
        self.stamped()
        self.command(7, 'tl', '', reply_to=copy, key='tl-ok')
        self.worker.tick()
        read = self.gateway.sent('/notify')[-1]['buttons'][0][0]['payload'].split(':')[1]
        self.tap(7, f'list-tl:{read}:0', 'pick')
        self.resolve_worker(FakeMarkerReader()).run_once()  # Resolve has no such timeline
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
        self.assertFalse(hasattr(FakeMarkerReader, 'stamp'))  # the reader has no write
        self.resolve_worker(self.reader()).run_once()
        with self.registry._transaction() as db:
            self.assertEqual(db.execute('SELECT * FROM timelines').fetchall(), before)
            self.assertEqual(db.execute("SELECT kind, state FROM internal_jobs").fetchall(), [('resolve.markers', 'done')])

    # `/tlsync` and `/tloff` (#752): the list follows the Timeline only when asked.

    @staticmethod
    def mk(frame: int, color: str, name: str, note: str = '') -> ResolveMarker:
        return ResolveMarker(frame=frame, color=color, name=name, note=note, duration=1, timecode=f'01:00:{frame // 24:02d}:{frame % 24:02d}')

    def attach(self, reader: FakeMarkerReader, copy: int, color: int = 0) -> None:
        """`/tl`, pick the one Timeline, pick the color at index `color` (Cyan first): items 2, 3, 4 of the standard reader."""
        n = self.updates + 1000
        self.command(7, 'tl', '', reply_to=copy, key=f'tl-{n}')
        self.worker.tick()
        read = self.gateway.sent('/notify')[-1]['buttons'][0][0]['payload'].split(':')[1]
        self.tap(7, f'list-tl:{read}:0', f'pick-{n}')
        self.resolve_worker(reader).run_once()
        self.worker.tick()
        self.tap(7, f'list-tc:{read}:{color}', f'color-{n}')
        self.worker.tick()

    def sync(self, reader: FakeMarkerReader, copy: int, who: int = 8, key: str | None = None) -> Any:
        response = self.command(who, 'tlsync', '', reply_to=copy, key=key)
        self.worker.tick()
        self.resolve_worker(reader).run_once()
        self.worker.tick()
        self.worker.tick()
        return response

    def items(self) -> list[tuple[Any, ...]]:
        with self.registry._transaction() as db:
            return db.execute('SELECT number, text, ticked_at IS NOT NULL, marker_removed_at IS NOT NULL, marker_frame FROM list_items ORDER BY number').fetchall()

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
        full = list(reader._timelines[(REF, STAMP)].markers)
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
        self.sync(FakeMarkerReader(), copy)  # Resolve has no timeline with that stamp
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
        self.assertEqual(self.replies()[-1], 'Reply to a list with /add, /done or /undo.')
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
        self.resolve_worker(reader).run_once()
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
        self.resolve_worker(reader).run_once()
        self.worker.tick()
        self.worker.tick()
        self.assertEqual(self.items(), before)
        self.assertEqual(self.gateway.sent('/notify')[-1]['text'], 'This list is closed, so nothing changed.')

    def test_tlsync_is_in_the_verb_catalogue(self) -> None:
        self.assertTrue({('list', 'sync'), ('list', 'detach')} <= {(verb.noun, verb.verb) for verb in VERBS})

    def test_only_command_input_is_stored_from_a_chat(self) -> None:
        self.make('TLR VFX shots\n- shot a')
        with self.registry._transaction() as db:
            dump = '\n'.join(db.iterdump())
            self.assertEqual(db.execute('SELECT COUNT(*) FROM linked_chat_messages').fetchone()[0], 0)
        self.assertIn('shot a', dump)  # the item is the command's input, kept in the list's own table
        self.assertNotIn('/list', dump)  # the message around it is not


if __name__ == '__main__':
    unittest.main()
