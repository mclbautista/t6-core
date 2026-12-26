"""`/leads` and the CRM card (#980): a pushed command and taps over `POST /tap`, the card sent and edited by the main worker."""
import json
import os
import threading
import unittest
from contextlib import redirect_stderr
from io import StringIO
from typing import Any
from unittest.mock import patch

from crm_helper import ADA, BEN, CrmCase, manila
from t6.apps.server import Request, ServerConfig, WebhookApp
from t6.apps.server.queue import JobQueue
from t6.apps.server.verbs import VerbAPI
from t6.apps.worker import Worker
from t6.apps.worker.crm_cards import CrmCardDelivery
from t6.apps.worker.gateway import GatewayClient
from t6.apps.worker.internal_queue import InternalJobQueue, InternalQueueClient
from t6.ids import EntityKind, T6Id
from t6.integrations.notion.reads import ProjectReader
from t6.integrations.notion.testing import FakeNotion, relation, select, title
from t6.persons.person import People
from t6.preview import PreviewTokens
from t6.studios.config import card_settings
from t6.studios.reminder import CrmReminder, read_leads

CAL = 't6n_' + 'c' * 32  # Post Producer
DEE = 't6n_' + 'd' * 32  # plain staff
OWN = 't6n_' + 'e' * 32  # the owner (admin)
TELEGRAM = {ADA: 701, BEN: 702, CAL: 703, DEE: 704, OWN: 705}
REFUSED = "That command isn't available to you."


