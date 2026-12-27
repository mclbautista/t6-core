"""Bills to send, sent and paid (#990): `/bills`, the bill cards and the `bill` verbs. Names and payment periods are made up."""
import contextlib
import io
import json
import os
import unittest
import uuid
from datetime import date
from typing import Any
from unittest.mock import patch

from crm_helper import ADA, BEN, manila
from test_crm_cards import CAL, DEE, OWN, TELEGRAM, CardCase
from test_crm_import import SERIAL_DEC_1, Tab
from test_crm_log_contact import LogCase
from t6.apps.worker.__main__ import main as worker_main
from t6.apps.worker.client import WorkerJob
from t6.integrations.notion.reads import ProjectReader
from t6.studios.config import card_settings
from t6.studios.entries import LogEntries
from t6.studios.sheet_log import COLUMNS, CrmSheetLog

DAYS = '9'  # a made-up payment period
ENVIRON = {'T6_CRM_CARDS': '1', 'T6_CRM_BILL_PAYMENT_DAYS': DAYS, 'T6_CRM_POST_PRODUCER_TELEGRAM_IDS': '703'}
CHANGED = "Changed after this, so I can't undo it."
STALE = 'Somebody changed this bill after you saw it.'
REFUSAL = 'Use /bills for this'


class BillCase(LogCase):
    ENVIRON = ENVIRON

    def setUp(self) -> None:
        super().setUp()
        env = patch.dict(os.environ, {key: value for key, value in self.ENVIRON.items()})
        env.start()
        self.addCleanup(env.stop)
        self.allow_billing(ADA)
        self.allow_billing(BEN)
        self.night = self.lead('Night Ferry', owner=ADA)

    def bill(self, verb: str, body: dict[str, Any], secret: str = 'ada-secret') -> dict[str, Any]:
        if verb != 'list':
            body = {'idempotency_key': uuid.uuid4().hex, **body}
        return self.call('/v1/bill/' + verb, body, secret)

    def written(self, verb: str, body: dict[str, Any], secret: str = 'ada-secret') -> dict[str, Any]:
        answer = self.bill(verb, body, secret)
        self.assertEqual(answer['outcome'], 'done', answer)
        return dict(answer['result'])

    def add(self, name: str = 'Extra edit', **body: Any) -> dict[str, Any]:
        return dict(self.written('add', {'project': self.night, 'name': name, **body})['bill'])

    def bills(self) -> list[dict[str, Any]]:
        answer = self.bill('list', {})
        self.assertEqual(answer['outcome'], 'done', answer)
        return list(answer['result']['bills'])

    def one(self, bill: str) -> dict[str, Any]:
        (found,) = [b for b in self.bills() if b['bill'] == bill]
        return found

    def versions_of(self, bill: str) -> list[tuple[Any, ...]]:
        with self.registry._transaction() as db:
            return db.execute('SELECT revision, state, due, sent_on, invoice, actor, at, source FROM crm_bill_versions WHERE bill_id = ? ORDER BY revision', (bill,)).fetchall()

    def bills_command(self, person: str = ADA, args: str = '') -> dict[str, Any]:
        return self.command('bills', person, args)

    def open_bill(self, person: str = ADA, label: str = 'Extra edit') -> None:
        """`/bills night`, then the button of one bill."""
        self.assertEqual(self.bills_command(person, 'night'), {'outcome': 'opened'})
        self.press(label, person)


