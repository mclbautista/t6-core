"""The Person confirms an AI agent's change with a tap on Telegram (#957, #958, spec #873): tool call, API, card, tap route."""
import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from t6.apps import cli
from t6.apps.mcp import MCPServer
from t6.apps.ops.operator import ActionStore, OperatorService
from t6.apps.server.app import Request, Response, ServerConfig, Grant, WebhookApp
from t6.apps.server.queue import JobQueue
from t6.apps.worker import QueueClient, Worker
from t6.apps.server.verbs import VerbAPI
from t6.apps.worker.gateway import GatewayClient
from t6.apps.worker.internal_queue import InternalJobQueue, InternalQueueClient
from t6.apps.worker.operator import CardDelivery, OperatorClient
from t6.deliverables.vfxprep.plans import stamp_for
from t6.drives import Drive
from t6.drives.sqlite import SqliteDriveStore
from t6.integrations.google.testing import FakeSheets
from t6.integrations.resolve.agent_jobs import ResolveAgentJobs, agent_identity
from t6.integrations.frameio.testing import FakeFrameio
from t6.integrations.notion.generated import MeetingNotesRow, ProjectsRow
from t6.integrations.notion.testing import FakeNotion, date, package_spec_properties, rich_text, show_profile_properties, title
from t6.persons.person import People
from t6.preview import PreviewTokens
from t6.projects.start import ProjectStartStore
from t6.verbs import VERBS
from test_agent_changes import AgentHarness
from test_ai_agents import OWNER, STAFF
from test_operator import GATEWAY_SECRET, FakeGateway
from test_project_start import FakeFrameioWriter
from test_server_app import InProcess
from test_vfxprep_plans import state
import test_vfxprep_writes
from test_vfxprep_writes import HOST, PACKAGE, REF, SHOT, clipped

CHAT, OTHER_CHAT = 42, 99


class FakeSheet:
    """A Drive workbook with no tabs."""
    workbook = 'configured'

    def tabs(self) -> dict[str, list[list[Any]]]:
        return {}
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

    def tap(self, button: str = 'Confirm', who: int = CHAT, key: str | None = None, number: int | None = None) -> str:
        """Tap a button of the card (or of card `number`, when there are several) as the Telegram user `who`, through the API's tap route."""
        self.taps += 1
        message = self.card() if number is None else self.gateway.messages[number]
        payload = self.payload[button]
        body = {'data': payload, 'from': {'id': who}, 'chat': CHAT, 'message_id': message['telegram_id']}
        headers = {'Authorization': 'Bearer gateway', 'X-Telegram-User-Id': str(who), 'Idempotency-Key': key or f'tap-{self.taps}'}
        response = self.api(Request('POST', '/tap', headers, json.dumps(body).encode()))
        assert response.status == 200, response
        self.drain()
        return str(response.body['outcome'])

    def remember_buttons(self, number: int | None = None) -> None:
        message = self.card() if number is None else self.gateway.messages[number]
        self.payload = {b['text']: b['payload'] for row in message['buttons'] for b in row}

    def state(self, change: str) -> dict[str, Any]:
        return dict(self.tool('named-secret', 'change__get', {'change': change})['result'])

    def held(self) -> int:
        with self.registry._transaction() as db:
            return int(db.execute("SELECT COUNT(*) FROM audit WHERE action = 'project_hold'").fetchone()[0])

    def kept(self) -> list[tuple[str, Any, Any, Any]]:
        with self.registry._transaction() as db:
            return [tuple(row) for row in db.execute('SELECT state, inputs, token, plan FROM agent_changes')]

    def writes(self) -> list[tuple[str, str, str, str]]:
        """The records of finished agent writes, read from the database: no call of the agent."""
        with self.registry._transaction() as db:
            return [tuple(row) for row in db.execute('SELECT verb, person, agent, ai_group FROM agent_writes')]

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

    def test_a_nas_folder_path_in_media_link_is_shown_in_full_and_saved_only_at_the_tap(self) -> None:
        folder = '/nas/synthetic/Sample Show/Episode 01/Turnover 2026-12-24/Audio'
        def linked() -> list[str]:
            listed = self.h.tool('owner-secret', 'media__list', {'owner': self.h.project})
            return [location['ref'] for location in listed['result']['locations'] if location['ref'] == folder]
        change = self.h.ask('media__link', owner=self.h.project, kind='nas-path', ref=folder, role='backup')
        self.h.remember_buttons()
        self.assertIn(f'ref: {folder}\n', self.h.card()['text'])
        self.assertEqual(linked(), [])
        self.assertEqual(self.h.state(change)['state'], 'waiting_for_tap')
        self.assertEqual(self.h.tap(), 'saved')
        self.assertEqual(linked(), [folder])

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



