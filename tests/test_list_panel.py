"""The lists panel (spec #739, #749) over HTTP: item links, initData checked with a test Ed25519 key pair standing in for Telegram's, and ticks under the tapper's Person."""
import base64
import json
import os
import re
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from typing import Any
from unittest.mock import patch
from urllib.parse import urlencode

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

import sqlite3

from test_abang import MemoryRegistry
from test_lists import CHAT, MAKER, OTHER, TOPIC, ListGateway
from t6.domain.panel_links import is_token, panel_url
from t6.apps.server.init_data import InitDataError, data_check_string, parse_public_key, verify_init_data
from t6.integrations.notion.testing import FakeNotion
from t6.persons.person import People
from t6.preview import PreviewTokens
from t6.projects.registry.sqlite import _migrate
from t6.apps.server import Request, ServerConfig, WebhookApp
from t6.apps.server.http import PUBLIC_BODY_LIMITS, make_server
from t6.apps.server.panel import EXPIRED_MESSAGE, Panel, PanelConfig
from t6.apps.server.queue import JobQueue
from t6.apps.server.verbs import VerbAPI
from t6.apps.worker.gateway import GatewayClient
from t6.apps.worker.list_index import ListIndexSettings, ListMenus
from t6.apps.worker.lists import ListCopies
from http_helper import start_test_server

BOT_ID, BOT = 777000, 'sixto_bot'
TTL = 7 * 24 * 3600.0


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b'=').decode()


class ThreadedRegistry(MemoryRegistry):
    """The in-memory registry, usable from the HTTP server's threads (the requests of one test never overlap)."""

    def __init__(self) -> None:
        self.db = sqlite3.connect(':memory:', check_same_thread=False)
        self._clock = lambda: 123.0
        _migrate(self.db)
        self.db.commit()