class VerbTests(BillCase):
    def test_bill_add_makes_an_other_bill_due_today(self) -> None:
        bill = self.add()
        self.assertEqual([bill[k] for k in ('project_id', 'kind', 'name', 'state', 'due', 'revision', 'days_late')],
                         [self.night, 'other', 'Extra edit', 'to_send', '2026-12-01', 1, 0])
        self.assertEqual(self.versions_of(bill['bill']), [(1, 'to_send', '2026-12-01', None, None, ADA, self.now, 'api')])

    def test_a_project_has_at_most_one_bill_of_each_of_the_three_stage_kinds_that_was_not_removed(self) -> None:
        for kind, name in (('down_payment', 'Down payment'), ('picture_lock', 'Picture lock'), ('final_delivery', 'Final delivery')):
            first = dict(self.written('add', {'project': self.night, 'kind': kind})['bill'])
            self.assertEqual([first['name'], first['state'], first['due']], [name, 'waiting', None])
            refused = self.bill('add', {'project': self.night, 'kind': kind})
            self.assertEqual((refused['outcome'], refused['rule']), ('refused', 'duplicate'))
            removed = self.written('remove', {'bill': first['bill'], 'revision': 1})
            self.written('add', {'project': self.night, 'kind': kind})
            undo = self.bill('undo', {'action': removed['action']})  # it would make a second one
            self.assertEqual(undo['reason'], CHANGED)
        self.add()
        self.add()
        self.assertEqual(len([b for b in self.bills() if b['state'] != 'removed']), 5)

    def test_every_change_adds_one_version_and_undo_puts_it_back(self) -> None:
        bill = self.add(due='2026-12-10')['bill']
        changes: list[tuple[str, dict[str, Any], dict[str, Any]]] = [
            ('update', {'state': 'sent'}, {'state': 'sent', 'sent_on': '2026-12-01'}),
            ('update', {'due': '2026-12-17'}, {'due': '2026-12-17'}),
            ('update', {'invoice': 'INV-0001'}, {'invoice': 'INV-0001'}),
            ('remove', {}, {'state': 'removed'}),
        ]
        revision = 1
        for verb, change, expected in changes:
            with self.subTest(change=change):
                before = self.one(bill)
                made = self.written(verb, {'bill': bill, 'revision': revision, **change})
                self.assertEqual({k: self.one(bill)[k] for k in expected}, expected)
                self.assertEqual(len(self.versions_of(bill)), revision + 1)
                self.written('undo', {'action': made['action']})
                self.assertEqual(len(self.versions_of(bill)), revision + 2)
                after = self.one(bill)
                self.assertEqual({k: after[k] for k in ('state', 'due', 'sent_on', 'invoice')},
                                 {k: before[k] for k in ('state', 'due', 'sent_on', 'invoice')})
                revision += 2

    def test_paid_follows_sent_and_undo_of_paid_is_sent_again(self) -> None:
        bill = self.add()['bill']
        refused = self.bill('update', {'bill': bill, 'revision': 1, 'state': 'paid'})
        self.assertEqual((refused['outcome'], refused['rule']), ('refused', 'state'))
        self.written('update', {'bill': bill, 'revision': 1, 'state': 'sent'})
        paid = self.written('update', {'bill': bill, 'revision': 2, 'state': 'paid'})
        self.assertEqual(self.one(bill)['state'], 'paid')
        self.written('undo', {'action': paid['action']})
        self.assertEqual((self.one(bill)['state'], self.one(bill)['sent_on']), ('sent', '2026-12-01'))

    def test_undo_of_add_leaves_the_bill_removed(self) -> None:
        made = self.written('add', {'project': self.night, 'name': 'Extra edit'})
        self.written('undo', {'action': made['action']})
        self.assertEqual(self.one(made['bill']['bill'])['state'], 'removed')
        self.assertEqual(len(self.versions_of(made['bill']['bill'])), 2)

    def test_a_retry_changes_nothing_and_an_outdated_revision_is_refused(self) -> None:
        bill = self.add()['bill']
        body = {'bill': bill, 'revision': 1, 'state': 'sent', 'idempotency_key': 'k-1'}
        first = self.written('update', body)
        self.assertEqual(self.written('update', body), first)
        other = self.bill('update', {**body, 'state': 'paid'})
        self.assertEqual(other['rule'], 'idempotency_key')
        stale = self.bill('update', {'bill': bill, 'revision': 1, 'state': 'sent'}, 'ben-secret')
        self.assertEqual((stale['outcome'], stale['rule']), ('refused', 'stale'))
        self.assertEqual(len(self.versions_of(bill)), 2)

    def test_undo_after_a_newer_change_is_refused_and_only_the_maker_may_undo(self) -> None:
        bill = self.add()['bill']
        sent = self.written('update', {'bill': bill, 'revision': 1, 'state': 'sent'})
        self.assertEqual(self.bill('undo', {'action': sent['action']}, 'ben-secret')['reason'], 'Only the Person who made the change can undo it.')
        self.written('update', {'bill': bill, 'revision': 2, 'invoice': 'INV-0002'}, 'ben-secret')
        refused = self.bill('undo', {'action': sent['action']})
        self.assertEqual((refused['outcome'], refused['reason']), ('refused', CHANGED))
        self.assertEqual(len(self.versions_of(bill)), 3)

    def test_lead_undo_and_bill_undo_take_only_their_own_actions(self) -> None:
        made = self.written('add', {'project': self.night, 'name': 'Extra edit'})
        refused = self.call('/v1/lead/undo', {'action': made['action'], 'idempotency_key': 'x'})
        self.assertEqual((refused['outcome'], refused['rule']), ('refused', 'action'))

    def test_the_project_payment_period_is_set_with_bill_update_and_undone(self) -> None:
        bill = self.add()['bill']
        self.written('update', {'bill': bill, 'revision': 1, 'state': 'sent'})
        made = self.written('update', {'project': self.night, 'payment_days': 2})
        self.now = manila('2026-12-20T09:00')
        self.assertEqual(self.one(bill)['days_late'], 17)
        self.written('undo', {'action': made['action']})
        self.assertEqual(self.one(bill)['days_late'], 10)

    def test_days_late_count_from_the_sent_date_plus_the_period(self) -> None:
        other = self.lead('Glass Harbor')
        self.written('update', {'project': other, 'payment_days': 4})
        default, own = self.add()['bill'], self.written('add', {'project': other, 'name': 'Extra edit'})['bill']['bill']
        for bill in (default, own):
            self.written('update', {'bill': bill, 'revision': 1, 'state': 'sent'})
        for day, expected in (('2026-12-05', (0, 0)), ('2026-12-06', (0, 1)), ('2026-12-10', (0, 5)), ('2026-12-11', (1, 6))):
            self.now = manila(f'{day}T09:00')
            self.assertEqual((self.one(default)['days_late'], self.one(own)['days_late']), expected, day)
        self.written('update', {'bill': default, 'revision': 2, 'state': 'paid'})
        self.assertEqual(self.one(default)['days_late'], 0)

    def test_bad_input_is_refused(self) -> None:
        bill = self.add()['bill']
        for verb, body, rule in (('add', {'project': self.night}, 'name'), ('add', {'project': self.night, 'name': 'x', 'kind': 'deposit'}, 'kind'),
                                 ('add', {'project': 'nothing', 'name': 'x'}, 'project'), ('update', {'bill': 'nothing', 'revision': 1, 'state': 'sent'}, 'bill'),
                                 ('update', {'bill': bill, 'revision': 1}, 'input'), ('update', {'bill': bill, 'revision': 1, 'due': 'soon'}, 'due'),
                                 ('update', {'project': self.night, 'payment_days': -1}, 'payment_days'),
                                 ('update', {'bill': bill, 'revision': 1, 'payment_days': 3}, 'input')):
            with self.subTest(body=body):
                refused = self.bill(verb, body)
                self.assertEqual((refused['outcome'], refused.get('rule')), ('refused', rule), refused)
        self.assertEqual(len(self.versions_of(bill)), 1)