class ChangedDataTests(unittest.TestCase):
    """At the tap the API makes a new Preview: the same plan is saved, another one is shown and asked about again (#958)."""

    def setUp(self) -> None:
        self.h = TapHarness(self)

    def asked_to_cancel(self) -> str:
        """A Booking the agent asks to cancel; its card is delivered."""
        booked = self.h.confirm(self.h.preview()['change'])
        self.booking = booked['result']['booking_id']
        change = self.h.ask('booking__cancel', booking=self.booking)
        self.h.remember_buttons()
        return change

    def move(self) -> None:
        preview = self.h.tool('named-secret', 'booking__move', {'booking': self.booking, 'start': '2026-11-21T10:00:00+08:00',
                                                               'end': '2026-11-21T13:00:00+08:00'})
        assert self.h.confirm(preview['change'])['outcome'] == 'done'

    def test_a_changed_plan_saves_nothing_and_the_card_asks_again_with_it(self) -> None:
        change = self.asked_to_cancel()
        self.move()
        self.assertEqual(self.h.tap(), 'changed')
        self.assertEqual([b['cancelled'] for b in self.h.bookings()], [False])
        card = self.h.card()
        self.assertIn('data changed', card['text'])
        self.assertIn('2026-11-21', card['text'])
        self.assertNotIn('2026-11-20', card['text'])
        self.assertEqual(self.h.state(change)['state'], 'waiting_for_tap')
        self.h.remember_buttons()
        self.assertEqual(self.h.tap(), 'saved')
        self.assertEqual([b['cancelled'] for b in self.h.bookings()], [True])

    def test_the_old_cards_confirm_does_not_save_the_new_plan(self) -> None:
        self.asked_to_cancel()
        self.move()
        self.assertEqual(self.h.tap(key='update-1'), 'changed')
        self.assertEqual(self.h.tap(key='update-1'), 'already_handled')
        self.assertEqual(self.h.tap(), 'changed')  # the buttons remembered are those of the first card
        self.assertEqual([b['cancelled'] for b in self.h.bookings()], [False])
        self.assertEqual(self.h.tap('Decline'), 'declined')

    def test_the_new_id_of_a_media_location_does_not_count_as_a_change(self) -> None:
        self.h.ask('media__link', owner=self.h.project, kind='nas-path', ref='/nas/EX01', role='master')
        self.h.remember_buttons()
        self.assertEqual(self.h.tap(), 'saved')

    def test_a_timelines_generated_stamp_does_not_count_as_a_change(self) -> None:
        linked = self.h.post('owner-secret', '/v1/media/link', {'owner': self.h.project, 'kind': 'resolve-project', 'ref': 'db/EX01', 'role': 'master'}).body
        self.h.post('owner-secret', '/v1/media/link', {'owner': self.h.project, 'kind': 'resolve-project', 'ref': 'db/EX01', 'role': 'master',
                                                      'idempotency_key': linked['plan']['idempotency_key'], 'confirm': linked['token']})
        change = self.h.ask('timeline__link', project=self.h.project, timeline='Cut 1', host='mac1')
        self.h.remember_buttons()
        self.assertEqual(self.h.tap(), 'saved')
        stamp = self.h.state(change)['result']['result']['stamp']

        preview = self.h.tool('named-secret', 'timeline__restamp', {'project': self.h.project, 'timeline': 'Cut 2', 'stamp': stamp, 'host': 'mac1'})
        self.h.confirm(preview['change'])
        self.h.drain()
        self.h.remember_buttons(2)
        self.assertEqual(self.h.tap(number=2), 'saved')


class MappingFileTests(unittest.TestCase):
    """`drive mapping apply` with a file's text: the same plan as the file through the t6 command, saved at the tap (#959)."""

    def test_the_text_gives_the_same_plan_as_the_file_and_the_tap_stores_it(self) -> None:
        h = TapHarness(self)
        with h.registry._transaction() as db:
            db.execute("INSERT INTO person_permissions VALUES (?, 'drives')", (OWNER,))
        text = json.dumps([{'name': 'SYNTHETIC SHOW', 'project': h.project, 'certain': True}])
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / 'mapping.json'
        path.write_text(text, encoding='utf-8')
        out = io.StringIO()
        with patch.dict(os.environ, {'T6_API_URL': h.url, 'T6_API_SECRET': 'owner-secret'}), contextlib.redirect_stdout(out):
            cli.main(['drive', 'mapping', 'apply', '--file', str(path)])
        from_file = json.loads(out.getvalue())
        from_text = h.tool('named-secret', 'drive__mapping__apply', {'file_contents': text})
        self.assertEqual((from_file['outcome'], from_text['outcome']), ('preview', 'preview'), (from_file, from_text))

        def mapping(plan: dict[str, Any]) -> Any:
            return plan['mapping']
        self.assertEqual(mapping(from_text['plan']), mapping(from_file['plan']))
        change = from_text['change']
        self.assertEqual(h.confirm(change)['outcome'], 'needs_person')
        h.drain()
        h.remember_buttons()
        self.assertEqual(h.tap(), 'saved')
        self.assertEqual(mapping(h.state(change)['result']['result']), mapping(from_file['plan']))
        with h.registry._transaction() as db:
            self.assertEqual([tuple(row) for row in db.execute('SELECT project_id FROM drive_project_mapping')], [(h.project,)])


class NoPreviewTests(unittest.TestCase):
    """A `tap` verb with no Preview: the card shows what the agent sent and nothing runs before the tap (#958)."""

    def setUp(self) -> None:
        self.h = TapHarness(self)
        values = {'project': self.h.project, 'code': 'Spot', 'template': 'TVC'}
        preview = self.h.post('owner-secret', '/v1/deliverable/define', values).body
        self.h.post('owner-secret', '/v1/deliverable/define', {**values, 'idempotency_key': preview['plan']['idempotency_key'], 'confirm': preview['token']})
        made = self.h.post('owner-secret', '/v1/list/make', {'text': 'one', 'project': self.h.project}).body
        if made['outcome'] == 'ambiguous':  # the Deliverable to make the list under
            made = self.h.post('owner-secret', '/v1/list/make', {'text': 'one', 'project': self.h.project,
                                                                'deliverable': made['candidates'][0]['deliverable']}).body
        assert made['outcome'] == 'done', made
        self.list_id = made['result']['list_id']

    def closed(self) -> bool:
        with self.h.registry._transaction() as db:
            return int(db.execute("SELECT COUNT(*) FROM list_history WHERE action = 'close'").fetchone()[0]) == 1

    def test_the_card_shows_the_inputs_and_the_command_runs_only_at_the_tap(self) -> None:
        change = self.h.ask('list__close', list_id=self.list_id)
        card = self.h.card()
        self.assertIn('list close', card['text'])
        self.assertIn(self.list_id, card['text'])
        self.assertFalse(self.closed())
        self.h.remember_buttons()
        self.assertEqual(self.h.tap(), 'saved')
        self.assertTrue(self.closed())
        self.assertEqual(self.h.state(change)['result']['outcome'], 'done')

    def test_the_persons_role_and_the_inputs_are_checked_at_the_call(self) -> None:
        self.assertEqual(self.h.tool('named-secret', 'meeting-notes__trash', {'note': 'x'})['rule'], 'permission')
        self.assertEqual(self.h.post('named-secret', '/v1/list/close', {}).status, 422)


