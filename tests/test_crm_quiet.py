"""The Monday message with at most five quiet Leads, its review card and `lead defer` (#987).

The reminder job with a fake gateway and clock; the taps and the verbs through the API with a temporary database and the fake Notion."""
import itertools
import json
import os
import unittest
import unittest.mock
from datetime import date, timedelta
from typing import Any

from crm_helper import ADA, BEN, manila
from test_crm_cards import CAL, OWN
from test_crm_move import MoveCase
from t6.apps.server import crm_cards
from t6.apps.server.app import Response
from t6.domain import CrmStage
from t6.studios import quiet
from t6.studios.cards import CrmCards
from t6.apps.worker import Worker
from t6.apps.worker.gateway import GatewayClient
from t6.apps.worker.internal_queue import InternalJobQueue, InternalQueueClient
from t6.concerns.concern import _insert
from t6.integrations.notion.reads import ProjectReader
from t6.persons.person import People
from t6.preview import PreviewTokens
from t6.studios.actions import Actions
from t6.studios.config import card_settings
from t6.studios.entries import LogEntries, Values
from t6.studios.reminder import CrmReminder, read_leads

MONDAY = date(2026, 12, 7)
# Ada and Ben own Leads, Cal is the Post Producer and Olive the default owner.
NAMES = {ADA: 'Ada', BEN: 'Ben', CAL: 'Cal', OWN: 'Olive'}


class QuietCase(MoveCase):
    def setUp(self) -> None:
        super().setUp()
        self.environ = dict(self.ENVIRON)
        self.refusing: set[int] = set()

    def monday(self, week: int = 0, **environ: str) -> list[tuple[int, str]]:
        """Run the 10:00 job of a Monday; the (chat, text) of the messages it sent."""
        return self.run_day(MONDAY + timedelta(weeks=week), **environ)

    def run_day(self, day: date, **environ: str) -> list[tuple[int, str]]:
        self.now = manila(f'{day.isoformat()}T10:00')
        env = {**self.environ, **environ}
        settings = card_settings(env)
        real = self.gateway.send

        def send(method: str, path: str, headers: object, body: bytes) -> tuple[int, dict[str, Any]]:
            if method == 'POST' and json.loads(body).get('to') in self.refusing:
                return 400, {'detail': 'refused'}
            return real(method, path, headers, body)

        transport = unittest.mock.Mock(send=send)
        queue = InternalJobQueue(self.registry, clock=lambda: self.now)
        reminder = CrmReminder(People(self.registry, PreviewTokens('test')), queue, GatewayClient(transport, 'secret'), OWN,
                               lambda: read_leads(self.registry, ProjectReader(self.notion.client(), 'projects').list()), NAMES.get,
                               roles=settings.roles, trial_person=settings.trial_person, cards=settings, clock=lambda: self.now)
        before = len(self.gateway.calls)
        reminder.schedule()
        worker = Worker(InternalQueueClient(queue), 'main', {'crm.reminder': reminder.handle})
        while worker.run_once():  # also the obsolete jobs of the days between
            pass
        return [(call['to'], call['text']) for path, call in self.gateway.calls[before:]]

    @staticmethod
    def names(text: str) -> list[str]:
        return [line[2:].rsplit(', ', 1)[0] for line in text.split('\n') if line.startswith('· ')]

    def shown(self, week: int) -> list[str]:
        (_, text), = self.monday(week)
        return self.names(text)

    def contact(self, project: str, day: date) -> None:
        LogEntries(self.registry).add(Values(project, day, 'call'), actor=ADA, source='api')

    def defer(self, project: str, weeks: int, key: str = 'defer-1', secret: str = 'ada-secret') -> dict[str, Any]:
        with unittest.mock.patch.dict(os.environ, {'T6_CRM_CARDS': '1'}):
            answer = self.call('/v1/lead/defer', {'project': project, 'weeks': weeks, 'idempotency_key': key}, secret)
        self.drain()
        return answer


