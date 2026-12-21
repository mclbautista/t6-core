"""`/lists` (spec #739, #748): the index of open lists, driven by the pushed command, the worker tick and the fake gateway."""
import json
import unittest
from datetime import datetime
from typing import Any

import test_lists
from t6.domain.list_index import ListRow, render_line, render_lines
from t6.domain.studio_time import MANILA
from t6.apps.server import Request
from t6.apps.worker.__main__ import ConfigError, list_index_settings
from t6.apps.worker.gateway import GatewayClient
from t6.apps.worker.list_index import ListIndexSettings, ListMenus

BASE = datetime(2026, 12, 1, 10, 0, tzinfo=MANILA).timestamp()  # Tuesday
HOUR, DAY = 3600.0, 86400.0


class ListIndexTests(test_lists.ListCase):
    def setUp(self) -> None:
        super().setUp()
        self.now = BASE
        self.registry._clock = lambda: self.now
        with self.registry._transaction() as db:
            db.execute("INSERT INTO deliverables (id, project_id, code, episode) VALUES ('t6v_veo', 'p1', 'VEO', NULL)")
        self.menus = ListMenus(self.registry, GatewayClient(self.gateway, 'secret'))

    def at(self, when: float, args: str, who: int = 7) -> int:
        self.now = when
        return self.make(args, who)

    def tick_item(self, when: float, copy: int, number: str, who: int = 7) -> None:
        self.now = when
        self.assertEqual(self.command(who, 'done', number, reply_to=copy).body['outcome'], 'accepted')

    def three(self) -> None:
        """Alpha: made 10 days ago, untouched. Bravo: ticked on Sunday. Charlie: two ticks today."""
        self.at(BASE - 10 * DAY, 'TLR Alpha\n- a1\n- a2')
        bravo = self.at(BASE - 3 * DAY, 'TLR Bravo\n- b1\n- b2')
        self.tick_item(BASE - 2 * DAY, bravo, '1')
        charlie = self.at(BASE - 2 * HOUR, 'VEO Charlie\n- c1\n- c2')
        self.tick_item(BASE - HOUR, charlie, '1-2')
        self.now = BASE

    def lists(self, who: int = 7, args: str = '', **kwargs: Any) -> Any:
        return self.command(who, 'lists', args, **kwargs)

    def shown(self) -> list[dict[str, Any]]:
        self.menus.tick()
        return [call[2] for call in self.gateway.calls if call[1] in ('/notify', '/edit') and str(call[2]['idempotency_key']).startswith('list:menu:')]

    def test_open_lists_most_recently_touched_first_with_progress_and_date_marker(self) -> None:
        self.three()
        self.assertEqual(self.lists().body['outcome'], 'accepted')
        sent = self.shown()
        self.assertEqual(len(sent), 1)
        self.assertEqual((sent[0]['to'], sent[0]['topic']), (test_lists.CHAT, test_lists.TOPIC))
        self.assertEqual(sent[0]['text'], '<b>Open lists · ABC123</b>\n\nVEO · Charlie · 2/2 · +2 today\nTLR · Bravo · 1/2 · last Sun 29 Nov\n⏸ TLR · Alpha · 0/2 · last Sat 21 Nov')

    def test_the_message_is_deleted_after_the_delay_once(self) -> None:
        self.three()
        self.lists()
        self.shown()
        self.menus.tick()
        deletes = self.gateway.sent('/delete')
        self.assertEqual(len(deletes), 1)
        self.assertEqual(deletes[0]['after_seconds'], 600)
        self.assertEqual(deletes[0]['message_ref'], self.gateway.keys[[c for c in self.gateway.sent('/notify') if c['idempotency_key'].startswith('list:menu:')][0]['idempotency_key']])

    def test_a_word_filters_by_list_name_or_deliverable(self) -> None:
        self.three()
        self.lists(args='bravo')
        self.lists(args='veo')
        first, second = self.shown()
        self.assertEqual(first['text'], '<b>Open lists · ABC123</b> · “bravo”\n\nTLR · Bravo · 1/2 · last Sun 29 Nov')
        self.assertIn('VEO · Charlie', second['text'])
        self.assertNotIn('Bravo', second['text'])
        self.lists(args='nothing')
        self.assertTrue(self.shown()[-1]['text'].endswith('No open lists.'))

    def test_closed_lists_are_left_out_and_the_size_is_a_setting(self) -> None:
        self.three()
        self.menus.settings = ListIndexSettings(size=2, idle_days=1, delete_minutes=1)
        self.lists()
        text = self.shown()[0]['text']
        self.assertEqual(text.count('\n'), 5)
        self.assertTrue(text.endswith('+1 more'))
        self.assertNotIn('Alpha', text)
        self.assertEqual(self.gateway.sent('/delete')[0]['after_seconds'], 60)
        self.assertIn('⏸ TLR · Bravo', text)
        with self.registry._transaction() as db:
            db.execute("UPDATE packages SET state = 'closed' WHERE id = (SELECT package_id FROM lists WHERE name = 'Charlie')")
        self.lists()
        self.assertNotIn('Charlie', self.shown()[-1]['text'])

    def test_a_chat_with_several_projects_asks_which_first(self) -> None:
        self.three()
        self.link('link2', test_lists.CHAT, test_lists.TOPIC, 'p2')
        with self.registry._transaction() as db:
            db.execute("INSERT INTO deliverables (id, project_id, code, episode) VALUES ('t6v_other', 'p2', 'ZZZ', NULL)")
        self.make('ZZZ Delta\n- d1')
        self.lists()
        asked = self.shown()
        self.assertEqual(asked[0]['text'], 'Which Project?')
        self.assertEqual([row[0]['text'] for row in asked[0]['buttons']], ['ABC123', 'P2'])
        with self.registry._transaction() as db:
            menu = db.execute('SELECT id FROM list_menus').fetchone()[0]

        def tap(who: int, n: int) -> Any:
            return self.api(Request('POST', '/tap', {'Authorization': 'Bearer gateway', 'X-Telegram-User-Id': str(who), 'Idempotency-Key': f'm{who}{n}'},
                                    json.dumps({'kind': 'tap', 'data': f'lists-project:{menu}:{n}', 'from': {'id': who}}).encode()))

        self.assertEqual(tap(8, 1).body['outcome'], 'rejected')
        self.assertEqual(tap(7, 5).body['outcome'], 'rejected')
        self.assertEqual(tap(7, 1).body['outcome'], 'accepted')
        shown = self.shown()
        self.assertEqual(len(self.gateway.sent('/delete')), 1)
        self.assertEqual(shown[-1]['text'], '<b>Open lists · P2</b>\n\nZZZ · Delta · 0/1 · last Tue 1 Dec')
        self.assertEqual(shown[-1]['message_ref'], self.gateway.keys[asked[0]['idempotency_key']])
        self.assertEqual(tap(7, 0).body['outcome'], 'rejected')

    def test_in_a_dm_the_lists_you_own_or_ticked_in_and_a_project_code_gives_that_project(self) -> None:
        self.three()
        with self.registry._transaction() as db:
            bravo = db.execute("SELECT message_id FROM list_copies c JOIN lists l ON l.package_id = c.list_id WHERE l.name = 'Bravo'").fetchone()[0]
        self.tick_item(BASE - HOUR, bravo, '2', who=8)
        self.now = BASE
        self.assertEqual(self.lists(8, chat=8, topic=None).body['outcome'], 'accepted')
        self.assertEqual(self.lists(7, chat=7, topic=None).body['outcome'], 'accepted')
        self.assertEqual(self.lists(8, 'abc123', chat=8, topic=None).body['outcome'], 'accepted')
        self.assertEqual(self.lists(7, 'alp', chat=7, topic=None).body['outcome'], 'accepted')
        mine, owner, project, word = self.shown()
        self.assertEqual((mine['to'], 'topic' in mine), (8, False))
        self.assertEqual(mine['text'], '<b>Open lists</b>\n\nTLR · Bravo · 2/2 · +1 today')
        self.assertEqual(owner['text'].count('\n'), 4)
        self.assertEqual(project['text'].count('\n'), 4)
        self.assertTrue(project['text'].startswith('<b>Open lists · ABC123</b>'))
        self.assertEqual(word['text'], '<b>Open lists</b> · “alp”\n\n⏸ TLR · Alpha · 0/2 · last Sat 21 Nov')

    def test_refusals(self) -> None:
        self.assertEqual(self.lists(test_lists.STRANGER).body['outcome'], 'rejected')
        self.assertEqual(self.lists(7, chat=-999, topic=None).body['outcome'], 'rejected')
        self.assertEqual(self.replies(), ["I don't know you yet. Ask a coordinator to add you before you use lists.",
                                          "This chat isn't linked to a Project, so there are no lists here."])
        self.menus.tick()
        self.assertEqual(self.gateway.sent('/delete'), [])

    def test_the_same_command_twice_posts_once(self) -> None:
        self.three()
        self.lists(key='same')
        self.lists(key='same')
        self.assertEqual(len(self.shown()), 1)

    def test_lines_are_built_by_one_function_that_takes_the_rows(self) -> None:
        row = ListRow('l', 'TLR', None, 'A <b> & c', 1, 3, BASE - 8 * DAY, 0, None)
        self.assertEqual(render_line(row, BASE, 7), '⏸ TLR · A &lt;b&gt; &amp; c · 1/3 · last Mon 23 Nov')
        self.assertEqual(render_lines([row], BASE, 7, lambda r, now, idle: f'<a>{r.name}</a>'), ['<a>A <b> & c</a>'])

    def test_with_a_bot_each_group_line_is_a_link_that_lives_as_long_as_the_message_and_a_dm_has_none(self) -> None:
        self.three()
        self.menus = ListMenus(self.registry, GatewayClient(self.gateway, 'secret'), ListIndexSettings(), 'sixto_bot')
        self.lists()
        text = str(self.shown()[0]['text'])
        self.assertEqual(text.count('<a href="https://t.me/sixto_bot?startapp='), 3)
        with self.registry._transaction() as db:
            rows = db.execute("SELECT kind, chat_id, topic_id, copy_id, item_number, expires_at - created_at FROM list_tokens").fetchall()
        self.assertEqual(rows, [('lists', test_lists.CHAT, test_lists.TOPIC, None, None, 600.0)] * 3)
        self.gateway.calls.clear()
        self.lists(7, chat=7, topic=None, key='dm')
        self.assertNotIn('<a ', str(self.shown()[-1]['text']))

    def test_settings(self) -> None:
        self.assertEqual(list_index_settings({}), ListIndexSettings(15, 7, 10))
        self.assertEqual(list_index_settings({'T6_LISTS_SIZE': '5', 'T6_LISTS_IDLE_DAYS': '3', 'T6_LISTS_DELETE_MINUTES': '2'}), ListIndexSettings(5, 3, 2))
        for name in ('T6_LISTS_SIZE', 'T6_LISTS_IDLE_DAYS', 'T6_LISTS_DELETE_MINUTES'):
            for bad in ('0', 'x', '-1'):
                with self.assertRaises(ConfigError):
                    list_index_settings({name: bad})


def load_tests(loader: unittest.TestLoader, tests: unittest.TestSuite, pattern: str | None) -> unittest.TestSuite:
    """Run only the tests of this module, not the ones `ListTests` already runs."""
    return unittest.TestSuite(ListIndexTests(name) for name in vars(ListIndexTests) if name.startswith('test_'))


if __name__ == '__main__':
    unittest.main()