class ApprovalCardTests(unittest.TestCase):
    """`project link-chat` and `unlink-chat` send only their Approval card, and the Approval's rule decides the tap (#958)."""

    def setUp(self) -> None:
        self.h = TapHarness(self)

    def asked(self, verb: str = 'project__link-chat') -> str:
        preview = self.h.tool('named-secret', verb, {'project': self.h.project, 'chat': -100})
        assert preview['outcome'] == 'preview', preview
        self.h.drain()
        self.assertEqual(len(self.h.gateway.messages), 0)  # no card at the Preview
        answer = self.h.confirm(preview['change'])
        assert answer['outcome'] == 'needs_person', answer
        self.h.drain()
        self.assertEqual(len(self.h.gateway.messages), 1)
        self.h.remember_buttons()
        return str(preview['change'])

    def linked(self) -> list[str]:
        with self.h.registry._transaction() as db:
            return [row[0] for row in db.execute('SELECT state FROM chat_links')]

    def test_the_only_card_is_the_approvals_and_its_tap_writes_the_link_once(self) -> None:
        change = self.asked()
        card = self.h.card()
        self.assertIn('Approval: chat link', card['text'])
        self.assertEqual([[b['text'] for b in row] for row in card['buttons']], [['Grant', 'Deny']])
        self.assertEqual(self.h.confirm(change)['outcome'], 'needs_person')
        self.assertEqual(self.linked(), [])
        self.h.later(3600)  # far past the life of the preview token
        self.assertEqual(self.h.tap('Grant'), 'granted')
        self.assertEqual(self.linked(), ['active'])
        self.assertEqual(len(self.h.gateway.messages), 1)
        state = self.h.state(change)
        self.assertEqual((state['state'], state['result']['outcome']), ('done', 'done'))
        audit = [a for a in self.h.registry.audit(self.h.project) if a.action == 'project_link_chat']
        self.assertEqual([(a.actor, a.agent) for a in audit], [(OWNER, 'helper')])

    def test_the_approvals_own_rule_decides_who_may_tap(self) -> None:
        change = self.asked()
        self.assertEqual(self.h.tap('Grant', who=OTHER_CHAT), 'rejected')
        self.assertEqual(self.linked(), [])
        with self.h.registry._transaction() as db:
            db.execute("INSERT INTO person_permissions VALUES (?, 'operator')", (STAFF,))
        self.assertEqual(self.h.tap('Grant', who=OTHER_CHAT), 'granted')
        self.assertEqual(self.linked(), ['active'])
        self.assertEqual(self.h.state(change)['state'], 'done')

    def test_unlinking_takes_the_same_path(self) -> None:
        self.asked()
        self.h.tap('Grant')
        preview = self.h.tool('named-secret', 'project__unlink-chat', {'project': self.h.project, 'chat': -100})
        self.h.confirm(preview['change'])
        self.h.drain()
        self.assertEqual(len(self.h.gateway.messages), 2)
        self.h.remember_buttons(2)
        self.assertEqual(self.h.tap('Grant', number=2), 'granted')
        self.assertEqual(self.linked(), ['inactive'])
        self.assertEqual(self.h.state(preview['change'])['state'], 'done')

    def test_a_denied_approval_declines_the_change(self) -> None:
        change = self.asked()
        self.h.tap('Deny')
        self.h.remember_buttons()
        self.h.tap('Changes requested')
        self.assertEqual(self.linked(), [])
        state = self.h.state(change)
        self.assertEqual((state['state'], state['result']['rule']), ('declined', 'change_declined'))

    def test_an_approval_granted_by_the_command_is_carried_out_at_once(self) -> None:
        change = self.asked()
        with self.h.registry._transaction() as db:
            approval = db.execute('SELECT id FROM approvals').fetchone()[0]
        preview = self.h.post('owner-secret', '/v1/approval/grant', {'approval': approval}).body
        self.h.post('owner-secret', '/v1/approval/grant', {'approval': approval, 'idempotency_key': preview['plan']['idempotency_key'],
                                                          'confirm': preview['token']})
        self.assertEqual(self.linked(), ['active'])  # nobody has read the change
        self.assertEqual(self.h.writes(), [('project link-chat', OWNER, 'helper', 'tap')])
        self.h.later(2 * DAY)
        self.assertEqual(self.h.state(change)['state'], 'done')