class SelectionTests(QuietCase):
    def test_thirty_open_leads_give_at_most_five_and_one_button(self) -> None:
        stages = ('Leads', 'Negotiations', 'Proposal Made', 'Onboarding')
        for number in range(30):
            self.lead(f'Show {number:02d}', stages[number % 4], owner=ADA)
        (to, text), = self.monday()
        self.assertEqual(to, 701)
        self.assertEqual(len(self.names(text)), 5)
        self.assertIn('and 25 more', text)
        buttons = self.gateway.calls[-1][1]['buttons']
        self.assertEqual([[button['text'] for button in row] for row in buttons], [['Quiet Leads']])

    def test_every_quiet_lead_is_shown_over_the_following_mondays(self) -> None:
        for number in range(9):
            self.lead(f'Early {number}', 'Leads', owner=ADA)
        for number in range(8):
            self.lead(f'Late {number}', 'Negotiations', owner=ADA)
        seen: set[str] = set()
        for week in range(5):
            names = self.shown(week)
            self.assertEqual(len([n for n in names if n.startswith('Late')]), 3, names)
            self.assertEqual(len(names), 5)
            seen.update(names)
        self.assertEqual(len(seen), 17)

    def test_three_from_the_later_stages_and_two_from_leads(self) -> None:
        for number in range(4):
            self.lead(f'Early {number}', 'Leads', owner=ADA)
            self.lead(f'Late {number}', 'Onboarding', owner=ADA)
        self.assertEqual(sorted(name.split()[0] for name in self.shown(0)), ['Early', 'Early', 'Late', 'Late', 'Late'])

    def test_a_group_that_cannot_fill_its_places_gives_them_to_the_other(self) -> None:
        self.lead('Late', 'Negotiations', owner=ADA)
        for number in range(6):
            self.lead(f'Early {number}', 'Leads', owner=ADA)
        self.assertEqual(len(self.shown(0)), 5)
        for number in range(6):
            self.lead(f'Long {number}', 'Proposal Made', owner=BEN)
        self.lead('Only', 'Leads', owner=BEN)
        ben = dict(self.monday(1))[702]
        self.assertEqual(sorted(name.split()[0] for name in self.names(ben)), ['Long', 'Long', 'Long', 'Long', 'Only'])

    def test_never_shown_comes_first_then_shown_longest_ago(self) -> None:
        for number in range(5):
            self.lead(f'Old {number}', 'Leads', '2026-09-01', ADA)
        self.shown(0)
        for number in range(3):
            self.lead(f'New {number}', 'Leads', '2026-11-01', ADA)
        self.assertEqual(self.shown(1), ['New 0', 'New 1', 'New 2', 'Old 0', 'Old 1'])
        self.assertEqual(self.shown(2), ['Old 2', 'Old 3', 'Old 4', 'Old 0', 'Old 1'])

    def test_a_tie_goes_to_the_later_stage_then_to_the_quietest(self) -> None:
        self.lead('Talk quiet', 'Negotiations', '2026-09-01', ADA)
        self.lead('Talk new', 'Negotiations', '2026-11-01', ADA)
        self.lead('Proposal', 'Proposal Made', '2026-11-01', ADA)
        self.lead('Won', 'Onboarding', '2026-11-01', ADA)
        self.lead('Early new', 'Leads', '2026-10-01', ADA)
        self.lead('Early quiet', 'Leads', '2026-09-01', ADA)
        self.assertEqual(self.shown(0), ['Won', 'Proposal', 'Talk quiet', 'Early quiet', 'Early new'])

    def test_quiet_days_are_28_7_3_and_7(self) -> None:
        for stage, days in (('Leads', 28), ('Negotiations', 7), ('Proposal Made', 3), ('Onboarding', 7)):
            owner = ADA if stage in ('Leads', 'Negotiations') else BEN
            for age in (days - 1, days):
                self.lead(f'{stage} {age}', stage, (MONDAY - timedelta(days=age)).isoformat(), owner)
        sent = dict(self.monday())
        self.assertEqual(sorted(self.names(sent[701]) + self.names(sent[702])),
                         ['Leads 28', 'Negotiations 7', 'Onboarding 7', 'Proposal Made 3'])

    def test_a_refused_message_does_not_count_as_shown(self) -> None:
        for number in range(8):
            self.lead(f'Show {number}', 'Leads', owner=ADA)
        self.lead('Ben show', 'Leads', owner=BEN)
        self.refusing = {701}
        self.assertEqual([to for to, _ in self.monday(0)], [702])  # the others still get theirs
        self.refusing = set()
        self.assertEqual(self.names(dict(self.monday(1))[701]), [f'Show {n}' for n in range(5)])

    def test_no_quiet_leads_no_message_and_no_message_on_other_days(self) -> None:
        self.lead('Fresh', 'Leads', '2026-12-06', ADA)
        self.assertEqual(self.monday(), [])
        self.lead('Old', 'Leads', '2026-09-01', ADA)
        for offset in range(1, 7):
            self.assertEqual(self.run_day(MONDAY + timedelta(days=offset)), [], offset)


