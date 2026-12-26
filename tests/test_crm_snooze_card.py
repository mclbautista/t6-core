"""`/snooze` (#983): a pushed command and taps over `POST /tap` that pause and resume a Person's CRM reminders."""
import unittest
from datetime import date
from typing import Any

from crm_helper import ADA, BEN, manila
from test_crm_cards import CAL, DEE, OWN, REFUSED, TELEGRAM, CardCase
from t6.apps.worker import Worker
from t6.apps.worker.gateway import GatewayClient
from t6.apps.worker.internal_queue import InternalJobQueue, InternalQueueClient
from t6.integrations.notion.reads import ProjectReader
from t6.persons.person import People
from t6.preview import PreviewTokens
from t6.studios.config import CrmRoles
from t6.studios.reminder import CrmReminder, read_leads
from t6.studios.snooze import Snoozes

PAUSE = ['1 week', '2 weeks', '30 days']
ON = 'Turn them back on'


class SnoozeCase(CardCase):
    ENVIRON = {'T6_CRM_CARDS': '1', 'T6_CRM_POST_PRODUCER_TELEGRAM_IDS': '703', 'T6_CRM_ACCOUNTANT_TELEGRAM_IDS': '704'}

    def snooze_command(self, person: str, chat: int | None = None, key: str | None = None) -> dict[str, Any]:
        telegram = TELEGRAM[person]
        return self.push({'kind': 'command', 'command': 'snooze', 'args': '', 'chat': chat or telegram, 'message_id': 5, 'update_id': 1},
                         telegram, key)

    def labels(self) -> list[str]:
        return [button['text'] for button in self.card()[1]]

    def paused(self) -> dict[str, date]:
        return Snoozes(self.registry).active(Snoozes(self.registry).today())

    def audits(self, action: str) -> int:
        with self.registry._transaction() as db:
            return int(db.execute('SELECT COUNT(*) FROM audit WHERE action = ?', (action,)).fetchone()[0])

    def opened(self, person: str) -> None:
        self.gateway.calls.clear()
        self.assertEqual(self.snooze_command(person), {'outcome': 'opened'})

    def refused(self, person: str) -> None:
        sent = len(self.gateway.calls)
        self.assertEqual(self.snooze_command(person), {'outcome': 'rejected'})
        self.assertEqual(len(self.gateway.calls), sent)
        self.assertEqual(self.replies[-1], REFUSED)


class PauseTests(SnoozeCase):
    def test_each_button_pauses_through_7_14_or_30_days_from_today_and_the_card_shows_the_date(self) -> None:
        for label, until in (('1 week', '2026-12-08'), ('2 weeks', '2026-12-15'), ('30 days', '2026-12-31')):
            self.opened(OWN)
            self.assertEqual(self.card()[0], '<b>Pause my reminders</b>\nYour leads and reminders go to the Post Producer until then.')
            self.assertEqual(self.labels(), PAUSE)
            self.assertEqual(self.tap(label, OWN), {'outcome': 'shown'})
            self.assertEqual(self.card(), (f'<b>Reminders paused until {until}</b>', self.card()[1]))
            self.assertEqual(self.labels(), [ON])
            self.assertEqual(self.paused(), {OWN: date.fromisoformat(until)})
            self.tap(ON, OWN)
            self.assertEqual(self.paused(), {})
            self.assertEqual(self.labels(), PAUSE)

    def test_today_is_the_day_in_manila(self) -> None:
        self.now = manila('2026-12-02T00:30')  # still 12-01 in UTC
        self.opened(OWN)
        self.tap('1 week', OWN)
        self.assertEqual(self.paused(), {OWN: date(2026, 12, 9)})

    def test_the_command_shows_a_pause_already_running(self) -> None:
        Snoozes(self.registry).snooze(OWN, '2026-12-05')
        self.opened(OWN)
        self.assertEqual(self.card()[0], '<b>Reminders paused until 2026-12-05</b>')
        self.assertEqual(self.labels(), [ON])

    def test_a_retried_command_or_tap_changes_nothing(self) -> None:
        self.assertEqual(self.snooze_command(OWN, key='cmd-1'), {'outcome': 'opened'})
        self.assertEqual(self.snooze_command(OWN, key='cmd-1'), {'outcome': 'opened'})
        self.assertEqual([path for path, _ in self.gateway.calls], ['/notify'])
        data = self.card()[1][0]['payload']
        self.assertEqual(self.tap('', OWN, data=data, key='tap-1'), {'outcome': 'shown'})
        self.assertEqual(self.tap('', OWN, data=data, key='tap-1'), {'outcome': 'shown'})
        self.assertEqual(self.tap('', OWN, data=data, key='tap-2'), {'outcome': 'already_handled'})
        self.assertEqual(self.audits('crm_snooze'), 1)

    def test_turning_them_back_on_sends_the_next_message_as_usual(self) -> None:
        self.lead('Ada Show', owner=ADA, registered='2026-10-01')
        projects = ProjectReader(self.notion.client(), 'projects').list()
        reminder = CrmReminder(People(self.registry, PreviewTokens('test')), InternalJobQueue(self.registry, clock=lambda: self.now),
                               GatewayClient(self.gateway, 'secret'), OWN, lambda: read_leads(self.registry, projects),
                               lambda _: None, clock=lambda: self.now, roles=CrmRoles(post_producer=frozenset({703})))

        def morning(day: str) -> list[int]:
            self.now = manila(day + 'T10:00')
            self.gateway.calls.clear()
            reminder.schedule()
            self.assertTrue(Worker(InternalQueueClient(reminder.queue), 'main', {'crm.reminder': reminder.handle}).run_once())
            return [call['to'] for _, call in self.gateway.calls]

        self.opened(ADA)
        self.tap('2 weeks', ADA)
        self.assertEqual(morning('2026-12-02'), [703])  # the Post Producer covers
        self.gateway.calls.clear()
        self.opened(ADA)
        self.assertEqual(self.tap(ON, ADA), {'outcome': 'shown'})
        self.assertEqual(morning('2026-12-03'), [701])