class ProjectStartTapTests(unittest.TestCase):
    def setUp(self) -> None:
        self.h = TapHarness(self)
        self.h.names_in_notion()
        self.frameio = FakeFrameioWriter(FakeFrameio())
        self.store = ProjectStartStore(self.h.registry, PreviewTokens('test'), lambda _: 'Feature Film', lambda _: 'Sample Film')
        self.internal = InternalJobQueue(self.h.registry, clock=lambda: self.h.registry._clock())

    def work(self) -> None:
        worker = Worker(InternalQueueClient(self.internal), 'main', {
            'project_start.preview': lambda job: self.store.run_preview(job.payload),
            'project_start.apply': lambda job: self.store.run_apply(job.payload, self.frameio)})
        while worker.run_once():
            pass

    def test_the_approval_card_is_the_only_card_and_its_tap_starts_the_project(self) -> None:
        started = self.h.tool('named-secret', 'project__start', {'project': self.h.project})
        self.assertEqual(started['outcome'], 'preview', started)
        self.assertIn('Not saved yet', started['notice'])
        change = started['change']
        self.assertEqual(self.h.confirm(change)['rule'], 'change_pending')
        self.work()
        read = self.h.tool('named-secret', 'project__start', {'project': self.h.project, 'job': started['plan']['job_id']})
        self.assertEqual(read['outcome'], 'preview', read)
        self.assertNotIn('token', read)
        self.h.drain()
        self.assertEqual(len(self.h.gateway.messages), 0)
        self.assertEqual(self.h.confirm(change)['outcome'], 'needs_person')
        self.h.drain()
        self.assertEqual(len(self.h.gateway.messages), 1)
        self.assertIn('Approval: project start', self.h.card()['text'])
        self.h.remember_buttons()
        self.h.later(3600)
        self.assertEqual(self.h.tap('Grant'), 'granted')
        self.assertEqual(self.h.state(change)['state'], 'waiting_for_tap')  # the worker has not applied it yet
        self.work()
        state = self.h.state(change)
        self.assertEqual((state['state'], state['result']['result']['state']), ('done', 'applied'))
        self.assertEqual(len(self.h.gateway.messages), 1)

    def granted(self) -> str:
        change = self.h.tool('named-secret', 'project__start', {'project': self.h.project})['change']
        self.work()
        self.assertEqual(self.h.confirm(change)['outcome'], 'needs_person')
        self.h.drain()
        self.h.remember_buttons()
        self.assertEqual(self.h.tap('Grant'), 'granted')
        return str(change)

    def test_the_applied_start_is_recorded_though_the_agent_reads_it_days_later(self) -> None:
        change = self.granted()
        self.work()
        self.assertEqual(self.h.writes(), [('project start', OWNER, 'helper', 'tap')])
        self.h.later(2 * DAY)
        state = self.h.state(change)
        self.assertEqual((state['state'], state['result']['result']['state']), ('done', 'applied'))

    def test_a_granted_start_that_the_worker_applies_a_day_later_does_not_expire(self) -> None:
        change = self.granted()
        self.h.later(2 * DAY)
        self.assertEqual(self.h.state(change)['state'], 'waiting_for_tap')
        self.work()
        self.assertEqual(self.h.state(change)['state'], 'done')

    def test_the_rows_the_worker_writes_name_the_person_and_the_agent(self) -> None:
        self.granted()
        self.work()
        with self.h.registry._transaction() as db:
            rows = db.execute("SELECT action, actor, (SELECT agent FROM audit_agents g WHERE g.audit_id = audit.id) FROM audit "
                              "WHERE id >= (SELECT MIN(id) FROM audit WHERE action = 'project_start_requested') "
                              "AND action NOT IN ('approval_grant', 'tap_accepted')").fetchall()  # those two are the Person's own tap
            unnamed = db.execute("SELECT COUNT(*) FROM activity WHERE action LIKE 'project_start%' "
                                 "AND id NOT IN (SELECT activity_id FROM activity_agents)").fetchone()[0]
        self.assertIn('project_start', {action for action, _, _ in rows})
        self.assertEqual({(actor, agent) for _, actor, agent in rows}, {(OWNER, 'helper')}, rows)
        self.assertEqual(unnamed, 0)

    def test_a_start_that_fails_in_the_worker_ends_the_change_refused(self) -> None:
        change = self.granted()
        with self.h.registry._transaction() as db:
            db.execute('INSERT INTO project_archives (project_id) VALUES (?)', (self.h.project,))
        self.work()
        self.h.later(2 * DAY)
        state = self.h.state(change)
        self.assertEqual((state['state'], state['result']['rule']), ('refused', 'start'))
        self.assertEqual(self.h.writes(), [])


class RealTapVerbs(unittest.TestCase):
    """The harness of the tests that run `tap` verbs for real: preview, confirm, card and tap, then the data is read back (#958)."""

    def setUp(self) -> None:
        self.h = TapHarness(self)
        with self.h.registry._transaction() as db:
            db.executemany('INSERT OR IGNORE INTO person_permissions VALUES (?, ?)',
                           [(OWNER, role) for role in ('coordinator', 'minutes', 'drives', 'bookings', 'bays_edit')])
        self.cards = 0

    def done(self, path: str, values: dict[str, Any]) -> dict[str, Any]:
        """A write of the owner as a Person: preview then confirm."""
        preview = self.h.post('owner-secret', path, values).body
        if preview['outcome'] == 'preview':
            preview = self.h.post('owner-secret', path, {**values, 'idempotency_key': preview['plan']['idempotency_key'],
                                                         'confirm': preview['token']}).body
        assert preview['outcome'] == 'done', preview
        return dict(preview['result'])

    def saved(self, verb: str, inputs: dict[str, Any]) -> None:
        """The agent's call, its confirm, the card and the tap."""
        change = self.h.ask(verb, **inputs)
        self.cards = max(self.h.gateway.messages)  # an `approval request` sends its Approval's card too
        self.h.remember_buttons(self.cards)
        self.assertEqual(self.h.tap(number=self.cards), 'saved', self.h.gateway.messages[self.cards]['text'])
        self.assertEqual(self.h.state(change)['result']['outcome'], 'done')

    def rows(self, sql: str, *args: Any) -> list[tuple[Any, ...]]:
        with self.h.registry._transaction() as db:
            return [tuple(row) for row in db.execute(sql, args)]

    def a_list(self) -> str:
        self.done('/v1/deliverable/define', {'project': self.h.project, 'code': 'Spot', 'template': 'TVC'})
        made = self.h.post('owner-secret', '/v1/list/make', {'text': 'one', 'project': self.h.project}).body
        if made['outcome'] == 'ambiguous':  # the Deliverable to make the list under
            made = self.h.post('owner-secret', '/v1/list/make', {'text': 'one', 'project': self.h.project,
                                                                'deliverable': made['candidates'][0]['deliverable']}).body
        assert made['outcome'] == 'done', made
        return str(made['result']['list_id'])