class CardTests(BillCase):
    def test_bills_counts_what_is_to_send_and_not_paid_and_offers_recent_projects(self) -> None:
        self.add('Due now')
        self.add('Due later', due='2026-12-20')
        sent = self.add('Gone out')['bill']
        self.written('update', {'bill': sent, 'revision': 1, 'state': 'sent'})
        for number in range(6):
            project = self.lead(f'Harbor {number}')
            self.written('add', {'project': project, 'name': 'Extra edit'})
        self.assertEqual(self.bills_command(), {'outcome': 'opened'})
        text = self.card()[0]
        self.assertIn('To send: 7', text)
        self.assertIn('Not paid: 1', text)
        self.assertEqual(self.buttons(), ['Go through them', *(f'Harbor {n}' for n in (5, 4, 3, 2, 1))])
        self.assertTrue(self.asks())

    def test_a_typed_name_shows_the_bills_of_that_project(self) -> None:
        self.add()
        self.bills_command()
        self.assertEqual(self.type('NIGHT', ADA), {'outcome': 'shown'})
        self.assertIn('<b>Night Ferry</b>', self.card()[0])
        self.assertIn('Extra edit: to send, due 1 Dec', self.card()[0])
        self.assertEqual(self.buttons(), ['Extra edit', 'Add a bill', 'Back'])
        self.press('Back', ADA)
        self.assertIn('To send: 1', self.card()[0])

    def test_sent_then_paid_then_undo_on_the_card(self) -> None:
        bill = self.add()['bill']
        self.open_bill()
        self.assertEqual(self.buttons(), ['Sent', 'Remind me next week', 'Remove', 'Back'])
        self.press('Sent', ADA)
        self.assertEqual(self.one(bill)['state'], 'sent')
        self.assertEqual(self.versions_of(bill)[-1][5:], (ADA, self.now, 'telegram'))
        self.assertEqual(self.buttons(), ['Undo', 'Back'])
        self.press('Back', ADA)
        self.press('Extra edit', ADA)
        self.assertEqual(self.buttons(), ['Paid', 'Remove', 'Back'])
        self.press('Paid', ADA)
        self.assertEqual(self.one(bill)['state'], 'paid')
        self.press('Undo', ADA)
        self.assertEqual(self.one(bill)['state'], 'sent')
        self.assertIn('Undone.', self.card()[0])

    def test_remind_me_next_week_and_remove_on_the_card_each_add_one_version_and_undo_puts_it_back(self) -> None:
        bill = self.add()['bill']
        for label, key, value in (('Remind me next week', 'due', '2026-12-08'), ('Remove', 'state', 'removed')):
            with self.subTest(label=label):
                before, count = self.one(bill), len(self.versions_of(bill))
                self.open_bill()
                self.press(label, ADA)
                self.assertEqual((self.one(bill)[key], len(self.versions_of(bill))), (value, count + 1))
                self.press('Undo', ADA)
                self.assertEqual((self.one(bill)[key], len(self.versions_of(bill))), (before[key], count + 2))

    def test_a_repeated_tap_saves_once(self) -> None:
        bill = self.add()['bill']
        self.open_bill()
        data = next(b['payload'] for b in self.card()[1] if b['text'] == 'Sent')
        self.assertEqual(self.press('', ADA, data=data, key='tap-1'), {'outcome': 'shown'})
        self.assertEqual(self.press('', ADA, data=data, key='tap-1'), {'outcome': 'shown'})
        self.assertEqual(self.press('', ADA, data=data, key='tap-2'), {'outcome': 'already_handled'})
        self.assertEqual(len(self.versions_of(bill)), 2)

    def test_the_second_person_to_tap_a_bill_that_changed_is_told_and_nothing_is_saved_twice(self) -> None:
        bill = self.add()['bill']
        self.open_bill(ADA)
        ada = next(b['payload'] for b in self.card()[1] if b['text'] == 'Sent')
        ada_ref = len(self.gateway.calls) - 1
        ada_message = self.gateway.calls[ada_ref][1]['message_ref']
        self.open_bill(BEN)
        self.press('Sent', BEN)
        self.assertEqual(self.push({'data': ada, 'chat': TELEGRAM[ADA], 'message_id': 1000 + ada_message}, TELEGRAM[ADA]), {'outcome': 'shown'})
        self.assertIn(STALE, self.card()[0])
        self.assertIn('Sent 1 Dec, not paid', self.card()[0])
        self.assertEqual(self.buttons(), ['Paid', 'Remove', 'Back'])
        self.assertEqual(len(self.versions_of(bill)), 2)

    def test_undo_on_the_card_after_a_newer_change_is_refused(self) -> None:
        bill = self.add()['bill']
        self.open_bill()
        self.press('Sent', ADA)
        self.written('update', {'bill': bill, 'revision': 2, 'state': 'paid'}, 'ben-secret')
        self.press('Undo', ADA)
        self.assertIn(CHANGED, self.card()[0])
        self.assertEqual(self.one(bill)['state'], 'paid')

    def test_add_a_bill_asks_for_a_name_and_makes_it_due_today(self) -> None:
        self.bills_command(args='night')
        self.press('Add a bill', ADA)
        self.assertTrue(self.asks())
        self.assertEqual(self.type('  Extra <grade> ', ADA, key='reply-3'), {'outcome': 'saved'})
        self.assertEqual(self.type('  Extra <grade> ', ADA, key='reply-3'), {'outcome': 'saved'})
        (bill,) = self.bills()
        self.assertEqual([bill[k] for k in ('name', 'kind', 'state', 'due')], ['Extra <grade>', 'other', 'to_send', '2026-12-01'])
        self.assertIn('Extra &lt;grade&gt;', self.card()[0])
        self.assertFalse(self.asks())
        self.press('Undo', ADA)
        self.assertEqual(self.bills()[0]['state'], 'removed')

    def test_go_through_them_shows_one_bill_at_a_time_to_send_first(self) -> None:
        sent = self.add('Gone out')['bill']
        self.written('update', {'bill': sent, 'revision': 1, 'state': 'sent'})
        self.add('Due now')
        self.add('Due later', due='2026-12-20')
        self.now = manila('2026-12-13T09:00')
        self.bills_command()
        self.press('Go through them', ADA)
        self.assertIn('Due now', self.card()[0])
        self.assertEqual(self.buttons(), ['Sent', 'Remind me next week', 'Remove', 'Next'])
        self.press('Sent', ADA)
        self.assertEqual(self.buttons(), ['Undo', 'Next'])
        self.press('Next', ADA)
        self.assertIn('Gone out', self.card()[0])
        self.assertIn('3 days late', self.card()[0])
        self.assertEqual(self.buttons(), ['Paid', 'Remove', 'Next'])
        self.press('Next', ADA)
        self.assertIn('That was the last one.', self.card()[0])

    def test_a_tap_from_somebody_else_or_after_the_permission_is_gone_saves_nothing(self) -> None:
        bill = self.add()['bill']
        self.open_bill()
        data = next(b['payload'] for b in self.card()[1] if b['text'] == 'Sent')
        self.assertEqual(self.press('', BEN, data=data), {'outcome': 'rejected'})
        with self.registry._transaction() as db:
            db.execute("DELETE FROM person_permissions WHERE person_id = ?", (ADA,))
        self.assertEqual(self.press('', ADA, data=data), {'outcome': 'rejected'})
        self.assertEqual(len(self.versions_of(bill)), 1)