class PanelTests(unittest.TestCase):
    def setUp(self) -> None:
        self.registry = ThreadedRegistry()
        self.addCleanup(self.registry.db.close)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, {'T6_PREVIEW_SIGNING_KEY': 'test'})
        env.start()
        self.addCleanup(env.stop)
        self.now = 1000.0
        self.registry._clock = lambda: self.now
        with self.registry._transaction() as db:
            db.execute('DELETE FROM chat_links')
            db.execute("INSERT INTO persons VALUES (?, 'staff', '[]', '[]', 7, 0, 1)", (MAKER,))
            db.execute("INSERT INTO persons VALUES (?, 'staff', '[]', '[]', 8, 0, 1)", (OTHER,))
            db.execute("INSERT INTO projects (id, revision, code, code_form, rotation, created_at) VALUES ('p1', 1, 'ABC123', 'abc123', 'in', 0)")
            db.execute("INSERT INTO chat_links VALUES ('link', 'p1', ?, ?, 'active')", (CHAT, TOPIC))
            db.execute("INSERT INTO deliverables (id, project_id, code, episode) VALUES ('t6v_trailer', 'p1', 'TLR', NULL)")
        self.queue = JobQueue(tmp.name + '/queue')
        self.app = WebhookApp(self.queue, ServerConfig(), registry=self.registry)
        self.api = VerbAPI(People(self.registry, PreviewTokens('test')), self.queue, {'gateway': 'gateway'}, lambda _: FakeNotion().client(), self.app)
        self.gateway = ListGateway()
        self.worker = ListCopies(self.registry, GatewayClient(self.gateway, 'secret'), bot_username=BOT, link_ttl=TTL)
        self.key = Ed25519PrivateKey.generate()  # stands in for Telegram's production key
        self.public = self.key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
        self.app.mount_panel(Panel(self.api, PanelConfig(self.public, BOT_ID), lambda: self.now))
        self.server = make_server(('127.0.0.1', 0), self.app.public, body_limits=PUBLIC_BODY_LIMITS)
        thread = start_test_server(self.server)
        self.addCleanup(thread.join)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f'http://127.0.0.1:{self.server.server_port}'
        self.make_list()

    # Helpers.

    def make_list(self) -> None:
        body = {'kind': 'command', 'command': 'list', 'args': 'TLR VFX shots\n- shot a\n- shot b', 'chat': CHAT, 'topic': TOPIC, 'message_id': 500, 'reply_to_message_id': None, 'from': {'id': 7}, 'text': '/list'}
        request = Request('POST', '/tap', {'Authorization': 'Bearer gateway', 'X-Telegram-User-Id': '7', 'Idempotency-Key': 'cmd-1'}, json.dumps(body).encode())
        self.assertEqual(self.api(request).body['outcome'], 'accepted')
        self.worker.tick()

    def copy_text(self) -> str:
        return str([call[2]['text'] for call in self.gateway.calls if call[1] in ('/notify', '/edit')][-1])

    def links(self) -> dict[int, str]:
        """Item number -> token, from the links in the latest text of the copy."""
        found = re.findall(r'(\d+)\. [☐☑] <a href="https://t\.me/sixto_bot\?startapp=([^"]+)">', self.copy_text())
        return {int(number): token for number, token in found}

    def init_data(self, token: str | None, user: int = 8, auth_date: float | None = None, key: Ed25519PrivateKey | None = None, **extra: str) -> str:
        fields = {'query_id': 'AAH', 'user': json.dumps({'id': user, 'first_name': 'X'}), 'auth_date': str(int(self.now if auth_date is None else auth_date)), **extra}
        if token is not None:
            fields['start_param'] = token
        fields['signature'] = b64((key or self.key).sign(data_check_string(BOT_ID, fields)))
        fields['hash'] = 'f' * 64  # Telegram's HMAC; t6 has no bot token and ignores it
        return urlencode(fields)

    def call(self, path: str, body: Any = None, method: str = 'POST', raw: bytes | None = None) -> tuple[int, Any]:
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        request = urllib.request.Request(self.base + path, data=data, method=method, headers={'Content-Type': 'application/json'})
        try:
            with urllib.request.urlopen(request) as response:
                text = response.read()
                return int(response.status), (json.loads(text) if response.headers.get_content_type() == 'application/json' else text.decode())
        except urllib.error.HTTPError as error:
            self.addCleanup(error.close)
            text = error.read()
            return error.code, json.loads(text) if text else None

    def open(self, token: str | None, request_id: str | None = None, **options: Any) -> tuple[int, Any]:
        body: dict[str, Any] = {'init_data': self.init_data(token, **options)}
        if request_id:
            body['request_id'] = request_id
        return self.call('/panel/open', body)

    def history_up(self) -> list[tuple[Any, ...]]:
        with self.registry._transaction() as db:
            return db.execute("SELECT action, actor FROM list_history WHERE action = 'up' ORDER BY id").fetchall()

    def act(self, token: str, action: str = 'tick', request_id: str = 'req-00001', **options: Any) -> tuple[int, Any]:
        return self.call('/panel/act', {'init_data': self.init_data(token, **options), 'action': action, 'request_id': request_id})

    def history(self) -> list[tuple[Any, ...]]:
        with self.registry._transaction() as db:
            return db.execute("SELECT action, actor, item_number FROM list_history WHERE action IN ('tick', 'untick') ORDER BY id").fetchall()

    # Links.

    def test_every_item_is_a_main_mini_app_link_with_a_short_random_token(self) -> None:
        links = self.links()
        self.assertEqual(sorted(links), [1, 2])
        self.assertEqual(len(set(links.values())), 2)
        self.assertTrue(all(is_token(token) and len(token) <= 64 for token in links.values()))
        self.assertIn(f'1. ☐ <a href="{panel_url(BOT, links[1])}">shot a</a>', self.copy_text())
        self.assertTrue(self.copy_text().startswith('<b>TLR · VFX shots</b> · 0/2'))

    def test_without_a_bot_username_items_stay_plain_text(self) -> None:
        plain = ListCopies(self.registry, GatewayClient(self.gateway, 'secret'))
        with self.registry._transaction() as db:
            db.execute('UPDATE packages SET revision = revision + 1')
        plain.tick()
        self.assertIn('1. ☐ shot a\n', self.copy_text())

    def test_a_struck_item_has_no_link_and_gets_it_back_when_its_marker_returns(self) -> None:
        old = self.links()[2]
        with self.registry._transaction() as db:
            db.execute('UPDATE list_items SET marker_removed_at = 5 WHERE number = 2')
            db.execute('UPDATE packages SET revision = revision + 1')
        self.worker.tick()
        self.assertEqual(sorted(self.links()), [1])
        self.assertEqual(self.copy_text().count('startapp='), 1)
        self.assertEqual(self.act(old)[0], 410)  # the old link went with the old revision
        with self.registry._transaction() as db:
            db.execute('UPDATE list_items SET marker_removed_at = NULL WHERE number = 2')
            db.execute('UPDATE packages SET revision = revision + 1')
        self.worker.tick()
        self.assertEqual(sorted(self.links()), [1, 2])

    def test_a_token_is_replaced_when_the_copy_is_edited_and_the_old_one_says_expired(self) -> None:
        first = self.links()
        self.assertEqual(self.open(first[1])[0], 200)
        self.assertEqual(self.act(first[1])[0], 200)
        self.worker.tick()  # the tick bumped the revision: the copy is edited with new links
        second = self.links()
        self.assertFalse(set(first.values()) & set(second.values()))
        status, body = self.open(first[1])
        self.assertEqual((status, body['message']), (410, EXPIRED_MESSAGE))
        self.assertEqual(self.open(second[1])[0], 200)

    def test_the_old_links_work_until_an_edit_has_gone_through(self) -> None:
        first = self.links()
        self.act(first[1])  # bumps the revision; the worker has not edited the copy yet
        self.assertEqual(self.open(first[2])[0], 200)

    def test_a_retried_edit_sends_the_same_links(self) -> None:
        self.act(self.links()[1])
        tokens = self.worker.tokens.for_items(1, 2, [1, 2])
        self.assertEqual(self.worker.tokens.for_items(1, 2, [1, 2]), tokens)

    def test_a_link_expires_after_seven_days(self) -> None:
        token = self.links()[1]
        self.now += TTL - 1
        self.assertEqual(self.open(token)[0], 200)
        self.now += 2
        self.assertEqual(self.open(token, auth_date=self.now)[0], 410)

    # The /lists lines (#750).

    def lists_message(self, bot: str = BOT, key: str = 'cmd-lists') -> str:
        body = {'kind': 'command', 'command': 'lists', 'args': '', 'chat': CHAT, 'topic': TOPIC, 'message_id': 600, 'reply_to_message_id': None, 'from': {'id': 8}, 'text': '/lists'}
        request = Request('POST', '/tap', {'Authorization': 'Bearer gateway', 'X-Telegram-User-Id': '8', 'Idempotency-Key': key}, json.dumps(body).encode())
        self.assertEqual(self.api(request).body['outcome'], 'accepted')
        ListMenus(self.registry, GatewayClient(self.gateway, 'secret'), ListIndexSettings(), bot).tick()
        return str([call[2]['text'] for call in self.gateway.calls if call[1] in ('/notify', '/edit') and str(call[2]['idempotency_key']).startswith('list:menu:')][-1])

    def line_token(self, text: str) -> str:
        found = re.findall(r'<a href="https://t\.me/sixto_bot\?startapp=([^"]+)">TLR · VFX shots · 0/2', text)
        self.assertEqual(len(found), 1)
        return str(found[0])

    def copies(self) -> list[tuple[Any, ...]]:
        with self.registry._transaction() as db:
            return db.execute('SELECT id, chat_id, topic_id, state, moved_to FROM list_copies ORDER BY id').fetchall()

    def test_a_lists_line_is_a_panel_link_and_a_tap_wakes_the_list_in_that_chat(self) -> None:
        token = self.line_token(self.lists_message())
        status, body = self.open(token, request_id='tap-00001')
        self.assertEqual((status, body['woke'], body['title']), (200, True, 'TLR · VFX shots'))
        self.assertEqual(self.copies(), [(1, CHAT, TOPIC, 'moved', 2), (2, CHAT, TOPIC, 'live', None)])
        self.assertEqual(self.history_up(), [('up', OTHER)])
        self.worker.tick()
        self.assertEqual(len(self.gateway.sent('/pin')), 2)
        self.assertEqual(len(self.gateway.sent('/unpin')), 1)
        self.assertIn('Moved ↓', [c[2]['text'] for c in self.gateway.calls if c[1] == '/edit'][-1])

    def test_a_retried_tap_wakes_once_and_a_new_opening_wakes_again(self) -> None:
        token = self.line_token(self.lists_message())
        self.assertEqual(self.open(token, request_id='tap-00001')[0], 200)
        self.assertEqual(self.open(token, request_id='tap-00001')[0], 200)
        self.assertEqual(len(self.copies()), 2)
        self.assertEqual(self.open(token, request_id='tap-00002')[0], 200)
        self.assertEqual(len(self.copies()), 3)

    def test_a_lists_token_expires_with_the_message_not_after_seven_days(self) -> None:
        token = self.line_token(self.lists_message())
        self.now += 599
        self.assertEqual(self.open(token)[0], 200)
        self.now += 2
        status, body = self.open(token, auth_date=self.now)
        self.assertEqual((status, body['error']), (410, 'expired'))
        self.assertEqual(len(self.copies()), 2)

    def test_the_chat_comes_from_the_token_and_a_lists_token_cannot_tick(self) -> None:
        token = self.line_token(self.lists_message())
        with self.registry._transaction() as db:
            db.execute("INSERT INTO chat_links VALUES ('link2', 'p1', -100999, NULL, 'active')")
            self.assertEqual(db.execute("SELECT chat_id, topic_id FROM list_tokens WHERE token = ?", (token,)).fetchone(), (CHAT, TOPIC))
        self.open(token)
        self.assertEqual({(c[1], c[2]) for c in self.copies()}, {(CHAT, TOPIC)})
        self.assertEqual(self.act(token)[0], 400)
        self.assertEqual(self.history(), [])

    def test_a_closed_list_or_unlinked_chat_is_refused_with_the_reason(self) -> None:
        token = self.line_token(self.lists_message())
        with self.registry._transaction() as db:
            db.execute("UPDATE chat_links SET state = 'inactive'")
        status, body = self.open(token)
        self.assertEqual((status, body['error']), (409, 'refused'))
        self.assertIn('linked', body['message'])
        self.assertEqual(len(self.copies()), 1)

    def test_without_a_bot_username_the_lines_stay_plain(self) -> None:
        text = self.lists_message(bot='')
        self.assertNotIn('<a ', text)
        self.assertIn('TLR · VFX shots · 0/2', text)

    # Open and act.

    def test_opening_a_link_shows_the_item(self) -> None:
        status, body = self.open(self.links()[2])
        self.assertEqual((status, body), (200, {'title': 'TLR · VFX shots', 'number': 2, 'text': 'shot b', 'ticked': False, 'closed': False}))

    def test_a_tick_is_recorded_under_the_tappers_person_and_makes_no_reaction(self) -> None:
        token = self.links()[1]
        status, body = self.act(token, user=8)
        self.assertEqual((status, body['ticked']), (200, True))
        self.assertEqual(self.history(), [('tick', OTHER, 1)])
        self.assertEqual(self.gateway.sent('/react'), [{'chat': CHAT, 'message_id': 500, 'emoji': '👍', 'idempotency_key': 'list:ack:cmd-1'}])
        self.worker.tick()
        self.assertEqual(len(self.gateway.sent('/react')), 1)
        self.assertIn('1. ☑ <a href', self.copy_text())
        self.assertIn('· 1/2', self.copy_text())

    def test_untick_and_a_retry_with_the_same_request_id_changes_nothing_twice(self) -> None:
        token = self.links()[1]
        self.act(token, 'tick', 'req-00001')
        self.act(token, 'tick', 'req-00001')
        self.assertEqual(len(self.history()), 1)
        status, body = self.act(token, 'untick', 'req-00002', user=7)
        self.assertEqual((status, body['ticked']), (200, False))
        self.assertEqual(self.history(), [('tick', OTHER, 1), ('untick', MAKER, 1)])

    def test_bad_requests_are_refused_and_change_nothing(self) -> None:
        token = self.links()[1]
        other = Ed25519PrivateKey.generate()
        stale = self.open(token, auth_date=self.now - 3601)
        self.assertEqual((stale[0], stale[1]['error']), (401, 'stale'))
        self.assertEqual(self.open(token, auth_date=self.now - 3599)[0], 200)
        self.assertEqual(self.open(token, auth_date=self.now + 3600)[1]['error'], 'stale')
        self.assertEqual(self.open(token, key=other)[1]['error'], 'signature')
        forged = self.init_data(token, user=8).replace('%22id%22%3A+8', '%22id%22%3A+7')
        self.assertIn('%22id%22%3A+7', forged)
        self.assertEqual(self.call('/panel/open', {'init_data': forged})[1]['error'], 'signature')
        retoken = self.init_data(token).replace(token, self.links()[2])
        self.assertEqual(self.call('/panel/open', {'init_data': retoken})[1]['error'], 'signature')  # another item's token cannot be swapped in
        unsigned = '&'.join(part for part in self.init_data(token).split('&') if not part.startswith('signature='))
        self.assertEqual(self.call('/panel/open', {'init_data': unsigned})[1]['error'], 'signature')
        self.assertEqual(self.call('/panel/open', {'init_data': 'user=1&hash=aa'})[1]['error'], 'signature')
        self.assertEqual(self.call('/panel/open', {'init_data': self.init_data(token) + '&auth_date=1'})[1]['error'], 'malformed')
        self.assertEqual(self.call('/panel/open', {})[0], 400)
        self.assertEqual(self.call('/panel/open', raw=b'[1]')[0], 400)
        self.assertEqual(self.call('/panel/open', raw=b'not json')[0], 400)
        self.assertEqual(self.history(), [])

    def test_an_unknown_telegram_user_is_refused(self) -> None:
        token = self.links()[1]
        self.assertEqual(self.open(token, user=99)[0], 403)
        self.assertEqual(self.act(token, user=99)[0], 403)
        with self.registry._transaction() as db:
            db.execute('UPDATE persons SET active = 0 WHERE telegram_id = 8')
        self.assertEqual(self.act(token, user=8)[0], 403)
        self.assertEqual(self.history(), [])

    def test_unknown_expired_and_replaced_tokens_say_the_link_expired(self) -> None:
        for token in ('nope', 'x' * 64, None):
            with self.subTest(token=token):
                self.assertEqual(self.open(token)[1], {'error': 'expired', 'message': EXPIRED_MESSAGE})
                self.assertEqual(self.act(token or 'none')[0], 410)
        self.assertEqual(self.history(), [])

    def test_a_closed_list_or_dropped_item_is_refused(self) -> None:
        token = self.links()[1]
        with self.registry._transaction() as db:
            db.execute("UPDATE packages SET state = 'closed' WHERE kind = 'list'")
        status, body = self.act(token)
        self.assertEqual((status, body['message']), (409, 'This list is closed'))
        with self.registry._transaction() as db:
            db.execute("UPDATE list_items SET dropped_at = 1 WHERE number = 1")
        self.assertEqual(self.open(token)[0], 410)

    def test_a_closed_copy_has_no_links_and_its_old_links_stop_working(self) -> None:
        token = self.links()[1]
        with self.registry._transaction() as db:
            db.execute("UPDATE packages SET state = 'closed', revision = revision + 1 WHERE kind = 'list'")
        self.worker.tick()
        self.assertNotIn('startapp', self.copy_text())
        self.assertEqual(self.open(token)[0], 410)

    def test_the_fold_does_not_count_link_urls(self) -> None:
        with self.registry._transaction() as db:
            for number in range(3, 7):
                db.execute("INSERT INTO list_items (list_id, number, text, source, added_by, added_at) SELECT list_id, ?, ?, source, added_by, added_at FROM list_items WHERE number = 1", (number, f'shot {number}'))
            db.execute('UPDATE packages SET revision = revision + 1 WHERE kind = \'list\'')
        # a limit that the plain text fits, and that the text plus six 60-character URLs would not
        folded = ListCopies(self.registry, GatewayClient(self.gateway, 'secret'), 400, BOT, TTL)
        folded.tick()
        self.assertNotIn(' more', self.copy_text())
        self.assertEqual(len(self.links()), 6)

    def test_act_needs_a_known_action_and_a_request_id(self) -> None:
        token = self.links()[1]
        self.assertEqual(self.act(token, 'drop')[0], 400)
        self.assertEqual(self.act(token, request_id='x')[0], 400)

    # The page, the config and the limits.

    def test_the_page_is_served_and_only_get_reads_it(self) -> None:
        status, page = self.call('/panel', method='GET')
        self.assertEqual(status, 200)
        self.assertIn('telegram-web-app.js', page)
        self.assertEqual(self.call('/panel', method='POST')[0], 405)
        self.assertEqual(self.call('/panel/open', method='GET')[0], 405)
        self.assertEqual(self.call('/panel/other', {})[0], 404)

    def test_a_large_body_is_refused_before_it_is_read(self) -> None:
        self.assertEqual(self.call('/panel/open', raw=b'x' * 8_001)[0], 413)
        self.assertEqual(self.call('/panel/act', raw=b'x' * 8_001)[0], 413)
        self.assertEqual(self.call('/panel', raw=b'x')[0], 413)
        self.assertEqual(self.app.public(Request('POST', '/panel/open', {}, b'x' * 8_001)).status, 413)

    def test_without_telegram_config_the_calls_answer_503(self) -> None:
        self.app.mount_panel(Panel(self.api, None, lambda: self.now))
        self.assertEqual(self.call('/panel/open', {})[0], 503)
        self.assertEqual(self.call('/panel', method='GET')[0], 200)

    def test_config_comes_from_the_environment_together(self) -> None:
        self.assertIsNone(PanelConfig.from_env({}))
        config = PanelConfig.from_env({'T6_TELEGRAM_BOT_ID': '777000', 'T6_TELEGRAM_MINIAPP_PUBLIC_KEY': self.public.hex()})
        assert config is not None
        self.assertEqual((config.bot_id, config.public_key), (BOT_ID, self.public))
        self.assertEqual(parse_public_key(b64(self.public)), self.public)
        for environ in ({'T6_TELEGRAM_BOT_ID': '1'}, {'T6_TELEGRAM_MINIAPP_PUBLIC_KEY': 'ab'}, {'T6_TELEGRAM_BOT_ID': 'x', 'T6_TELEGRAM_MINIAPP_PUBLIC_KEY': self.public.hex()}):
            with self.assertRaises(ValueError):
                PanelConfig.from_env(environ)
        with self.assertRaises(ValueError):
            parse_public_key('short')

    def test_init_data_check_needs_the_bot_id_in_the_signed_text(self) -> None:
        data = self.init_data('tok')
        self.assertEqual(verify_init_data(data, public_key=self.public, bot_id=BOT_ID, now=self.now).start_param, 'tok')
        with self.assertRaises(InitDataError):
            verify_init_data(data, public_key=self.public, bot_id=BOT_ID + 1, now=self.now)

    def test_the_edge_route_file_cannot_claim_the_panel_path(self) -> None:
        from t6.apps.server.routes import load_routes
        for path in ('/panel', '/panel/x'):
            with tempfile.TemporaryDirectory() as directory:
                filename = directory + '/routes.yaml'
                with open(filename, 'w') as file:
                    file.write('- {path: %s, verifier: sheets_hmac, secret_env: S, job_kind: k, queue: main}\n' % path)
                with self.assertRaises(ValueError):
                    load_routes(filename, {'S': 'x'})


if __name__ == '__main__':
    unittest.main()