class RealTapVerbTests(RealTapVerbs):
    def test_list_up_posts_the_list_in_the_chat_at_the_tap(self) -> None:
        list_id = self.a_list()
        with self.h.registry._transaction() as db:
            db.execute("INSERT INTO chat_links VALUES ('link', ?, -100, NULL, 'active')", (self.h.project,))
        self.saved('list__up', {'list_id': list_id, 'chat': -100})
        self.assertEqual(self.rows('SELECT chat_id, state FROM list_copies WHERE list_id = ?', list_id), [(-100, 'live')])

    def test_list_owner_changes_the_owner_at_the_tap(self) -> None:
        list_id = self.a_list()
        self.saved('list__owner', {'list_id': list_id, 'owner': STAFF})
        self.assertEqual(self.rows('SELECT owner FROM lists WHERE package_id = ?', list_id), [(STAFF,)])

    def note(self) -> tuple[FakeNotion, str]:
        """A Meeting Notes page in a fake Notion."""
        fake = FakeNotion()
        fake.add_snapshot_data_source('meeting_notes', 'meeting_notes')
        note = fake.add_page('meeting_notes', {MeetingNotesRow.notion_name('name'): title('Weekly'),
                                               MeetingNotesRow.notion_name('meeting_date'): date('2026-11-16')})['id']
        self.h.api.open_notion = lambda _: fake.client()
        self.h.api.data_sources['meeting_notes'] = 'meeting_notes'
        env = patch.dict(os.environ, {'T6_NOTION_TOKEN': 'fake'})
        env.start()
        self.addCleanup(env.stop)
        return fake, str(note)

    def test_meeting_notes_trash_trashes_the_page_at_the_tap(self) -> None:
        fake, note = self.note()
        self.saved('meeting-notes__trash', {'note': note})
        page = fake.client().retrieve_page(note)
        self.assertTrue(page.get('in_trash') or page.get('archived'), page)

    def test_meeting_notes_mark_sent_dates_the_page_at_the_tap(self) -> None:
        fake, note = self.note()
        self.saved('meeting-notes__mark-sent', {'note': note})
        page = fake.client().retrieve_page(note)
        self.assertIsNotNone(page['properties'][MeetingNotesRow.notion_name('sent_at')]['date'])

    def test_the_verbs_with_a_preview_save_for_real_at_the_tap(self) -> None:
        """A plan that differs at every Preview would ask again and never save."""
        deliverable = self.done('/v1/deliverable/define', {'project': self.h.project, 'code': 'Spot', 'template': 'TVC'})['deliverable_id']
        booking = self.done('/v1/bay/book', self.h.booking())['booking_id']
        with self.h.registry._transaction() as db:  # a date still to come can be moved, and one that has passed can be missed
            db.execute("UPDATE deliverables SET due = '2099-01-01', air = '2000-01-01' WHERE id = ?", (deliverable,))
        self.h.names_in_notion()
        calls: tuple[tuple[str, dict[str, Any]], ...] = (
            ('project__hold', {'project': self.h.project, 'reason': 'late'}),
            ('project__resume', {'project': self.h.project}),
            ('person__create', {'name': 'New Person', 'kind': 'staff'}),
            ('person__assign', {'person_id': STAFF, 'project': self.h.project, 'role': 'producer'}),
            ('person__unassign', {'person_id': STAFF, 'project': self.h.project, 'role': 'producer'}),
            ('person__master-brief', {'person_id': STAFF, 'master_brief': True}),
            ('booking__cancel', {'booking': booking}),
            ('media__link', {'owner': self.h.project, 'kind': 'nas-path', 'ref': '/nas/sample', 'role': 'master'}),
            ('deliverable__delay', {'deliverable': deliverable, 'reason': 'late', 'field': 'due', 'date': '2099-02-01'}),
            ('deliverable__miss', {'deliverable': deliverable, 'reason': 'late'}),
            ('approval__request', {'gate': 'grade', 'target': deliverable}),
            ('project__archive', {'project': self.h.project}))
        for verb, inputs in calls:
            with self.subTest(verb):
                self.saved(verb, inputs)