class AccessTests(BillCase):
    def test_without_pipeline_bills_answers_one_line_that_names_no_bill(self) -> None:
        self.add('Zebra bill')
        for person in (CAL, DEE, OWN):
            with self.subTest(person=person):
                calls = len(self.gateway.calls)
                for args in ('', 'night'):
                    self.assertEqual(self.bills_command(person, args), {'outcome': 'rejected'})
                self.assertEqual(len(self.gateway.calls), calls)
                self.assertEqual(self.replies[-1], 'You need the pipeline permission for /bills.')

    def test_during_the_trial_only_the_trial_person_or_a_live_accountant_gets_the_command(self) -> None:
        self.start({**ENVIRON, 'T6_CRM_DM_TRIAL_PERSON_ID': BEN})
        self.assertEqual(self.bills_command(ADA), {'outcome': 'rejected'})
        self.assertEqual(self.bills_command(BEN), {'outcome': 'opened'})
        self.start({**ENVIRON, 'T6_CRM_DM_TRIAL_PERSON_ID': BEN, 'T6_CRM_LIVE_ROLES': 'accountant', 'T6_CRM_ACCOUNTANT_TELEGRAM_IDS': '701'})
        self.assertEqual(self.bills_command(ADA), {'outcome': 'opened'})

    def test_without_pipeline_every_bill_verb_answers_as_if_there_were_no_bill(self) -> None:
        made = self.written('add', {'project': self.night, 'name': 'Zebra bill'})
        with self.registry._transaction() as db:
            db.execute("DELETE FROM person_permissions WHERE person_id = ?", (ADA,))
        bill = made['bill']['bill']
        for verb, body in (('list', {}), ('add', {'project': self.night, 'name': 'x'}), ('update', {'bill': bill, 'revision': 1, 'state': 'sent'}),
                           ('remove', {'bill': bill, 'revision': 1}), ('undo', {'action': made['action']})):
            with self.subTest(verb=verb):
                answer = self.bill(verb, body)
                self.assertEqual((answer['outcome'], answer['rule']), ('refused', 'permission'))
                self.assertNotIn('Zebra', json.dumps(answer))
                unknown = self.bill(verb, {**body, **({'bill': 'nothing'} if 'bill' in body else {})})
                self.assertEqual((unknown['rule'], unknown['reason']), (answer['rule'], answer['reason']))

    def test_project_activity_and_project_links_show_no_bill(self) -> None:
        bill = self.add('Zebra bill')['bill']
        self.written('update', {'bill': bill, 'revision': 1, 'state': 'sent', 'invoice': 'INV-ZEBRA'})
        self.assertEqual([e.summary for e in self.registry.activity(self.night, billing=False) if 'bill' in e.summary.lower()], [])
        self.assertNotIn('Zebra', json.dumps([(e.action, e.after) for e in self.registry.audit(self.night, billing=False)]))
        with self.registry._transaction() as db:
            db.execute("INSERT INTO person_permissions VALUES (?, 'operator')", (BEN,))
            db.execute("DELETE FROM person_permissions WHERE person_id = ? AND permission = 'pipeline'", (BEN,))
        for path, body in (('/v1/project/activity', {'project': self.night}), ('/v1/project/links', {'project': self.night}),
                           ('/v1/project/crm-links', {'project': self.night})):
            with self.subTest(path=path):
                answer = self.call(path, body, 'ben-secret')
                self.assertEqual(answer['outcome'], 'done', answer)
                self.assertNotIn('zebra', json.dumps(answer).lower())

    def test_the_sheet_log_tab_shows_no_bill(self) -> None:
        self.add('Zebra bill')
        tab = Tab()
        CrmSheetLog(self.registry, lambda: tab, tab).handlers()['sheets.crm_log'](
            WorkerJob(1, 'main', 'sheets.crm_log', 'd', {'action': 'refresh', 'email': 'producer@example.com'}, 't', 1))
        self.assertEqual(tab.rows, [list(COLUMNS)])

    def test_the_briefs_show_no_bill(self) -> None:
        """The Wednesday brief reads Concerns and PM Notes, the 10:00 message the CRM log: a bill adds to neither."""
        self.add('Zebra bill')
        with self.registry._transaction() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM concerns').fetchone()[0], 0)
        self.assertEqual(LogEntries(self.registry).current(), [])
        from t6.persons.person import People
        from t6.preview import PreviewTokens
        from t6.apps.worker import Worker
        from t6.apps.worker.gateway import GatewayClient
        from t6.apps.worker.internal_queue import InternalJobQueue, InternalQueueClient
        from t6.studios.reminder import CrmReminder, read_leads
        projects = ProjectReader(self.notion.client(), 'projects').list()
        reminder = CrmReminder(People(self.registry, PreviewTokens('test')), InternalJobQueue(self.registry, clock=lambda: self.now),
                               GatewayClient(self.gateway, 'secret'), OWN, lambda: read_leads(self.registry, projects), lambda _: None, clock=lambda: self.now)
        reminder.schedule()
        Worker(InternalQueueClient(reminder.queue), 'main', {'crm.reminder': reminder.handle}).run_once()
        self.assertNotIn('Zebra', json.dumps(self.gateway.calls))