class RoutingTests(QuietCase):
    def setUp(self) -> None:
        super().setUp()
        self.lead('Ada Show', owner=ADA)
        self.lead('Ben Show', owner=BEN)
        self.lead('Blank Show')

    def test_each_owner_gets_their_own_and_a_blank_owner_the_default(self) -> None:
        sent = dict(self.monday())
        self.assertEqual({to: self.names(text) for to, text in sent.items()}, {701: ['Ada Show'], 702: ['Ben Show'], 705: ['Blank Show']})

    def test_a_snoozed_owners_leads_go_to_the_post_producer_and_say_whose(self) -> None:
        with self.registry._transaction() as db:
            db.execute("INSERT INTO crm_snooze (person_id, until, set_at) VALUES (?, '2026-12-20', 0)", (ADA,))
        sent = dict(self.monday())
        self.assertNotIn(701, sent)
        self.assertEqual(self.names(sent[703]), ['Ada Show'])
        self.assertIn('Covering for Ada (snoozed until 2026-12-20)', sent[703])

    def test_the_trial_person_gets_one_message_that_says_whose(self) -> None:
        sent = self.monday(T6_CRM_DM_TRIAL_PERSON_ID=CAL)
        self.assertEqual([to for to, _ in sent], [703])
        self.assertEqual(sorted(self.names(sent[0][1])), ['Ada Show', 'Ben Show', 'Blank Show'])
        for name in ('Ada', 'Ben', 'Olive'):
            self.assertIn(f'Trial run, for: {name}', sent[0][1])

    def test_a_live_role_gets_its_own_message_during_the_trial(self) -> None:
        sent = dict(self.monday(T6_CRM_DM_TRIAL_PERSON_ID=CAL, T6_CRM_LIVE_ROLES='lead_owner'))
        self.assertEqual({to: self.names(text) for to, text in sent.items()}, {701: ['Ada Show'], 702: ['Ben Show'], 705: ['Blank Show']})

    def test_with_the_switch_off_the_old_message_goes_out_on_any_day(self) -> None:
        self.environ = {}
        sent = dict(self.run_day(MONDAY + timedelta(days=1)))
        self.assertIn('Cold Leads', sent[701])
        self.assertEqual(self.gateway.calls[-1][1]['buttons'], [])

    def test_leads_of_one_message_stay_tied_on_a_clock_that_runs(self) -> None:
        """They were shown at the same time, so the quietest of them comes first the next time."""
        with unittest.mock.patch.object(self.registry, '_clock', itertools.count(self.now).__next__):
            quiet.accepted(self.registry, 'no-card', 1, ADA, ['one', 'two'])
        leads = [quiet.Candidate('one', CrmStage.LEADS, 30, 'One'), quiet.Candidate('two', CrmStage.LEADS, 90, 'Two')]
        self.assertEqual([lead.name for lead in quiet.choose(leads, quiet.last_shown(self.registry, ADA))], ['Two', 'One'])


