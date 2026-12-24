"""The Person confirms an AI agent's change with a tap on Telegram (#957, spec #873): tool call, API, card, tap route."""
import json
import os
import unittest
from typing import Any
from unittest.mock import patch

from t6.apps.ops.operator import ActionStore, OperatorService
from t6.apps.server.app import Request, ServerConfig, Grant, WebhookApp
from t6.apps.server.queue import JobQueue
from t6.apps.worker import QueueClient, Worker
from t6.apps.worker.gateway import GatewayClient
from t6.apps.worker.operator import CardDelivery, OperatorClient
from t6.integrations.notion.generated import ProjectsRow
from t6.integrations.notion.testing import FakeNotion, title
from t6.persons.person import People
from t6.preview import PreviewTokens
from test_agent_changes import AgentHarness
from test_ai_agents import OWNER, STAFF
from test_operator import GATEWAY_SECRET, FakeGateway
from test_server_app import InProcess

CHAT, OTHER_CHAT = 42, 99
DAY = 24 * 3600


class TapHarness(AgentHarness):
    def __init__(self, test: unittest.TestCase) -> None:
        self.case = test
        super().__init__(test)
        self.api.secrets['gateway'] = 'gateway'
        with self.registry._transaction() as db:
            db.execute('UPDATE persons SET telegram_id = ? WHERE id = ?', (CHAT, OWNER))
            db.execute('UPDATE persons SET telegram_id = ? WHERE id = ?', (OTHER_CHAT, STAFF))
        self.registry.set_code(self.project, 'EX01', actor='setup', idempotency_key='code', expected_revision=1)
        self.gateway = FakeGateway()
        self.taps = 0

    def tap_app(self, directory: str, queue: JobQueue) -> WebhookApp:
        service = OperatorService(self.registry, ActionStore(directory + '/actions', clock=lambda: self.registry._clock()), (CHAT,),
                                  people=People(self.registry, PreviewTokens('test')), clock=lambda: self.registry._clock())
        config = ServerConfig(operator_ids=(CHAT,), grants=(Grant('worker', operator=True, claim=frozenset({'main'}), submit=frozenset({'main'})),))
        self.queue = queue
        self.app = WebhookApp(queue, config, registry=self.registry, operator=service)
        return self.app

    def names_in_notion(self) -> None:
        """A Project and a Person with a name in a fake Notion, as the card reads them."""
        fake = FakeNotion()
        fake.add_snapshot_data_source('projects', 'projects')
        fake.add_snapshot_data_source('contacts', 'contacts')
        project = fake.add_page('projects', {ProjectsRow.notion_name('name'): title('Sample Film')})['id']
        contact = fake.add_page('contacts', {'Name': title('Sample Person')})['id']
        with self.registry._transaction() as db:
            db.executemany("INSERT INTO bindings (system, page_id, project_id, bound_at, active) VALUES ('notion', ?, ?, 0, 1)",
                           [(project.replace('-', ''), self.project), (contact.replace('-', ''), STAFF)])
        self.api.open_notion = lambda _: fake.client()
        self.api.data_sources.update(projects='projects', contacts='contacts')
        env = patch.dict(os.environ, {'T6_NOTION_TOKEN': 'fake'})
        env.start()
        self.case.addCleanup(env.stop)

    def drain(self) -> None:
        transport = InProcess(self.app)
        handlers = CardDelivery(OperatorClient(transport, 'worker'), GatewayClient(self.gateway, GATEWAY_SECRET)).handlers()
        worker = Worker(QueueClient(transport, 'worker'), 'main', handlers)
        while worker.run_once():
            pass

    def ask(self, verb: str = 'project__hold', **inputs: Any) -> str:
        """The agent previews and confirms a change that needs a tap; its card is delivered. Returns the change ID."""
        preview = self.tool('named-secret', verb, inputs or {'project': self.project, 'reason': 'Client Corp is late'})
        assert preview['outcome'] == 'preview', preview
        answer = self.confirm(preview['change'])
        assert answer['outcome'] == 'needs_person', answer
        self.drain()
        return str(preview['change'])

    def card(self) -> dict[str, Any]:
        assert len(self.gateway.messages) == 1, self.gateway.messages
        return self.gateway.messages[1]

    def tap(self, button: str = 'Confirm', who: int = CHAT, key: str | None = None) -> str:
        """Tap a button of the card as the Telegram user `who`, through the API's tap route."""
        self.taps += 1
        message = self.card()
        payload = self.payload[button]
        body = {'data': payload, 'from': {'id': who}, 'chat': CHAT, 'message_id': message['telegram_id']}
        headers = {'Authorization': 'Bearer gateway', 'X-Telegram-User-Id': str(who), 'Idempotency-Key': key or f'tap-{self.taps}'}
        response = self.api(Request('POST', '/tap', headers, json.dumps(body).encode()))
        assert response.status == 200, response
        self.drain()
        return str(response.body['outcome'])

    def remember_buttons(self) -> None:
        self.payload = {b['text']: b['payload'] for row in self.card()['buttons'] for b in row}

    def state(self, change: str) -> dict[str, Any]:
        return dict(self.tool('named-secret', 'change__get', {'change': change})['result'])

    def held(self) -> int:
        with self.registry._transaction() as db:
            return int(db.execute("SELECT COUNT(*) FROM audit WHERE action = 'project_hold'").fetchone()[0])

    def kept(self) -> list[tuple[str, Any, Any, Any]]:
        with self.registry._transaction() as db:
            return [tuple(row) for row in db.execute('SELECT state, inputs, token, plan FROM agent_changes')]

    def later(self, seconds: float) -> None:
        then = self.registry._clock() + seconds
        self.registry._clock = lambda: then