class Gateway:
    """`/notify` and `/edit`, every send delivered at once."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def send(self, method: str, path: str, headers: object, body: bytes) -> tuple[int, dict[str, Any]]:
        if method == 'GET':
            ref = int(path.rsplit('/', 1)[1])
            return 200, {'state': 'sent', 'telegram_message_id': 1000 + ref}
        payload = json.loads(body)
        self.calls.append((path, payload))
        return 202, {'message_ref': payload.get('message_ref') or len(self.calls)}


class CardCase(CrmCase):
    ENVIRON = {'T6_CRM_CARDS': '1', 'T6_CRM_POST_PRODUCER_TELEGRAM_IDS': '703'}

    def setUp(self) -> None:
        super().setUp()
        env = patch.dict(os.environ, {'T6_NOTION_TOKEN': 'fake'})
        env.start()
        self.addCleanup(env.stop)
        self.notion = FakeNotion()
        for source in ('projects', 'contacts', 'studios'):
            self.notion.add_snapshot_data_source(source, source)
        with self.registry._transaction() as db:
            for person in (CAL, DEE, OWN):
                db.execute("INSERT INTO persons VALUES (?, 'staff', '[]', '[]', ?, 0, 1)", (person, TELEGRAM[person]))
            db.execute("INSERT INTO person_permissions VALUES (?, 'admin')", (OWN,))
        self.contacts = {}
        for person, name in ((ADA, 'Ada Lead'), (BEN, 'Ben Lead')):
            page = self.notion.add_page('contacts', {'Name': title(name)})['id']
            self.registry.bind_entity('notion', page, T6Id.parse(person, EntityKind.PERSON), actor='setup')
            self.contacts[person] = page
        self.gateway = Gateway()
        self.update = 0
        self.start(self.ENVIRON)

    def start(self, environ: dict[str, str]) -> None:
        queue = JobQueue(str(self.tmp / 'cards-queue'))
        self.jobs = InternalJobQueue(self.registry)
        settings = card_settings(environ)
        self.api = VerbAPI(People(self.registry, PreviewTokens('test')), queue, {'gateway-secret': 'gateway'}, lambda _: self.notion.client(),
                           WebhookApp(queue, ServerConfig(), registry=self.registry, inside=self.jobs),
                           data_sources={name: name for name in ('projects', 'contacts', 'studios')}, crm_cards=settings)
        delivery = CrmCardDelivery(self.registry, GatewayClient(self.gateway, 'secret'), on=settings.on)
        self.worker = Worker(InternalQueueClient(self.jobs), 'main', {**delivery.handlers(), 'chat.reply': self.reply})
        self.replies: list[str] = []

    def reply(self, job: Any) -> None:
        self.replies.append(str(job.payload['text']))

    def lead(self, name: str, status: str = 'Leads', registered: str = '2026-11-01', owner: str | None = None, **more: Any) -> str:
        properties: dict[str, Any] = {'Name': title(name), 'Status': select(status), **more}
        if owner:
            properties['Lead Owner'] = relation(self.contacts[owner])
        page = self.notion.add_page('projects', properties)['id']
        now, self.now = self.now, manila(registered + 'T09:00')
        project = self.project(page)
        self.now = now
        return project

    def push(self, body: dict[str, Any], telegram: int, key: str | None = None) -> dict[str, Any]:
        self.update += 1
        headers = {'Authorization': 'Bearer gateway-secret', 'X-Telegram-User-Id': str(telegram),
                   'Idempotency-Key': key or f'update-{self.update}'}
        answer = self.api(Request('POST', '/tap', headers, json.dumps({'from': {'id': telegram}, **body}).encode()))
        self.assertEqual(answer.status, 200, answer.body)
        while self.worker.run_once():
            pass
        return dict(answer.body)

    def leads(self, person: str, chat: int | None = None, key: str | None = None) -> dict[str, Any]:
        telegram = TELEGRAM[person]
        return self.push({'kind': 'command', 'command': 'leads', 'args': '', 'chat': chat or telegram, 'message_id': 5, 'update_id': 1}, telegram, key)

    def card(self) -> tuple[str, list[dict[str, str]]]:
        """The text and buttons of the newest card as Telegram shows it."""
        payload = self.gateway.calls[-1][1]
        return payload['text'], [button for row in payload['buttons'] for button in row]

    def tap(self, label: str, person: str, *, data: str | None = None, key: str | None = None) -> dict[str, Any]:
        if data is None:
            data = next(b['payload'] for b in self.card()[1] if b['text'].startswith(label))
        self.assertLessEqual(len(data.encode()), 53, data)
        telegram = TELEGRAM[person]
        ref = next(i for i, (path, _) in enumerate(self.gateway.calls, 1) if path == '/notify')
        return self.push({'data': data, 'chat': telegram, 'message_id': 1000 + ref}, telegram, key)

    def listed(self) -> list[str]:
        """The Lead names on the list card, in order."""
        return [line[2:].rsplit(', ', 1)[0] for line in self.card()[0].split('\n') if line.startswith('· ')]


class BrowseTests(CardCase):
    def test_thirty_open_leads_show_stage_buttons_with_counts_and_never_more_than_five_leads(self) -> None:
        stages = ('Leads', 'Negotiations', 'Proposal Made', 'Onboarding')
        for number in range(30):
            self.lead(f'Show {number:02d}', stages[number % 4])
        self.lead('Gone', 'Lost')
        self.lead('Running', 'In-Progress')
        self.assertEqual(self.leads(OWN), {'outcome': 'opened'})
        text, buttons = self.card()
        self.assertEqual(self.gateway.calls[-1][1]['to'], 705)
        self.assertIn('Open Leads: 30', text)
        self.assertEqual([b['text'] for b in buttons], ['Leads (8)', 'Negotiations (8)', 'Proposal Made (7)', 'Onboarding (7)'])
        self.tap('Leads', OWN)
        self.assertEqual(len(self.listed()), 5)
        self.assertEqual([b['text'] for b in self.card()[1]], [*self.listed(), 'Back', 'Next'])

    def test_the_longest_without_contact_is_first_and_next_and_back_reach_every_lead(self) -> None:
        for number in range(12):
            self.lead(f'Show {number:02d}', registered=f'2026-11-{number + 1:02d}')
        contacted = self.lead('Contacted', registered='2026-10-01')
        self.done_log(contacted, '2026-11-30')
        self.leads(OWN)
        self.tap('Leads', OWN)
        first = self.listed()
        self.assertEqual(first, [f'Show {n:02d}' for n in range(5)])
        self.assertIn('1 to 5 of 13', self.card()[0])
        self.tap('Next', OWN)
        second = self.listed()
        self.tap('Next', OWN)
        third = self.listed()
        self.assertEqual(second + third, [f'Show {n:02d}' for n in range(5, 12)] + ['Contacted'])
        self.assertNotIn('Next', [b['text'] for b in self.card()[1]])
        self.tap('Back', OWN)
        self.assertEqual(self.listed(), second)
        self.tap('Back', OWN)
        self.assertEqual(self.listed(), first)
        self.tap('Back', OWN)
        self.assertIn('Open Leads: 13', self.card()[0])

    def done_log(self, project: str, day: str) -> None:
        from t6.studios.entries import LogEntries, Values
        from datetime import date
        LogEntries(self.registry).add(Values(project, date.fromisoformat(day), 'call'), actor=ADA, source='api')

    def test_a_lead_opens_its_card_and_back_returns_to_the_list(self) -> None:
        studio = self.notion.add_page('studios', {'Name': title('Example Studio')})['id']
        client = self.notion.add_page('contacts', {'Name': title('Cleo Client')})['id']
        self.lead('Full <Show>', 'Negotiations', '2026-11-20', ADA, Studio=relation(studio), **{'Line Producer': relation(client)})
        self.lead('Bare Show', 'Negotiations', '2026-11-25')
        self.leads(OWN)
        self.tap('Negotiations', OWN)
        self.tap('Full', OWN)
        self.assertEqual(self.card()[0], '<b>Full &lt;Show&gt;</b>\nNegotiations, 11 days since last contact\nLead Owner: Ada Lead\n'
                                         'Studio: Example Studio\nClient contact: Cleo Client')
        self.tap('Back', OWN)
        self.tap('Bare', OWN)
        self.assertEqual(self.card()[0], '<b>Bare Show</b>\nNegotiations, 6 days since last contact\nLead Owner: nobody\n'
                                         'Studio: none\nClient contact: none\nMissing: Lead Owner, Studio, client contact')

    def test_quiet_days_are_28_7_3_and_7(self) -> None:
        for stage, days in (('Leads', 28), ('Negotiations', 7), ('Proposal Made', 3), ('Onboarding', 7)):
            for age in (days - 1, days):
                from datetime import date
                self.lead(f'{stage} {age}', stage, date.fromordinal(date(2026, 12, 1).toordinal() - age).isoformat())
        self.leads(OWN)
        self.assertIn('4 Leads quiet too long', self.card()[0])

    def test_the_card_is_sent_once_then_edited_and_a_redelivery_changes_nothing(self) -> None:
        self.lead('Show')
        self.leads(OWN, key='cmd-1')
        self.leads(OWN, key='cmd-1')
        self.assertEqual([path for path, _ in self.gateway.calls], ['/notify'])
        data = self.card()[1][0]['payload']
        self.assertEqual(self.tap('', OWN, data=data, key='tap-9'), {'outcome': 'shown'})
        self.assertEqual(self.tap('', OWN, data=data, key='tap-9'), {'outcome': 'shown'})
        self.assertEqual([path for path, _ in self.gateway.calls], ['/notify', '/edit'])
        self.assertEqual(self.tap('', OWN, data=data, key='tap-10'), {'outcome': 'already_handled'})  # an old button


class AccessTests(CardCase):
    def setUp(self) -> None:
        super().setUp()
        self.lead('Ada Show', owner=ADA)
        self.lead('Ben Show', owner=BEN)

    def seen(self, person: str) -> list[str]:
        self.assertEqual(self.leads(person), {'outcome': 'opened'})
        self.tap('Leads', person)
        return sorted(self.listed())

    def refused(self, person: str) -> None:
        sent = len(self.gateway.calls)
        self.assertEqual(self.leads(person), {'outcome': 'rejected'})
        self.assertEqual(len(self.gateway.calls), sent)
        self.assertEqual(self.replies[-1], REFUSED)

    def test_a_lead_owner_sees_their_own_and_a_post_producer_and_the_owner_see_all(self) -> None:
        self.assertEqual(self.seen(ADA), ['Ada Show'])
        self.gateway.calls.clear()
        self.assertEqual(self.seen(CAL), ['Ada Show', 'Ben Show'])
        self.gateway.calls.clear()
        self.assertEqual(self.seen(OWN), ['Ada Show', 'Ben Show'])
        self.refused(DEE)

    def test_a_stranger_is_refused_and_another_chat_is_ignored_silently(self) -> None:
        self.assertEqual(self.push({'kind': 'command', 'command': 'leads', 'args': '', 'chat': 999, 'message_id': 1, 'update_id': 1}, 999),
                         {'outcome': 'rejected'})
        self.assertEqual(self.replies, [REFUSED])
        self.assertEqual(self.leads(OWN, chat=-100), {'outcome': 'rejected'})
        self.assertEqual((self.replies, self.gateway.calls), ([REFUSED], []))

    def test_a_tap_from_somebody_else_is_refused_and_changes_nothing(self) -> None:
        self.leads(OWN)
        data = self.card()[1][0]['payload']
        calls = list(self.gateway.calls)
        for other in (CAL, DEE):
            self.assertEqual(self.tap('', other, data=data), {'outcome': 'rejected'})
        self.assertEqual(self.gateway.calls, calls)
        self.assertEqual(self.tap('', OWN, data=data), {'outcome': 'shown'})
        self.assertEqual(self.tap('', OWN, data='crm:nothing:1.m'), {'outcome': 'rejected'})

    def test_during_the_trial_only_the_trial_person_gets_the_command(self) -> None:
        self.start({**self.ENVIRON, 'T6_CRM_DM_TRIAL_PERSON_ID': OWN})
        self.assertEqual(self.seen(OWN), ['Ada Show', 'Ben Show'])
        for person in (ADA, CAL, DEE):
            self.refused(person)

    def test_a_live_role_leaves_the_trial_and_the_trial_person_keeps_the_others(self) -> None:
        self.start({**self.ENVIRON, 'T6_CRM_DM_TRIAL_PERSON_ID': DEE, 'T6_CRM_LIVE_ROLES': 'lead_owner'})
        self.assertEqual(self.seen(ADA), ['Ada Show'])
        self.refused(CAL)
        self.refused(OWN)
        self.gateway.calls.clear()
        self.assertEqual(self.seen(DEE), ['Ada Show', 'Ben Show'])  # post_producer has not left the trial
        self.start({**self.ENVIRON, 'T6_CRM_DM_TRIAL_PERSON_ID': DEE, 'T6_CRM_LIVE_ROLES': 'lead_owner, post_producer, accountant'})
        self.gateway.calls.clear()
        self.assertEqual(self.seen(CAL), ['Ada Show', 'Ben Show'])
        self.refused(DEE)

    def test_a_tap_is_checked_again_after_the_trial_starts(self) -> None:
        self.leads(CAL)
        data = self.card()[1][0]['payload']
        self.start({**self.ENVIRON, 'T6_CRM_DM_TRIAL_PERSON_ID': OWN})
        self.assertEqual(self.tap('', CAL, data=data), {'outcome': 'rejected'})


class OffTests(CardCase):
    ENVIRON = {'T6_CRM_POST_PRODUCER_TELEGRAM_IDS': '703'}

    def test_with_the_switch_off_the_command_is_ignored(self) -> None:
        self.lead('Show')
        for person in (OWN, DEE):
            self.assertEqual(self.leads(person), {'outcome': 'ignored'})
        self.assertEqual(self.leads(OWN, chat=999), {'outcome': 'ignored'})
        self.assertEqual(self.tap_data('crm:x:1.m'), {'outcome': 'ignored'})
        self.assertEqual((self.gateway.calls, self.replies, self.jobs.find('crm.deliver')), ([], [], []))

    def test_with_the_switch_off_the_10_am_message_still_goes_out(self) -> None:
        self.lead('Show', owner=ADA, registered='2026-10-01')
        projects = ProjectReader(self.notion.client(), 'projects').list()
        reminder = CrmReminder(People(self.registry, PreviewTokens('test')), InternalJobQueue(self.registry, clock=lambda: self.now),
                               GatewayClient(self.gateway, 'secret'), OWN, lambda: read_leads(self.registry, projects),
                               lambda _: None, clock=lambda: self.now)
        reminder.schedule()
        self.assertTrue(Worker(InternalQueueClient(reminder.queue), 'main', {'crm.reminder': reminder.handle}).run_once())
        self.assertEqual([(path, call['to']) for path, call in self.gateway.calls], [('/notify', 701)])

    def tap_data(self, data: str) -> dict[str, Any]:
        return self.push({'data': data, 'chat': 705, 'message_id': 1}, 705)


class SettingsTests(CardCase):
    def test_an_unknown_live_role_is_named(self) -> None:
        with self.assertRaisesRegex(ValueError, 'T6_CRM_LIVE_ROLES.*"boss"'):
            card_settings({'T6_CRM_LIVE_ROLES': 'lead_owner,boss'})

    def test_an_unknown_live_role_stops_the_api_and_the_worker(self) -> None:
        from t6.apps.server.__main__ import main as server
        from t6.apps.worker.__main__ import main as worker
        from test_worker_main import ENVIRON
        with patch.dict(os.environ, {'T6_CRM_LIVE_ROLES': 'boss'}), self.assertRaisesRegex(ValueError, 'boss'):
            server()
        stop = threading.Event()
        stop.set()
        err = StringIO()
        with redirect_stderr(err):
            self.assertEqual(worker({**ENVIRON, 'T6_CRM_LIVE_ROLES': 'boss'}, {'main': {}}, stop=stop), 2)
        self.assertIn('"boss"', err.getvalue())


if __name__ == '__main__':
    unittest.main()