class ReviewTests(QuietCase):
    def setUp(self) -> None:
        super().setUp()
        self.first = self.lead('Alpha <Show>', 'Negotiations', '2026-09-01', ADA)
        self.second = self.lead('Beta', 'Leads', '2026-09-01', ADA)
        with self.registry._transaction() as db:
            _insert(db, 'c-1', self.first, None, None, 'Waiting on <client>', '2026-11-01', 1.0, 1.0, 'test', 'Waiting on <client>')

    def open_review(self) -> None:
        self.monday()
        self.assertEqual(self.press('Quiet Leads', ADA), {'outcome': 'shown'})

    def test_the_button_opens_one_lead_with_its_concerns_missing_facts_and_buttons(self) -> None:
        self.open_review()
        self.assertEqual(self.gateway.calls[-1][0], '/notify')  # a card of its own: the message keeps its button
        self.assertEqual(self.card()[0], '<b>Quiet Leads</b>\n\n1 of 2\n<b>Alpha &lt;Show&gt;</b>\nNegotiations, 97 days since last contact\n'
                                         'Concern: Waiting on &lt;client&gt;\nMissing: Studio, client contact')
        self.assertEqual(self.buttons(), ['Call', 'Message', 'Meeting', 'Ask in 2 weeks', 'Ask in 6 weeks', 'Move to Proposal Made', 'Next'])

    def test_a_contact_is_logged_and_the_next_lead_is_there_and_undo_last_takes_it_back(self) -> None:
        self.open_review()
        self.press('Call', ADA)
        self.assertEqual([(e.values.project_id, e.values.kind, e.cancelled) for e in self.entries()], [(self.first, 'call', False)])
        self.assertIn('✓ Alpha &lt;Show&gt;: call logged\n\n2 of 2\n<b>Beta</b>', self.card()[0])
        self.assertIn('Undo last', self.buttons())
        self.press('Undo last', ADA)
        self.assertEqual([e.cancelled for e in self.entries()], [True])
        self.assertIn('1 of 2\n<b>Alpha', self.card()[0])
        self.assertNotIn('✓', self.card()[0])
        self.assertNotIn('Undo last', self.buttons())

    def test_the_same_tap_delivered_again_writes_once(self) -> None:
        self.open_review()
        data = self.card()[1][0]['payload']
        self.press('', ADA, data=data, key='tap-1')
        self.press('', ADA, data=data, key='tap-1')
        self.assertEqual(self.press('', ADA, data=data, key='tap-2'), {'outcome': 'already_handled'})
        self.assertEqual(len(self.entries()), 1)

    def test_of_two_competing_taps_on_one_review_card_version_only_one_saves(self) -> None:
        """The second tap arrives while the first reads the Leads, after both have seen the same version of the card."""
        third = self.lead('Gamma', 'Leads', '2026-09-01', ADA)
        self.open_review()
        self.press('Call', ADA)
        undo, call = (next(b['payload'] for b in self.card()[1] if b['text'] == label) for label in ('Undo last', 'Call'))
        message_id = 1000 + max(i for i, (path, _) in enumerate(self.gateway.calls, 1) if path == '/notify')
        source = self.api.notion_source
        query = source.query_data_source
        answers: list[dict[str, Any]] = []

        def push(data: str) -> dict[str, Any]:
            return self.push({'data': data, 'chat': 701, 'message_id': message_id}, 701)

        def reading(*args: Any, **kwargs: Any) -> Any:
            patched.stop()
            answers.append(push(undo))
            return query(*args, **kwargs)

        patched = unittest.mock.patch.object(source, 'query_data_source', reading)
        patched.start()
        answers.append(push(call))
        self.assertEqual(answers, [{'outcome': 'already_handled'}, {'outcome': 'shown'}])
        self.assertEqual([entry.cancelled for entry in self.entries()], [False, False])
        self.assertIn('3 of 3', self.card()[0])
        self.assertNotIn(third, [entry.values.project_id for entry in self.entries()])

    def test_next_reaches_the_end(self) -> None:
        self.open_review()
        self.press('Next', ADA)
        self.press('Next', ADA)
        self.assertEqual((self.card()[0], self.buttons()), ('<b>Quiet Leads</b>\n\nNothing changed.', []))

    def test_ask_later_is_no_contact_and_keeps_the_stage(self) -> None:
        self.open_review()
        self.press('Ask in 6 weeks', ADA)
        self.assertIn('✓ Alpha &lt;Show&gt;: ask again from Mon 18 Jan', self.card()[0])
        self.assertEqual((self.entries(), self.history(self.first), self.status(self.first)), ([], [], 'opt-neg'))
        self.press('Next', ADA)
        self.assertIn('That was the last one.', self.card()[0])
        self.assertEqual(self.shown(1), ['Beta'])

    def test_undo_of_ask_later_brings_the_lead_back(self) -> None:
        self.open_review()
        self.press('Ask in 2 weeks', ADA)
        self.press('Undo last', ADA)
        self.assertIn('1 of 2\n<b>Alpha', self.card()[0])
        self.assertEqual(sorted(self.shown(1)), ['Alpha &lt;Show&gt;', 'Beta'])

    def test_the_move_to_the_next_stage_and_its_undo(self) -> None:
        self.open_review()
        self.press('Move to Proposal Made', ADA)
        self.drain()
        self.assertEqual(self.status(self.first), 'opt-prop')
        self.assertIn('✓ Alpha &lt;Show&gt;: moved to Proposal Made', self.card()[0])
        self.press('Undo last', ADA)
        self.drain()
        self.assertEqual(self.status(self.first), 'opt-neg')
        self.assertIn('1 of 2\n<b>Alpha', self.card()[0])

    def test_a_move_from_the_review_card_adds_the_bills_as_any_move_does(self) -> None:
        with unittest.mock.patch.dict(os.environ, {'T6_CRM_BILL_PAYMENT_DAYS': '9'}):
            self.environ['T6_CRM_BILL_PAYMENT_DAYS'] = '9'
            self.start(self.environ)
            self.notion_edit(self.first, 'Proposal Made')
            self.open_review()
            self.press('Move to Onboarding', ADA)
        with self.registry._transaction() as db:
            kinds = db.execute('SELECT kind FROM crm_bill_versions WHERE project_id = ? ORDER BY kind', (self.first,)).fetchall()
        self.assertEqual([kind for (kind,) in kinds], ['down_payment', 'final_delivery', 'picture_lock'])

    def test_a_move_replaced_in_notion_is_said_on_the_card_and_it_goes_on(self) -> None:
        self.open_review()
        with unittest.mock.patch.object(self.worker, 'run_once', lambda: False):
            self.press('Move to', ADA)
        self.notion_edit(self.first, 'Onboarding', deliver=False)
        self.drain()
        self.assertEqual(self.status(self.first), 'opt-onb')
        self.assertIn('2 of 2\n<b>Beta</b>', self.card()[0])
        self.assertIn('Replaced: the Status was changed in Notion', self.card()[0])
        self.assertNotIn('Undo last', self.buttons())
        self.press('Next', ADA)
        self.assertIn('✓ Alpha &lt;Show&gt;: move replaced', self.card()[0])

    def payload_of(self, label: str) -> str:
        """The payload of a button of the review card as t6 has it, also before the worker has delivered it."""
        with self.registry._transaction() as db:
            (buttons,) = db.execute('SELECT buttons FROM crm_cards ORDER BY rowid DESC LIMIT 1').fetchone()
        return str(next(b['payload'] for row in json.loads(buttons) for b in row if b['text'] == label))

    def move_then_answer_while_notion_replaces_it(self, button: str) -> dict[str, Any]:
        """The move of the first Lead is still to be written; Notion's change is reported while `button` is saving."""
        self.lead('Gamma', 'Leads', '2026-09-01', ADA)
        self.open_review()
        with unittest.mock.patch.object(self.worker, 'run_once', lambda: False):
            self.press('Move to', ADA)
        self.notion_edit(self.first, 'Onboarding', deliver=False)
        source = self.api.notion_source
        query = source.query_data_source

        def reading(*args: Any, **kwargs: Any) -> Any:
            patched.stop()
            self.drain()
            return query(*args, **kwargs)

        patched = unittest.mock.patch.object(source, 'query_data_source', reading)
        patched.start()
        answer = self.press('', ADA, data=self.payload_of(button))
        self.drain()
        self.assertEqual(self.status(self.first), 'opt-onb')
        return answer

    def test_a_move_replaced_while_the_next_answer_saves_leaves_that_answer_its_undo(self) -> None:
        self.assertEqual(self.move_then_answer_while_notion_replaces_it('Call'), {'outcome': 'shown'})
        self.assertIn('3 of 3', self.card()[0])
        self.assertIn('Replaced: the Status was changed in Notion', self.card()[0])
        self.assertIn('Undo last', self.buttons())
        self.press('Undo last', ADA)
        self.assertEqual([entry.cancelled for entry in self.entries()], [True])
        self.press('Next', ADA)
        self.press('Next', ADA)
        self.assertIn('✓ Alpha &lt;Show&gt;: move replaced', self.card()[0])

    def test_a_move_replaced_while_next_saves_takes_its_undo_away(self) -> None:
        self.assertEqual(self.move_then_answer_while_notion_replaces_it('Next'), {'outcome': 'shown'})
        self.assertIn('3 of 3', self.card()[0])
        self.assertIn('Replaced: the Status was changed in Notion', self.card()[0])
        self.assertNotIn('Undo last', self.buttons())

    def test_a_tap_on_a_card_replaced_since_it_was_read_saves_nothing(self) -> None:
        """Notion's change is reported after the tap read the card and before it keeps that version."""
        self.open_review()
        with unittest.mock.patch.object(self.worker, 'run_once', lambda: False):
            self.press('Move to', ADA)
        self.notion_edit(self.first, 'Onboarding', deliver=False)
        reserve, call = CrmCards.reserve, self.payload_of('Call')

        def late(cards: CrmCards, *args: Any) -> bool:
            self.drain()
            return reserve(cards, *args)

        with unittest.mock.patch.object(CrmCards, 'reserve', late):
            self.assertEqual(self.press('', ADA, data=call), {'outcome': 'already_handled'})
        self.assertEqual(self.entries(), [])
        self.assertEqual(self.press('Call', ADA), {'outcome': 'shown'})
        self.assertEqual(len(self.entries()), 1)

    def test_a_replaced_move_is_still_said_when_a_tap_redraws_the_card_first(self) -> None:
        self.open_review()
        with unittest.mock.patch.object(self.worker, 'run_once', lambda: False):
            self.press('Move to', ADA)
        self.notion_edit(self.first, 'Onboarding', deliver=False)
        replaced, data = CrmCards.replaced, self.payload_of('Next')

        def late(cards: CrmCards, *args: Any) -> int | None:
            patched.stop()
            self.press('', ADA, data=data)
            return replaced(cards, *args)

        patched = unittest.mock.patch.object(CrmCards, 'replaced', late)
        patched.start()
        self.drain()
        self.assertIn('That was the last one.', self.card()[0])
        self.assertIn('Replaced: the Status was changed in Notion', self.card()[0])
        self.assertNotIn('Undo last', self.buttons())

    def test_a_start_delivered_again_before_the_card_is_drawn_keeps_its_undo(self) -> None:
        """The same tap arrives again after the move to In-Progress is saved, when the Project is no longer an open Lead."""
        third = self.lead('Gamma', 'Onboarding', '2026-09-01', ADA)
        self.open_review()
        data = self.payload_of('Move to In-Progress')
        draw = crm_cards._show_review
        again: list[dict[str, Any]] = []

        def late(*args: Any) -> Response:
            patched.stop()
            again.append(self.press('', ADA, data=data))
            return draw(*args)

        patched = unittest.mock.patch.object(crm_cards, '_show_review', late)
        patched.start()
        self.assertEqual(self.press('', ADA, data=data), {'outcome': 'already_handled'})
        self.assertEqual(again, [{'outcome': 'shown'}])
        self.assertIn('✓ Gamma: moved to In-Progress\n\n2 of 3', self.card()[0])
        self.press('Undo last', ADA)
        self.drain()
        self.assertEqual(self.status(third), 'opt-onb')

    def test_a_tap_by_somebody_else_or_with_the_switch_off_changes_nothing(self) -> None:
        self.open_review()
        data = self.card()[1][0]['payload']
        self.assertEqual(self.press('', BEN, data=data), {'outcome': 'rejected'})
        self.start({})
        self.assertEqual(self.press('', ADA, data=data), {'outcome': 'ignored'})
        self.assertEqual(self.entries(), [])

    def test_the_covering_post_producer_goes_through_the_leads_and_sees_whose(self) -> None:
        with self.registry._transaction() as db:
            db.execute("INSERT INTO crm_snooze (person_id, until, set_at) VALUES (?, '2026-12-20', 0)", (ADA,))
        self.monday()
        self.press('Quiet Leads', CAL)
        self.assertIn('Covering for Ada (snoozed until 2026-12-20)', self.card()[0])
        self.assertEqual(self.press('Meeting', CAL), {'outcome': 'shown'})
        self.assertEqual(len(self.entries()), 1)