class RealTapStoreVerbTests(RealTapVerbs):
    """The other `tap` verbs with a Preview, each run for real: a plan that is new at every Preview would never save."""

    def a_deliverable(self) -> str:
        return str(self.done('/v1/deliverable/define', {'project': self.h.project, 'code': 'Spot', 'template': 'TVC'})['deliverable_id'])

    def test_frameio_project_link_and_unlink(self) -> None:
        values = {'project': self.h.project, 'frameio_project': 'fio-1'}
        self.saved('frameio__project__link', values)
        sql = "SELECT active FROM media_locations WHERE kind = 'frameio-project' AND ref = 'fio-1'"
        self.assertEqual(self.rows(sql), [(1,)])
        self.saved('frameio__project__unlink', values)
        self.assertEqual(self.rows(sql), [(0,)])

    def test_abang_request_and_cancel(self) -> None:
        vendor = 't6n_' + '4' * 32
        with self.h.registry._transaction() as db:
            db.execute("INSERT INTO persons VALUES (?, 'vendor', '[]', '[]', 77, 0, 1)", (vendor,))
            db.execute("INSERT INTO chat_links VALUES ('vendor-link', ?, -100, NULL, 'active')", (self.h.project,))
            db.execute("INSERT INTO linked_chat_members VALUES (-100, 77, 'vendor', 1)")
        self.saved('abang__request', {'person': vendor, 'destination': '-200/7'})
        (request, state), = self.rows('SELECT id, state FROM abang_requests')
        self.assertEqual(state, 'requested')
        self.saved('abang__cancel', {'request': request})
        self.assertEqual(self.rows('SELECT state FROM abang_requests'), [('cancelled',)])

    def test_version_lock(self) -> None:
        deliverable = self.a_deliverable()
        version = 't6r_' + '1' * 32
        with self.h.registry._transaction() as db:
            db.execute('INSERT INTO versions VALUES (?, ?, ?, NULL, NULL, NULL)', (version, deliverable, 'file'))
        self.saved('version__lock', {'version': version})
        self.assertEqual(self.rows('SELECT version_id FROM version_locks'), [(version,)])

    def test_deliverable_milestone_record_deliver_and_rebind(self) -> None:
        deliverable = self.a_deliverable()
        self.saved('deliverable__milestone__record', {'deliverable': deliverable, 'milestone': 'piclock'})
        self.assertIn(('piclock',), self.rows('SELECT milestone FROM milestones WHERE deliverable_id = ?', deliverable))
        with self.h.registry._transaction() as db:
            db.execute("INSERT INTO packages VALUES (?, ?, 'delivery', 'sender', 'Client', 'client', NULL, '{}', '[]', 'prepared', NULL, 1)",
                       ('t6k_' + '1' * 32, deliverable))
        self.saved('deliverable__deliver', {'deliverable': deliverable, 'carrier': 'drive'})
        self.assertNotEqual(self.rows('SELECT state FROM packages'), [('prepared',)])
        page = 'a' * 32
        self.saved('deliverable__rebind', {'deliverable_id': deliverable, 'page_id': page})
        self.assertEqual(self.rows('SELECT page_id FROM bindings WHERE project_id = ? AND active = 1', deliverable), [(page,)])

    def a_package(self, number: str, state: str, sender: str, recipient: str, checklist: list[dict[str, Any]]) -> str:
        package = 't6k_' + number * 32
        with self.h.registry._transaction() as db:
            db.execute("INSERT INTO packages VALUES (?, ?, 'Color', ?, 'Color', ?, NULL, '{}', ?, ?, NULL, 1)",
                       (package, self.deliverable, sender, recipient, json.dumps(checklist), state))
        return package

    def test_package_check_handoff_accept_and_reject(self) -> None:
        self.deliverable = self.a_deliverable()
        item = {'text': 'EDL', 'kind': None, 'blocking': True, 'checked_at': None, 'checked_by': None}
        package = self.a_package('1', 'prepared', OWNER, OWNER, [item])
        state = 'SELECT state FROM packages WHERE id = ?'
        self.saved('package__check', {'package': package, 'item': 'EDL'})
        self.assertIsNotNone(json.loads(self.rows('SELECT checklist FROM packages WHERE id = ?', package)[0][0])[0]['checked_at'])
        self.saved('package__handoff', {'package': package})
        self.assertEqual(self.rows(state, package), [('handed_off',)])
        self.saved('package__accept', {'package': package})
        self.assertEqual(self.rows(state, package), [('accepted',)])
        other = self.a_package('2', 'handed_off', STAFF, OWNER, [])
        self.saved('package__reject', {'package': other, 'reason': 'wrong cut'})
        self.assertEqual(self.rows(state, other), [('rejected',)])

    def test_jo_close_and_cancel(self) -> None:
        with self.h.registry._transaction() as db:
            for jo in ('jo-1', 'jo-2'):
                db.execute('INSERT INTO job_orders VALUES (?, ?, NULL, NULL, ?)', (jo, self.h.project, '{}'))
                db.execute("INSERT INTO jo_state VALUES (?, 'In progress', 0, NULL, NULL, NULL)", (jo,))
        self.saved('jo__close', {'jo': 'jo-1'})
        self.saved('jo__cancel', {'jo': 'jo-2', 'reason': 'dropped'})
        self.assertEqual(self.rows('SELECT status FROM jo_state ORDER BY rowid'), [('Done',), ('Cancelled',)])

    def test_drive_recycle_and_retire(self) -> None:
        drive = SqliteDriveStore(self.h.registry).add_drive(Drive(serial='SYNTH-1', label='Synthetic')).id
        self.saved('drive__recycle', {'drive': drive, 'project': self.h.project, 'label': 'Fresh'})
        self.assertEqual(self.h.post('owner-secret', '/v1/drive/get', {'drive': drive}).body['result']['drive']['label'], 'Fresh')
        self.saved('drive__retire', {'drive': drive, 'project': self.h.project, 'reason': 'dead'})
        self.assertEqual(self.rows("SELECT COUNT(*) FROM drive_events WHERE json_extract(data, '$.kind') = 'retired'"), [(1,)])

    def test_drive_reload_from_the_configured_sheets(self) -> None:
        sheet = patch('t6.drives.sheets.configured_sources', lambda _: (FakeSheet(), None))
        sheet.start()
        self.addCleanup(sheet.stop)
        self.saved('drive__reload', {})
        self.assertEqual(self.rows('SELECT COUNT(*) FROM drive_reload_reports'), [(1,)])

    def test_person_add(self) -> None:
        fake = FakeNotion()
        fake.add_snapshot_data_source('contacts', 'contacts')
        page = fake.add_page('contacts', {'Name': title('New Person')})['id']
        self.h.api.open_notion = lambda _: fake.client()
        self.h.api.data_sources['contacts'] = 'contacts'
        env = patch.dict(os.environ, {'T6_NOTION_TOKEN': 'fake'})
        env.start()
        self.addCleanup(env.stop)
        self.saved('person__add', {'page_id': page, 'kind': 'staff'})
        self.assertEqual(len(self.rows('SELECT 1 FROM bindings WHERE page_id = ?', page.replace('-', ''))), 1)

    def test_machine_edit(self) -> None:
        fake = FakeNotion()
        fake.add_snapshot_data_source('bays', 'bays')
        fake.add_snapshot_data_source('cameras', 'cameras')
        page = fake.add_page('bays', {'Name': title('Bay 1'), 'Hostname': rich_text('Bay-1'), 'Username': rich_text('old')})['id']
        self.h.api.open_notion = lambda _: fake.client()
        self.h.api.data_sources.update(bays='bays', cameras='cameras')
        env = patch.dict(os.environ, {'T6_NOTION_TOKEN': 'fake'})
        env.start()
        self.addCleanup(env.stop)
        self.saved('machine__edit', {'machines': [{'names': ['Bay-1'], 'values': {'username': 'new'}}]})
        found = fake.client().retrieve_page(page)['properties']['Username']['rich_text']
        self.assertIn('new', json.dumps(found))

    def test_queue_dismiss(self) -> None:
        queue = InternalJobQueue(self.h.registry, clock=lambda: self.h.registry._clock(), max_attempts=1)
        job = queue.submit('main', 'sample.kind', 'k1', {'n': 1}).job_id
        claim = queue.claim('main', 60)
        assert claim is not None
        queue.fail(job, claim.token, 'boom', retry_in=1)
        self.saved('queue__dismiss', {'job': job, 'reason': 'fixed by hand'})
        self.assertEqual(self.rows('SELECT state FROM internal_jobs WHERE id = ?', job), [('dismissed',)])

    def test_vfxprep_prepare(self) -> None:
        deliverable = self.a_deliverable()
        fake = FakeNotion()
        for source, snapshot in (('specs', 'package_specs'), ('profiles', 'show_profiles')):
            fake.add_snapshot_data_source(source, snapshot)
        fake.add_page('specs', package_spec_properties(package_kind='vfx_prep', version='1', blocking_items=('mise: Notes read',)))
        fake.add_page('profiles', show_profile_properties(show='SHW', version='7', frame_rate=25))
        self.h.api.open_notion = lambda _: fake.client()
        self.h.api.data_sources.update(package_specs='specs', show_profiles='profiles')
        env = patch.dict(os.environ, {'T6_NOTION_TOKEN': 'fake'})
        env.start()
        self.addCleanup(env.stop)
        self.saved('vfxprep__prepare', {'deliverable': deliverable, 'show': 'SHW'})
        self.assertEqual(self.rows('SELECT kind, state FROM packages'), [('vfx_prep', 'prepared')])