class TapTests(unittest.TestCase):
    def setUp(self) -> None:
        self.h = TapHarness(self)

    def asked(self) -> str:
        change = self.h.ask()
        self.h.remember_buttons()
        return change

    def test_the_confirm_saves_nothing_and_says_it_waits_for_the_tap(self) -> None:
        preview = self.h.tool('named-secret', 'project__hold', {'project': self.h.project, 'reason': 'late'})
        answer = self.h.confirm(preview['change'])
        self.assertEqual(answer['outcome'], 'needs_person')
        self.assertIn('tap', answer['reason'])
        self.assertIn('nothing is saved', answer['reason'])
        self.assertEqual(self.h.held(), 0)
        self.assertEqual(self.h.state(preview['change'])['state'], 'waiting_for_tap')

    def test_the_card_goes_to_the_persons_chat_and_says_who_and_what_with_names(self) -> None:
        self.h.names_in_notion()
        self.h.ask()
        card = self.h.card()
        self.assertEqual(card['chat'], CHAT)
        for text in ('helper', 'project hold', 'Sample Film [EX01]', 'Client Corp is late', 'held'):
            self.assertIn(text, card['text'])
        self.assertNotIn(self.h.project, card['text'])
        self.assertEqual([[b['text'] for b in row] for row in card['buttons']], [['Confirm', 'Decline']])

    def test_the_card_names_a_person(self) -> None:
        self.h.names_in_notion()
        self.h.ask('person__master-brief', person_id=STAFF, master_brief=True)
        self.assertIn('person_id: Sample Person', self.h.card()['text'])

    def test_a_card_names_the_project_by_its_code_when_notion_cannot_be_read(self) -> None:
        self.h.ask()
        self.assertIn('project_id: [EX01]', self.h.card()['text'])

    def test_a_repeated_confirm_sends_no_second_card(self) -> None:
        change = self.asked()
        self.assertEqual(self.h.confirm(change)['outcome'], 'needs_person')
        self.h.drain()
        self.assertEqual(self.h.gateway.sends, 1)

    def test_confirm_saves_once_also_when_the_tap_is_delivered_twice(self) -> None:
        change = self.asked()
        self.assertEqual(self.h.tap(key='update-1'), 'saved')
        self.assertEqual(self.h.tap(key='update-1'), 'already_handled')
        self.assertEqual(self.h.tap('Decline'), 'already_handled')
        self.assertEqual(self.h.held(), 1)
        self.assertIn('Saved', self.h.card()['text'])
        self.assertEqual(self.h.card()['buttons'], [])
        state = self.h.state(change)
        self.assertEqual((state['state'], state['result']['outcome']), ('done', 'done'))
        self.assertEqual(self.h.confirm(change), state['result'])
        self.assertEqual(self.h.kept(), [('done', None, None, None)])

    def test_the_history_shows_the_person_and_the_agent(self) -> None:
        self.asked()
        self.h.tap()
        audit = [a for a in self.h.registry.audit(self.h.project) if a.action == 'project_hold']
        self.assertEqual([(a.actor, a.agent) for a in audit], [(OWNER, 'helper')])
        with self.h.registry._transaction() as db:
            records = [tuple(r) for r in db.execute('SELECT verb, person, agent, ai_group FROM agent_writes')]
        self.assertEqual(records, [('project hold', OWNER, 'helper', 'tap')])

    def test_decline_saves_nothing(self) -> None:
        change = self.asked()
        self.assertEqual(self.h.tap('Decline'), 'declined')
        self.assertEqual(self.h.held(), 0)
        self.assertIn('Declined', self.h.card()['text'])
        state = self.h.state(change)
        self.assertEqual((state['state'], state['result']['rule']), ('declined', 'change_declined'))
        self.assertEqual(self.h.confirm(change)['rule'], 'change_declined')
        self.assertEqual(self.h.kept(), [('declined', None, None, None)])

    def test_only_the_persons_tap_counts(self) -> None:
        change = self.asked()
        with self.h.registry._transaction() as db:
            db.execute("INSERT INTO person_permissions VALUES (?, 'operator')", (STAFF,))
        self.assertEqual(self.h.tap(who=OTHER_CHAT), 'rejected')
        self.assertEqual(self.h.held(), 0)
        self.assertEqual(self.h.state(change)['state'], 'waiting_for_tap')
        self.assertEqual(self.h.app._operator.store.rejections()[-1][:2], ('not_allowed', OTHER_CHAT))  # type: ignore[union-attr]
        self.assertEqual(self.h.tap(), 'saved')

    def test_the_card_stays_valid_for_24_hours(self) -> None:
        self.asked()
        self.h.later(DAY - 60)
        self.assertEqual(self.h.tap(), 'saved')

    def test_after_24_hours_a_tap_saves_nothing_and_the_card_says_it_expired(self) -> None:
        change = self.asked()
        self.h.later(DAY + 1)
        self.assertEqual(self.h.tap(), 'expired')
        self.assertEqual(self.h.held(), 0)
        self.assertIn('expired', self.h.card()['text'])
        self.assertEqual(self.h.state(change)['state'], 'expired')
        self.assertEqual(self.h.confirm(change)['rule'], 'change_expired')

    def test_an_untapped_change_loses_its_inputs_after_24_hours(self) -> None:
        self.asked()
        self.assertTrue(self.h.kept()[0][1] and self.h.kept()[0][3])
        self.h.later(DAY + 1)
        self.h.tool('owner-secret', 'booking__list', {})
        self.assertEqual(self.h.kept(), [('expired', None, None, None)])

    def test_the_persons_permission_is_checked_again_at_the_tap(self) -> None:
        change = self.asked()
        with self.h.registry._transaction() as db:
            db.execute("DELETE FROM person_permissions WHERE person_id = ?", (OWNER,))
            db.execute("INSERT INTO person_permissions VALUES (?, 'unmasked')", (OWNER,))
        self.assertEqual(self.h.tap(), 'refused')
        self.assertEqual(self.h.held(), 0)
        self.assertIn('Not saved: needs operator', self.h.card()['text'])
        state = self.h.state(change)
        self.assertEqual((state['state'], state['result']['rule']), ('refused', 'permission'))
        self.assertEqual(self.h.kept(), [('refused', None, None, None)])

    def test_an_agent_that_was_switched_off_has_its_card_refused(self) -> None:
        self.asked()
        del self.h.api.ai_agents['named-secret']
        self.assertEqual(self.h.tap(), 'refused')
        self.assertEqual(self.h.held(), 0)

    def test_a_person_without_a_telegram_id_is_told_so(self) -> None:
        preview = self.h.tool('named-secret', 'project__hold', {'project': self.h.project, 'reason': 'late'})
        with self.h.registry._transaction() as db:
            db.execute('UPDATE persons SET telegram_id = NULL WHERE id = ?', (OWNER,))
        refused = self.h.confirm(preview['change'])
        self.assertEqual((refused['outcome'], refused['rule']), ('refused', 'telegram'))
        self.assertIn('Telegram ID', refused['reason'])
        self.h.drain()
        self.assertEqual(self.h.gateway.sends, 0)
        self.assertEqual(self.h.state(preview['change'])['state'], 'previewed')

    def test_a_server_without_operator_cards_refuses(self) -> None:
        preview = self.h.tool('named-secret', 'project__hold', {'project': self.h.project, 'reason': 'late'})
        self.h.app._operator = None
        self.assertEqual(self.h.confirm(preview['change'])['rule'], 'config')

    def test_an_approval_card_or_no_preview_verb_waits_for_the_next_ticket(self) -> None:
        for name, body in (('project__link-chat', {'project': self.h.project, 'chat': -100}), ('list__close', {'list_id': 'x'})):
            with self.subTest(name):
                self.assertEqual(self.h.tool('named-secret', name, body)['rule'], 'ai_agent_tap')


if __name__ == '__main__':
    unittest.main()