class DeferTests(QuietCase):
    def setUp(self) -> None:
        super().setUp()
        self.project_id = self.lead('Slow', 'Leads', '2026-09-01', ADA)
        self.lead('Talks', 'Negotiations', '2026-09-01', BEN)

    def ada(self, day: date) -> list[str]:
        """The Leads Ada's message names on `day`."""
        return self.names(dict(self.run_day(day)).get(701, ''))

    def test_a_deferred_lead_is_away_until_its_day(self) -> None:
        answer = self.defer(self.project_id, 2)
        self.assertEqual((answer['outcome'], answer['result']['until']), ('done', '2026-12-15'))
        self.assertEqual(self.ada(MONDAY), [])
        self.assertEqual(self.ada(date(2026, 12, 14)), [])
        self.assertEqual(self.ada(date(2026, 12, 21)), ['Slow'])

    def test_a_contact_ends_the_deferral_and_the_lead_is_quiet_after_its_normal_days(self) -> None:
        self.defer(self.project_id, 6)  # until 2027-01-12
        self.contact(self.project_id, date(2026, 12, 2))
        self.assertEqual(self.ada(date(2026, 12, 28)), [])  # 26 days
        self.assertEqual(self.ada(date(2027, 1, 4)), ['Slow'])

    def test_a_contact_taken_back_does_not_end_it(self) -> None:
        self.defer(self.project_id, 2)
        logged = Actions(self.registry).log(Values(self.project_id, date(2026, 12, 1), 'call'), actor=ADA, source='api', key='k')
        self.assertEqual(self.undo_verb(logged.action_id)['outcome'], 'done')
        self.assertEqual(self.ada(date(2026, 12, 7)), [])

    def test_a_move_from_t6_or_notion_ends_the_deferral(self) -> None:
        other = self.lead('Other', 'Leads', '2026-09-01', ADA)
        self.defer(self.project_id, 6, key='a')
        self.defer(other, 6, key='b')
        self.move(self.project_id, 'Proposal Made')
        self.notion_edit(other, 'Proposal Made')
        self.assertEqual(self.ada(MONDAY), ['Other', 'Slow'])

    def test_a_retry_changes_nothing_and_a_key_is_used_for_one_request(self) -> None:
        first = self.defer(self.project_id, 2)
        self.assertEqual(self.defer(self.project_id, 2), first)
        self.assertEqual(self.defer(self.project_id, 6)['rule'], 'idempotency_key')
        self.assertEqual(self.defer(self.project_id, 3, key='other')['rule'], 'weeks')

    def test_lead_undo_ends_a_deferral_unless_a_newer_one_was_made(self) -> None:
        first = self.defer(self.project_id, 2, key='a')['result']['action']
        second = self.defer(self.project_id, 6, key='b')['result']['action']
        self.assertEqual(self.undo_verb(first, key='u1')['rule'], 'changed')
        self.assertEqual(self.undo_verb(second, key='u2')['outcome'], 'done')
        self.assertEqual(self.ada(date(2026, 12, 21)), ['Slow'])  # the first still counted until 12-15
        self.assertEqual(self.undo_verb(first, key='u3')['outcome'], 'done')

    def test_a_project_that_is_no_lead_and_the_switch_off_are_refused(self) -> None:
        running = self.lead('Running', 'Standby')
        self.assertEqual(self.defer(running, 2)['rule'], 'not_a_lead')
        with unittest.mock.patch.dict(os.environ, {'T6_CRM_CARDS': ''}):
            answer = self.call('/v1/lead/defer', {'project': self.project_id, 'weeks': 2, 'idempotency_key': 'z'}, 'ada-secret')
        self.assertEqual((answer['outcome'], answer['rule']), ('refused', 'crm_cards_off'))