class RealTapVfxprepVerbTests(RealTapVerbs):
    """The vfxprep `tap` writes, run for real against a plan job that the Mac agent reported (a fake agent state)."""

    def setUp(self) -> None:
        super().setUp()
        checklist = [{'text': 'Premiere read checked', 'kind': 'mise', 'blocking': True, 'checked_at': 1.0, 'checked_by': OWNER},
                     {'text': 'Shots nested', 'kind': 'pipeline', 'blocking': False, 'checked_at': None, 'checked_by': None}]
        with self.h.registry._transaction() as db:
            db.execute("INSERT INTO deliverables VALUES ('t6v_x', ?, 'FTR', NULL, NULL, NULL)", (self.h.project,))
            db.execute("INSERT INTO packages VALUES (?, 't6v_x', 'vfx_prep', ?, 'x', ?, NULL, ?, ?, 'prepared', NULL, 1)",
                       (PACKAGE, OWNER, OWNER, json.dumps({'read': {'sequence': 'Ep1_Locked', 'copies': {'project_file': {'path': '/Turnover/Ep1/read/20261224T000000Z/Ep1.prproj'}}}}),
                        json.dumps(checklist)))
            db.execute("INSERT INTO media_locations VALUES ('t6m_r', ?, ?, 'resolve-project', ?, 'resolve-project', 1, NULL)",
                       (self.h.project, self.h.project, REF))
            test_vfxprep_writes.WritesTests.add_shot(db, SHOT, 'VFX_010', 'remove wire', 240, 3)
        self.jobs = ResolveAgentJobs(self.h.registry)

    def plan_job(self, reported: dict[str, Any], key: str) -> int:
        with self.h.registry._transaction() as db:
            job = self.jobs.enqueue_plan(db, host=HOST, resolve_project=REF, key=key)
        claim = self.jobs.claim(agent_identity(HOST))
        assert claim is not None
        self.jobs.report(job, claim.token, {'resolve_version': '20.2', 'state': reported}, agent_identity(HOST))
        return int(job)

    def write(self, verb: str, reported: dict[str, Any], **extra: Any) -> int:
        """The agent's write, saved at the tap; then the Mac agent applies it. Returns the apply job."""
        values = {'package': PACKAGE, 'host': HOST, 'resolve_project': REF,
                  'plan_job': self.plan_job(reported, 'plan-' + verb), **extra}
        self.saved('vfxprep__' + verb, values)
        claim = self.jobs.claim(agent_identity(HOST))
        assert claim is not None
        self.assertEqual(claim.payload['verb'], 'vfxprep_' + verb)
        self.assertEqual(claim.payload['turnover'], '/Turnover/Ep1')  # the folder `vfxprep read` used: the agent sends none
        self.jobs.check(claim.job_id, claim.token, reported, agent_identity(HOST))
        self.jobs.report(claim.job_id, claim.token, {'resolve_version': '20.2', 'restore_point': test_vfxprep_writes.RecoveryTests.POINT,
                                                    'validation': {'ok': True}}, agent_identity(HOST))
        return int(claim.job_id)

    def test_mark_and_undo(self) -> None:
        applied = self.write('mark', state())
        marked = state()
        plan = json.loads(self.rows('SELECT payload FROM internal_jobs WHERE id = ?', applied)[0][0])
        op = plan['operations'][0]
        marked['timelines'][0]['markers'][str(op['frame'])] = {'name': op['name'], 'note': op['note'], 'customData': op['custom_data']}
        self.write('undo', marked, apply_job=applied)

    def test_nest_and_rename(self) -> None:
        self.write('nest', clipped())
        (key,), = self.rows('SELECT stable_key FROM vfx_plates')
        name = 'VFX_010_Cleanup_remove-wire_PL01'
        renamed = state()
        renamed['timelines'].append({'name': name, 'start_frame': 0, 'start_timecode': '01:00:10:00',
                                     'markers': {'0': {'customData': stamp_for(PACKAGE, SHOT, 'PL01')}}, 'tracks': {}})
        self.write('rename', renamed, sheet=f'name,stable_key\nVFX,010,Final,PL01,{key}\n')

    def test_check_and_export(self) -> None:
        self.saved('vfxprep__check', {'package': PACKAGE, 'item': 'Shots nested'})
        self.assertIsNotNone(json.loads(self.rows('SELECT checklist FROM packages')[0][0])[1]['checked_at'])
        with self.h.registry._transaction() as db:
            db.execute("INSERT INTO vfx_plates (shot_id, track_name, timeline_id, timeline_name, source_clips, ocf, source_in, source_out, resolution, "
                       "camera, stable_key) VALUES (?, 'PL01', ?, 'VFX_010_PL01', '[]', 'A001', '01:00:00:00', '01:00:03:00', '4096x2160', 'A', 'MAIN|PL01|10')",
                       (SHOT, 't6t_' + '1' * 32))
        sheets = FakeSheets()
        with patch('t6.deliverables.vfxprep.verbs._sheets_client', return_value=sheets):
            self.saved('vfxprep__export', {'package': PACKAGE})
        self.assertEqual(len(sheets.sheets), 1)