class AccessTests(SnoozeCase):
    def setUp(self) -> None:
        super().setUp()
        self.lead('Ada Show', owner=ADA)

    def test_the_four_roles_may_use_it_and_anyone_else_is_refused(self) -> None:
        for person in (ADA, CAL, DEE, OWN):  # Lead Owner, Post Producer, Accountant, owner
            self.opened(person)
        self.refused(BEN)
        self.assertEqual(self.paused(), {})

    def test_another_chat_is_ignored_silently(self) -> None:
        self.assertEqual(self.snooze_command(OWN, chat=-100), {'outcome': 'rejected'})
        self.assertEqual((self.replies, self.gateway.calls), ([], []))

    def test_during_the_trial_only_the_trial_person_can_use_it(self) -> None:
        self.start({**self.ENVIRON, 'T6_CRM_DM_TRIAL_PERSON_ID': OWN})
        for person in (ADA, BEN, CAL, DEE):
            self.refused(person)
        self.opened(OWN)
        self.assertEqual(self.tap('1 week', OWN), {'outcome': 'shown'})

    def test_the_trial_person_keeps_it_for_the_roles_that_have_not_left_the_trial(self) -> None:
        self.start({**self.ENVIRON, 'T6_CRM_DM_TRIAL_PERSON_ID': BEN})
        self.opened(BEN)
        self.start({**self.ENVIRON, 'T6_CRM_DM_TRIAL_PERSON_ID': BEN, 'T6_CRM_LIVE_ROLES': 'lead_owner, post_producer, accountant'})
        self.refused(BEN)

    def test_a_role_that_left_the_trial_may_use_it(self) -> None:
        self.start({**self.ENVIRON, 'T6_CRM_DM_TRIAL_PERSON_ID': OWN, 'T6_CRM_LIVE_ROLES': 'accountant'})
        self.opened(DEE)
        self.refused(ADA)
        self.refused(CAL)

    def test_a_tap_from_somebody_else_or_after_the_trial_starts_changes_nothing(self) -> None:
        self.opened(CAL)
        data = self.card()[1][0]['payload']
        self.assertEqual(self.tap('', OWN, data=data), {'outcome': 'rejected'})
        self.start({**self.ENVIRON, 'T6_CRM_DM_TRIAL_PERSON_ID': OWN})
        self.assertEqual(self.tap('', CAL, data=data), {'outcome': 'rejected'})
        self.assertEqual(self.paused(), {})


class OffTests(SnoozeCase):
    ENVIRON = {'T6_CRM_POST_PRODUCER_TELEGRAM_IDS': '703'}

    def test_with_the_switch_off_the_command_is_ignored(self) -> None:
        self.assertEqual(self.snooze_command(OWN), {'outcome': 'ignored'})
        self.assertEqual((self.gateway.calls, self.replies, self.jobs.find('crm.deliver'), self.paused()), ([], [], [], {}))


if __name__ == '__main__':
    unittest.main()