class BillingRowTests(BillCase):
    def log(self, **body: Any) -> dict[str, Any]:
        return self.call('/v1/crm/log', {'project': self.night, 'kind': 'billing', **body})

    def test_crm_log_refuses_a_billing_entry_with_a_reminder_and_takes_one_without(self) -> None:
        refused = self.log(remind_on='2026-12-09')
        self.assertEqual((refused['outcome'], refused['reason']), ('refused', REFUSAL))
        self.assertEqual(self.log()['outcome'], 'done')
        self.assertEqual(len(LogEntries(self.registry).current()), 1)

    def test_an_entry_cannot_be_changed_into_a_billing_reminder(self) -> None:
        entry = self.log()['result']['entry']
        refused = self.call('/v1/crm/update', {'entry': entry['entry_id'], 'revision': 1, 'remind_on': '2026-12-09'})
        self.assertEqual(refused['reason'], REFUSAL)

    def test_an_existing_billing_reminder_stays_and_can_be_done(self) -> None:
        with patch.dict(os.environ, {'T6_CRM_CARDS': ''}):
            entry = self.log(remind_on='2026-12-01')['result']['entry']
        done = self.call('/v1/crm/done', {'entry': entry['entry_id'], 'revision': 1})
        self.assertEqual((done['outcome'], done['result']['entry']['done']), ('done', True))

    def test_the_sheet_import_refuses_a_billing_row_with_a_reminder_and_takes_one_without(self) -> None:
        tab = Tab()
        label = f'Night Ferry · {self.night}'
        with_reminder = tab.type(date=SERIAL_DEC_1, project=label, kind='billing', remind_on=SERIAL_DEC_1)
        without = tab.type(date=SERIAL_DEC_1, project=label, kind='billing')
        log = CrmSheetLog(self.registry, lambda: tab, tab, bills_on=card_settings(ENVIRON).bills_on)
        log.handlers()['sheets.crm_log'](WorkerJob(1, 'main', 'sheets.crm_log', 'd', {'action': 'import', 'email': 'producer@example.com'}, 't', 1))
        self.assertEqual((tab.get(with_reminder, 'result'), tab.get(without, 'result')), (REFUSAL, 'Imported'))
        self.assertEqual(len(LogEntries(self.registry).current()), 1)