# The inputs of each `tap` verb in the sweep below; `{}` stands for the Project's ID. The three with an Approval card have their own tests.
SWEPT: dict[str, dict[str, Any]] = {
    'abang__cancel': {'request': 'x'}, 'abang__request': {'person': 'x', 'destination': 'x', 'source': 'x'},
    'approval__request': {'gate': 'grade', 'target': 'x'}, 'booking__cancel': {'booking': 'x'},
    'deliverable__delay': {'deliverable': 'x', 'reason': 'x', 'field': 'due', 'date': '2026-12-01'},
    'deliverable__deliver': {'deliverable': 'x', 'carrier': 'x'}, 'deliverable__milestone__record': {'deliverable': 'x', 'milestone': 'x'},
    'deliverable__miss': {'deliverable': 'x', 'reason': 'x'}, 'deliverable__rebind': {'deliverable_id': 'x', 'page_id': 'x'},
    'drive__mapping__apply': {'file_contents': 'x'}, 'drive__recycle': {'drive': 'x', 'project': 'x', 'label': 'x'}, 'drive__reload': {},
    'drive__retire': {'drive': 'x', 'reason': 'x'}, 'frameio__project__link': {'project': 'x', 'frameio_project': 'x'},
    'frameio__project__unlink': {'project': 'x', 'frameio_project': 'x'}, 'jo__cancel': {'jo': 'x', 'reason': 'x'}, 'jo__close': {'jo': 'x'},
    'lead__move': {'project': 'x', 'stage': 'x'},
    'list__close': {'list_id': 'x'}, 'list__owner': {'list_id': 'x', 'owner': 'x'}, 'list__up': {'list_id': 'x', 'chat': -100},
    'machine__edit': {'machines': []}, 'media__link': {'owner': 'x', 'kind': 'nas-path', 'ref': 'x', 'role': 'master'},
    'meeting-notes__mark-sent': {'note': 'x'}, 'meeting-notes__trash': {'note': 'x'}, 'package__accept': {'package': 'x'},
    'package__check': {'package': 'x', 'item': 'x'}, 'package__handoff': {'package': 'x'}, 'package__reject': {'package': 'x', 'reason': 'x'},
    'person__add': {'page_id': 'x', 'kind': 'staff'}, 'person__assign': {'person_id': 'x', 'project': 'x', 'role': 'x'},
    'person__create': {'name': 'x', 'kind': 'staff'}, 'person__master-brief': {'person_id': 'x', 'master_brief': True},
    'person__unassign': {'person_id': 'x', 'project': 'x', 'role': 'x'}, 'project__archive': {'project': 'x'},
    'project__hold': {'project': 'x', 'reason': 'x'}, 'project__resume': {'project': 'x'}, 'queue__dismiss': {'job': 1, 'reason': 'x'},
    'timeline__link': {'project': 'x', 'timeline': 'x'}, 'timeline__restamp': {'project': 'x', 'timeline': 'x', 'stamp': 'x'},
    'version__lock': {'version': 'x'}, 'vfxprep__check': {'package': 'x', 'item': 'x'}, 'vfxprep__export': {'package': 'x'},
    'vfxprep__mark': {'package': 'x', 'resolve_project': 'x', 'plan_job': 1},
    'vfxprep__nest': {'package': 'x', 'resolve_project': 'x', 'plan_job': 1},
    'vfxprep__prepare': {'deliverable': 'x', 'show': 'x'},
    'vfxprep__rename': {'package': 'x', 'resolve_project': 'x', 'plan_job': 1},
    'vfxprep__undo': {'package': 'x', 'resolve_project': 'x', 'plan_job': 1, 'apply_job': 1}}
BY_APPROVAL = {'project__link-chat', 'project__unlink-chat', 'project__start'}


class EveryTapVerbTests(unittest.TestCase):
    """Every verb of the group `tap` can be confirmed: offered, carded, and run only at the tap. The verb itself is replaced."""

    def test_the_sweep_lists_every_tap_verb(self) -> None:
        tap = {MCPServer._name(v.noun, v.verb) for v in VERBS if v.ai_group == 'tap'}
        self.assertEqual(tap, set(SWEPT) | BY_APPROVAL)

    def test_each_one_runs_only_after_the_tap(self) -> None:
        h = TapHarness(self)
        with h.registry._transaction() as db:
            db.executemany('INSERT OR IGNORE INTO person_permissions VALUES (?, ?)',
                           [(OWNER, role) for role in ('operator', 'admin', 'coordinator', 'drives', 'minutes', 'bays_edit', 'bookings')])
        offered = h.names('named-secret')
        self.assertLessEqual(set(SWEPT) | BY_APPROVAL, offered)
        saved: list[str] = []

        def dispatch(api: VerbAPI, entry: Any, data: dict[str, Any], actor: str, seen: Any = None) -> Response:
            if entry.noun == 'change':
                return real(api, entry, data, actor, seen)
            if 'confirm' in entry.input_model.model_fields and not data.get('confirm'):
                return Response(200, {'outcome': 'preview', 'plan': {'sample': 'x'}, 'token': 'token'})
            saved.append(f'{entry.noun} {entry.verb}')
            return Response(200, {'outcome': 'done', 'result': {}})
        real = VerbAPI._dispatch
        cards = 0
        with patch.object(VerbAPI, '_dispatch', dispatch):
            for name, inputs in SWEPT.items():
                with self.subTest(name):
                    path = next(p for p, v in h.api.routes.items() if MCPServer._name(v.noun, v.verb) == name)
                    preview = h.post('named-secret', path, inputs).body
                    self.assertEqual(preview['outcome'], 'preview', preview)
                    self.assertEqual(h.confirm(preview['change'])['outcome'], 'needs_person')
                    h.drain()
                    cards += 1
                    before = len(saved)
                    h.remember_buttons(cards)
                    self.assertEqual(h.tap(number=cards), 'saved')
                    self.assertEqual(len(saved), before + 1)
                    self.assertEqual(h.state(preview['change'])['state'], 'done')


if __name__ == '__main__':
    unittest.main()