class NoPaymentPeriodTests(BillCase):
    ENVIRON = {'T6_CRM_CARDS': '1'}

    def test_bills_are_off_and_say_so(self) -> None:
        self.assertEqual(self.bills_command(), {'outcome': 'rejected'})
        self.assertEqual(self.replies, ['Bills are off: the payment period is not set.'])
        self.assertEqual(self.gateway.calls, [])
        for verb, body in (('list', {}), ('add', {'project': self.night, 'name': 'x'}), ('undo', {'action': 'any'})):
            self.assertEqual(self.bill(verb, body)['rule'], 'bills_off', verb)
        entry = self.call('/v1/crm/log', {'project': self.night, 'kind': 'billing', 'remind_on': '2026-12-09'})
        self.assertEqual(entry['outcome'], 'done')  # /bills cannot take it, so the log still does

    def test_the_worker_start_log_says_that_bills_are_off(self) -> None:
        said = self.start_log({'T6_CRM_CARDS': '1'})
        self.assertIn('bills are off: T6_CRM_BILL_PAYMENT_DAYS is not set', said)
        self.assertNotIn('bills are off', self.start_log({'T6_CRM_CARDS': '1', 'T6_CRM_BILL_PAYMENT_DAYS': DAYS}))
        self.assertNotIn('bills', self.start_log({}))

    def start_log(self, environ: dict[str, str]) -> str:
        import threading
        stop = threading.Event()
        stop.set()
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            worker_main({'T6_WORKER_QUEUE': 'main', 'T6_SERVER_URL': 'http://127.0.0.1:1', 'T6_WORKER_SECRET': 'x', **environ},
                        handlers={'main': {}}, stop=stop)
        return errors.getvalue()

    def test_a_bad_payment_period_stops_the_start(self) -> None:
        for bad in ('soon', '-1'):
            with self.assertRaisesRegex(ValueError, 'T6_CRM_BILL_PAYMENT_DAYS'):
                card_settings({'T6_CRM_CARDS': '1', 'T6_CRM_BILL_PAYMENT_DAYS': bad})


class SwitchOffTests(BillCase):
    ENVIRON = {'T6_CRM_BILL_PAYMENT_DAYS': DAYS}

    def test_with_the_switch_off_nothing_of_bills_is_visible(self) -> None:
        self.assertEqual(self.bills_command(), {'outcome': 'ignored'})
        for verb, body in (('list', {}), ('add', {'project': self.night, 'name': 'x'}), ('update', {'bill': 'x', 'revision': 1, 'state': 'sent'}),
                           ('remove', {'bill': 'x', 'revision': 1}), ('undo', {'action': 'x'})):
            with self.subTest(verb=verb):
                self.assertEqual(self.bill(verb, body)['rule'], 'crm_cards_off')
        entry = self.call('/v1/crm/log', {'project': self.night, 'kind': 'billing', 'remind_on': '2026-12-09'})
        self.assertEqual(entry['outcome'], 'done')
        self.assertEqual((self.gateway.calls, self.replies), ([], []))


if __name__ == '__main__':
    unittest.main()
