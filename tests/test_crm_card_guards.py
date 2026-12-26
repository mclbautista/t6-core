"""The checks that protect a CRM card and its typed answers (#1002), over `POST /tap` and the worker job."""
import json
import unittest
import uuid
from typing import Any
from unittest.mock import patch

from crm_helper import ADA, BEN
from test_crm_cards import CAL, OWN, TELEGRAM, Gateway
from test_crm_log_contact import SECRET, LogCase
from t6.apps.server import Request
from t6.apps.server.queue import MAIN_QUEUE
from t6.integrations.notion.testing import relation, title

GONE = 'This is no longer an open Lead.'
GONE_OWN = 'This is no longer one of your open Leads.'


class GuardCase(LogCase):
    def raw(self, body: dict[str, Any], telegram: int, key: str | None) -> dict[str, Any]:
        """A push whose idempotency key is missing (None) or empty, which `push` always fills in."""
        headers = {'Authorization': 'Bearer gateway-secret', 'X-Telegram-User-Id': str(telegram)}
        extra = {} if key is None else {'idempotency_key': key}
        answer = self.api(Request('POST', '/tap', headers, json.dumps({'from': {'id': telegram}, **body, **extra}).encode()))
        self.assertEqual(answer.status, 200, answer.body)
        while self.worker.run_once():
            pass
        return dict(answer.body)

    def payload(self, label: str) -> str:
        return str(next(b['payload'] for b in self.card()[1] if b['text'].startswith(label)))

    def forged(self, choice: str) -> str:
        """A payload with the newest card's token and version, and a choice of the caller's own."""
        prefix, _, version = self.card()[1][0]['payload'].partition('.')[0].rpartition(':')
        return f'{prefix}:{version}.{choice}'

    def message_id(self) -> int:
        return 1000 + self.cards_sent()[-1]

    def snapshot(self) -> tuple[Any, ...]:
        """The cards, the log and what Telegram was told."""
        with self.registry._transaction() as db:
            cards = db.execute('SELECT * FROM crm_cards ORDER BY token').fetchall()
            actions = db.execute('SELECT * FROM crm_actions ORDER BY id').fetchall()
        return cards, actions, self.entries(), list(self.gateway.calls)

    def refusals(self) -> list[tuple[str, dict[str, Any]]]:
        with self.registry._transaction() as db:
            rows = db.execute("SELECT project_id, after FROM audit WHERE action = 'tap_rejected' ORDER BY id").fetchall()
        return [(str(who), json.loads(after)) for who, after in rows]

    def assert_refused_tap(self, data: str, telegram: int, *, chat: int | None = None, message_id: int | None = None) -> None:
        before = self.snapshot()
        body = {'data': data, 'chat': telegram if chat is None else chat, 'message_id': self.message_id() if message_id is None else message_id}
        self.assertEqual(self.push(body, telegram), {'outcome': 'rejected'}, data)
        self.assertEqual(self.snapshot(), before, data)

    def set_telegram(self, person: str, telegram: int) -> None:
        with self.registry._transaction() as db:
            db.execute('UPDATE persons SET telegram_id = ? WHERE id = ?', (telegram, person))

    def leave_staff(self, person: str) -> None:
        with self.registry._transaction() as db:
            db.execute("UPDATE persons SET kind = 'freelancer' WHERE id = ?", (person,))

    def stage(self, project: str, value: str) -> None:
        """A newer CRM stage for a Project, whatever its Notion Status says."""
        with self.registry._transaction() as db:
            db.execute("INSERT INTO project_stage_history (project_id, at, actor, field, from_value, to_value, event) "
                       "VALUES (?, ?, 'setup', 'Status', NULL, ?, ?)", (project, self.now, value, uuid.uuid4().hex))

    def reply_body(self, text: object, telegram: int, chat: int | None = None, ref: int | None = None) -> dict[str, Any]:
        return {'kind': 'reply', 'text': text, 'chat': telegram if chat is None else chat, 'message_id': 9, 'update_id': 2,
                'reply_to_message_ref': self.cards_sent()[-1] if ref is None else ref}

    def assert_refused_answer(self, body: dict[str, Any], telegram: int) -> None:
        before = self.snapshot()
        self.assertEqual(self.push(body, telegram), {'outcome': 'rejected'})
        self.assertEqual(self.snapshot(), before)
        self.assertNotIn(SECRET, self.stored())


class TapTests(GuardCase):
    def setUp(self) -> None:
        super().setUp()
        self.lead('Night Ferry', owner=ADA)
        self.command('log', ADA, 'night')
        self.data = self.payload('Call')

    def test_a_tap_by_the_person_now_holding_the_chats_telegram_id_is_refused(self) -> None:
        self.set_telegram(ADA, 799)
        self.set_telegram(BEN, TELEGRAM[ADA])
        self.assert_refused_tap(self.data, TELEGRAM[ADA])

    def test_a_tap_from_the_persons_new_account_is_refused(self) -> None:
        self.set_telegram(ADA, 799)
        self.assert_refused_tap(self.data, 799, chat=TELEGRAM[ADA])

    def test_a_tap_from_another_chat_is_refused(self) -> None:
        self.assert_refused_tap(self.data, TELEGRAM[ADA], chat=-100)

    def test_a_tap_with_another_message_id_is_refused(self) -> None:
        self.assert_refused_tap(self.data, TELEGRAM[ADA], message_id=self.message_id() + 1)

    def test_a_tap_with_no_key_is_refused(self) -> None:
        before = self.snapshot()
        body = {'data': self.data, 'chat': TELEGRAM[ADA], 'message_id': self.message_id()}
        for key in (None, ''):
            self.assertEqual(self.raw(body, TELEGRAM[ADA], key), {'outcome': 'rejected'})
        self.assertEqual(self.snapshot(), before)

    def test_a_tap_after_the_person_lost_access_is_refused(self) -> None:
        self.command('leads', ADA, 'night')
        self.start({**self.ENVIRON, 'T6_CRM_DM_TRIAL_PERSON_ID': OWN})
        self.assert_refused_tap(self.payload('Log contact'), TELEGRAM[ADA])

    def test_undo_on_a_card_with_no_action_is_refused(self) -> None:
        self.assert_refused_tap(self.forged('u'), TELEGRAM[ADA])

    def test_a_log_choice_by_a_person_who_is_no_longer_staff_is_refused(self) -> None:
        self.leave_staff(ADA)
        self.assert_refused_tap(self.data, TELEGRAM[ADA])

    def test_undo_by_a_person_who_is_no_longer_staff_is_refused(self) -> None:
        self.press('Call', ADA)
        self.leave_staff(ADA)
        self.assert_refused_tap(self.payload('Undo'), TELEGRAM[ADA])
        self.assertFalse(self.entries()[0].cancelled)

    def test_a_log_choice_on_a_card_not_showing_the_log_choices_is_refused(self) -> None:
        self.command('leads', ADA, 'night')
        for choice in ('kc', 'km', 'kt', 'kq'):
            self.assert_refused_tap(self.forged(choice), TELEGRAM[ADA])


class BrokenPayloadTests(GuardCase):
    def setUp(self) -> None:
        super().setUp()
        for number in range(2):
            self.lead(f'Night {number}', owner=ADA)

    def refused(self, *choices: str) -> None:
        for choice in choices:
            self.assert_refused_tap(self.forged(choice), TELEGRAM[ADA])

    def test_a_payload_that_cannot_be_read_is_refused(self) -> None:
        self.command('leads', ADA)
        prefix = self.card()[1][0]['payload'].rsplit(':', 1)[0]
        for data in ('crm:', prefix, f'{prefix}:1', f'{prefix}:1.', f'{prefix}:one.m', f'{prefix}:.m', f'{prefix}:-1.m', 'crm::1.m', 'crm:nothing:1.m'):
            self.assert_refused_tap(data, TELEGRAM[ADA])

    def test_a_stage_out_of_range_or_not_a_number_is_refused(self) -> None:
        self.command('leads', ADA)
        self.refused('l4.0', 'l99.0', 'lx.0', 'l0.x', 'l0.-1', 'l0', 'l.0', 'z', 'o0', 'ox')

    def test_a_lead_number_out_of_range_or_not_a_number_is_refused(self) -> None:
        self.command('leads', ADA, 'night')
        self.refused('o2', 'o99', 'o-1', 'ox', 'o')

    def assert_only_offered(self) -> None:
        """Every choice that some view has, and the newest card does not offer, is refused."""
        offered = {button['payload'].partition('.')[2] for button in self.card()[1]}
        self.refused(*(choice for choice in ('m', 'l0.0', 'g', 'c', 'o0', 'o1', 'kc', 'kq', 'u') if choice not in offered))

    def test_a_choice_of_another_view_is_refused(self) -> None:
        self.command('leads', ADA)  # the stage menu
        self.assert_only_offered()
        self.press('Leads', ADA)  # a list
        self.assert_only_offered()
        self.press('Night 0', ADA)  # a card opened from a list
        self.assert_only_offered()
        self.command('leads', ADA, 'night')  # a list of matches
        self.assert_only_offered()
        self.press('Night 0', ADA)  # a card found by name
        self.assert_only_offered()
        self.press('Log contact', ADA)  # the log choices
        self.assert_only_offered()
        self.press('Call', ADA)  # a saved entry
        self.assert_only_offered()
        payload = self.payload('Undo')
        self.press('Undo', ADA)  # an undone entry, with no buttons left
        token, version = payload.split(':')[1], int(payload.split(':')[2].partition('.')[0]) + 1
        for choice in ('m', 'l0.0'):
            self.assert_refused_tap(f'crm:{token}:{version}.{choice}', TELEGRAM[ADA])


class CommandTests(GuardCase):
    def setUp(self) -> None:
        super().setUp()
        self.lead('Night Ferry', owner=ADA)

    def test_a_command_with_no_key_is_ignored(self) -> None:
        self.command('log', ADA)
        before = self.snapshot()
        for key in (None, ''):
            body = {'kind': 'command', 'command': 'leads', 'args': '', 'chat': TELEGRAM[ADA], 'message_id': 5, 'update_id': 1}
            self.assertEqual(self.raw(body, TELEGRAM[ADA], key), {'outcome': 'rejected'})
        self.assertEqual((self.snapshot(), self.replies), (before, []))
        self.assertEqual(self.type('night', ADA), {'outcome': 'shown'})

    def test_a_command_from_another_chat_leaves_the_question_open(self) -> None:
        self.command('log', ADA)
        self.push({'kind': 'command', 'command': 'leads', 'args': '', 'chat': -100, 'message_id': 5, 'update_id': 1}, TELEGRAM[ADA])
        self.assertEqual(self.type('night', ADA), {'outcome': 'shown'})

    def test_the_same_command_delivered_twice_leaves_the_question_open(self) -> None:
        self.command('log', ADA, key='cmd-1')
        self.command('log', ADA, key='cmd-1')
        self.assertEqual(self.type('night', ADA), {'outcome': 'shown'})


class AnswerTests(GuardCase):
    def setUp(self) -> None:
        super().setUp()
        self.lead('Night Ferry', owner=ADA)

    def ask_name(self) -> None:
        self.command('log', ADA)

    def ask_note(self) -> None:
        self.logged()

    def test_an_answer_by_the_person_now_holding_the_chats_telegram_id_is_refused(self) -> None:
        self.lead('Glass House', owner=BEN)  # Ben may use the commands; the card is still not his
        self.ask_note()
        self.set_telegram(ADA, 799)
        self.set_telegram(BEN, TELEGRAM[ADA])
        self.assert_refused_answer(self.reply_body(SECRET, TELEGRAM[ADA]), TELEGRAM[ADA])

    def test_an_answer_from_another_chat_is_refused(self) -> None:
        for ask in (self.ask_name, self.ask_note):
            ask()
            self.assert_refused_answer(self.reply_body(SECRET, TELEGRAM[ADA], chat=-100), TELEGRAM[ADA])

    def test_an_answer_with_no_key_is_refused(self) -> None:
        for ask in (self.ask_name, self.ask_note):
            ask()
            before = self.snapshot()
            for key in (None, ''):
                self.assertEqual(self.raw(self.reply_body(SECRET, TELEGRAM[ADA]), TELEGRAM[ADA], key), {'outcome': 'rejected'})
            self.assertEqual(self.snapshot(), before)
            self.assertNotIn(SECRET, self.stored())
        self.assertEqual(self.refusals(), [(ADA, {'reason': 'no_question'})] * 4)

    def test_an_answer_with_no_text_is_refused_and_the_question_stays_open(self) -> None:
        self.ask_note()
        for text in ('', '  \n ', None, 7):
            self.assert_refused_answer(self.reply_body(text, TELEGRAM[ADA]), TELEGRAM[ADA])
        self.assertEqual(self.type('a note', ADA), {'outcome': 'saved'})

    def test_an_answer_by_a_person_who_is_no_longer_staff_is_refused(self) -> None:
        self.ask_name()
        name_ref = self.cards_sent()[-1]
        self.leave_staff(ADA)
        self.assert_refused_answer(self.reply_body(SECRET, TELEGRAM[ADA], ref=name_ref), TELEGRAM[ADA])

    def test_a_note_by_a_person_who_is_no_longer_staff_is_refused(self) -> None:
        self.ask_note()
        self.leave_staff(ADA)
        self.assert_refused_answer(self.reply_body(SECRET, TELEGRAM[ADA]), TELEGRAM[ADA])

    def test_a_name_typed_after_the_person_lost_access_is_refused(self) -> None:
        self.ask_name()
        self.start({**self.ENVIRON, 'T6_CRM_DM_TRIAL_PERSON_ID': OWN})
        self.assert_refused_answer(self.reply_body(SECRET, TELEGRAM[ADA]), TELEGRAM[ADA])

    def test_a_note_typed_after_the_person_lost_access_is_refused(self) -> None:
        self.ask_note()
        self.start({**self.ENVIRON, 'T6_CRM_DM_TRIAL_PERSON_ID': OWN})
        self.assert_refused_answer(self.reply_body(SECRET, TELEGRAM[ADA]), TELEGRAM[ADA])

    def test_an_answered_name_closes_its_question(self) -> None:
        self.ask_name()
        ref = self.cards_sent()[-1]
        self.assertEqual(self.type('night', ADA), {'outcome': 'shown'})
        self.assert_refused_answer(self.reply_body(SECRET, TELEGRAM[ADA], ref=ref), TELEGRAM[ADA])

    def test_a_saved_note_closes_its_question(self) -> None:
        self.ask_note()
        self.type('first note', ADA)
        self.assert_refused_answer(self.reply_body(SECRET, TELEGRAM[ADA]), TELEGRAM[ADA])

    def test_a_note_for_an_entry_changed_elsewhere_is_not_saved(self) -> None:
        self.ask_note()
        self.done('update', {'entry': self.entries()[0].entry_id, 'revision': 1, 'note': 'changed elsewhere'}, 'ben-secret')
        self.assertEqual(self.type(SECRET, ADA), {'outcome': 'saved'})
        self.assertIn('This entry changed after you logged it, so I did not add the note.', self.card()[0])
        self.assertNotIn(SECRET, self.stored())

    def test_the_same_typed_name_twice_gives_one_card_and_a_repeat_from_another_chat_gives_nothing(self) -> None:
        self.ask_name()
        ref = self.cards_sent()[-1]
        for _ in range(2):
            self.assertEqual(self.type('night', ADA, ref=ref, key='reply-1'), {'outcome': 'shown'})
        self.assertEqual(len(self.cards_sent()), 2)
        before = self.snapshot()
        self.assertEqual(self.push(self.reply_body('night', TELEGRAM[ADA], chat=-100, ref=ref), TELEGRAM[ADA], 'reply-1'), {'outcome': 'rejected'})
        self.assertEqual(self.type('night', BEN, ref=ref, key='reply-1'), {'outcome': 'rejected'})
        self.assertEqual(self.snapshot(), before)


class AuditTests(GuardCase):
    def test_a_refused_tap_and_answer_leave_an_audit_row_without_the_typed_text(self) -> None:
        self.lead('Night Ferry', owner=ADA)
        self.command('log', ADA)
        data = self.payload('Night')
        self.assert_refused_tap(data, TELEGRAM[CAL])
        self.assert_refused_tap(data, 999)
        self.assert_refused_answer(self.reply_body(SECRET, TELEGRAM[BEN]), TELEGRAM[BEN])
        tap = {'reason': 'not_allowed', 'data': data}
        self.assertEqual(self.refusals(), [(CAL, tap), ('telegram:999', tap), (BEN, {'reason': 'no_question'})])


class RaceTests(GuardCase):
    """A second tap arrives while the first is reading the Leads, after both have seen the same version of the card."""

    def setUp(self) -> None:
        super().setUp()
        self.lead('Night Ferry', owner=ADA)

    def race(self, first: str, second: str) -> list[dict[str, Any]]:
        source = self.api.notion_source
        query = source.query_data_source
        answers: list[dict[str, Any]] = []
        message_id = self.message_id()

        def push(data: str) -> dict[str, Any]:
            return self.push({'data': data, 'chat': TELEGRAM[ADA], 'message_id': message_id}, TELEGRAM[ADA])

        def reading(*args: Any, **kwargs: Any) -> Any:
            patched.stop()
            answers.append(push(second))
            return query(*args, **kwargs)

        patched = patch.object(source, 'query_data_source', reading)
        patched.start()
        answers.insert(0, push(first))
        return answers

    def test_of_two_taps_on_one_version_only_one_counts(self) -> None:
        self.command('leads', ADA, 'night')
        data = self.payload('Log contact')
        sent = len(self.gateway.calls)
        self.assertEqual(self.race(data, data), [{'outcome': 'already_handled'}, {'outcome': 'shown'}])
        self.assertEqual(len(self.gateway.calls), sent + 1)

    def test_of_two_different_log_choices_at_once_only_one_is_saved(self) -> None:
        self.command('log', ADA, 'night')
        self.assertEqual(self.race(self.payload('Call'), self.payload('Message')), [{'outcome': 'already_handled'}, {'outcome': 'shown'}])
        self.assertEqual([entry.values.kind for entry in self.entries()], ['message'])


class ListTests(GuardCase):
    def test_a_page_past_the_end_shows_the_last_page(self) -> None:
        projects = [self.lead(f'Show {number:02}', owner=ADA) for number in range(12)]
        self.command('leads', ADA)
        self.press('Leads', ADA)
        self.press('Next', ADA)
        for project in projects[7:]:
            self.stage(project, 'Lost')
        self.press('Next', ADA)  # the third page, which is gone
        self.assertIn('6 to 7 of 7', self.card()[0])
        self.assertEqual(self.listed(), ['Show 05', 'Show 06'])

    def test_a_stage_that_emptied_meanwhile_shows_the_stage_list(self) -> None:
        moved = self.lead('Moving', 'Negotiations', owner=ADA)
        self.lead('Staying', owner=ADA)
        self.command('leads', ADA)
        self.stage(moved, 'Lost')
        self.press('Negotiations', ADA)
        self.assertIn('Open Leads: 1', self.card()[0])
        self.assertEqual(self.buttons(), ['Leads (1)'])

    def test_a_lead_that_closed_while_its_card_was_open_saves_nothing(self) -> None:
        project = self.lead('Night Ferry', owner=ADA)
        self.lead('Staying', owner=ADA)
        self.command('leads', ADA, 'night')
        self.stage(project, 'Lost')
        self.press('Log contact', ADA)
        self.assertEqual(self.card()[0], GONE)
        self.assertEqual(self.entries(), [])

    def test_a_lead_that_closed_while_opened_from_a_list_says_so(self) -> None:
        project = self.lead('Night Ferry', owner=ADA)
        self.lead('Staying', owner=ADA)
        self.command('leads', ADA)
        self.press('Leads', ADA)
        self.stage(project, 'Lost')
        self.press('Night Ferry', ADA)
        self.assertEqual(self.card()[0], GONE_OWN)
        self.assertEqual(self.buttons(), ['Back'])

    def test_a_lead_that_closed_while_its_log_choices_were_open_saves_nothing(self) -> None:
        project = self.lead('Night Ferry', owner=ADA)
        self.lead('Staying', owner=ADA)
        for label in ('Back', 'Call', 'Quote sent'):
            self.stage(project, 'Leads')
            self.command('log', ADA, 'night')
            self.stage(project, 'Lost')
            self.press(label, ADA)
            self.assertEqual(self.card()[0], GONE, label)
            self.assertEqual(self.entries(), [])

    def test_a_project_with_no_status_malayo_pa_or_lost_is_not_listed(self) -> None:
        for number, status in enumerate(('', 'Malayo Pa', 'Lost')):
            self.stage(self.lead(f'Hidden {number}', status, owner=ADA), 'Leads')
        self.stage(self.lead('Hidden by stage', owner=ADA), 'Lost')
        self.lead('Shown', owner=ADA)
        self.command('leads', ADA)
        self.assertIn('Open Leads: 1', self.card()[0])
        self.press('Leads', ADA)
        self.assertEqual(self.listed(), ['Shown'])
        self.command('leads', ADA, 'hidden')
        self.assertIn('No open Lead has that in its name.', self.card()[0])

    def test_names_are_escaped_in_lists_cards_and_confirmations(self) -> None:
        studio = self.notion.add_page('studios', {'Name': title('A<&>Studio')})['id']
        client = self.notion.add_page('contacts', {'Name': title('C<&>Client')})['id']
        self.notion.update_page(self.contacts[ADA], {'Name': title('O<&>Owner')})
        more: dict[str, Any] = {'Studio': relation(studio), 'Line Producer': relation(client)}
        self.lead('A<&>B', owner=ADA, **more)
        name = 'A&lt;&amp;&gt;B'
        self.command('leads', ADA)
        self.press('Leads', ADA)
        self.assertIn(f'· {name}, ', self.card()[0])
        self.press('A<', ADA)
        self.assertIn(f'<b>{name}</b>', self.card()[0])
        for escaped in ('O&lt;&amp;&gt;Owner', 'A&lt;&amp;&gt;Studio', 'C&lt;&amp;&gt;Client'):
            self.assertIn(escaped, self.card()[0])
        self.press('Log contact', ADA)
        self.assertIn(f'<b>Log contact: {name}</b>', self.card()[0])
        self.press('Call', ADA)
        self.assertIn(f'Logged: call with <b>{name}</b>', self.card()[0])
        self.command('log', ADA, 'a<')
        self.press('Quote sent', ADA)
        self.assertIn(f'quote sent for <b>{name}</b>', self.card()[0])

    def test_a_very_long_name_is_cut_on_its_button(self) -> None:
        long = 'Night ' + 'x' * 100
        self.lead(long, owner=ADA)
        self.lead('Night Ferry', owner=ADA)
        self.command('leads', ADA, 'night')
        self.assertIn(long[:60], self.buttons())


class SlowGateway(Gateway):
    """A gateway that sends one message per idempotency key and reports it queued until `sent`."""

    def __init__(self) -> None:
        super().__init__()
        self.sent = False
        self.keys: dict[str, int] = {}
        self.shown: dict[int, str] = {}

    def send(self, method: str, path: str, headers: object, body: bytes) -> tuple[int, dict[str, Any]]:
        if method == 'GET':
            status, answer = super().send(method, path, headers, body)
            return status, answer if self.sent else {'state': 'queued'}
        payload = json.loads(body)
        key = payload['idempotency_key']
        if key in self.keys:
            return 202, {'message_ref': self.keys[key]}
        status, answer = super().send(method, path, headers, body)
        self.keys[key] = answer['message_ref']
        self.shown[answer['message_ref']] = payload['text']
        return status, answer


class WorkerTests(GuardCase):
    def setUp(self) -> None:
        super().setUp()
        self.lead('Night Ferry', owner=ADA)

    def deliver(self, token: str, key: str) -> Any:
        """Run one `crm.deliver` job and give back its record."""
        job = self.jobs.submit(MAIN_QUEUE, 'crm.deliver', key, {'token': token})
        while self.worker.run_once():
            pass
        return self.jobs.get(job.job_id)

    def token(self) -> str:
        return str(self.snapshot()[0][0][0])

    def test_with_the_switch_off_the_worker_sends_nothing(self) -> None:
        self.command('leads', ADA, 'night')
        calls = list(self.gateway.calls)
        self.start({})
        record = self.deliver(self.token(), 'late')
        self.assertEqual((record.state, record.result['value']), ('done', {'skipped': 'CRM cards are off'}))
        self.assertEqual(self.gateway.calls, calls)

    def test_a_missing_card_is_skipped(self) -> None:
        record = self.deliver('nothing', 'missing')
        self.assertEqual((record.state, record.result['value']), ('done', {'skipped': 'no such card'}))
        self.assertEqual(self.gateway.calls, [])

    def slow(self) -> SlowGateway:
        self.gateway = SlowGateway()
        self.start(self.ENVIRON)
        self.command('leads', ADA, 'night')
        return self.gateway

    def test_a_card_whose_message_is_not_sent_yet_is_tried_again(self) -> None:
        gateway = self.slow()
        (job,) = self.jobs.find('crm.deliver')
        self.assertEqual((job.state, job.attempts), ('queued', 1))
        gateway.sent = True
        with self.registry._transaction() as db:
            db.execute('UPDATE internal_jobs SET run_at = 0 WHERE id = ?', (job.job_id,))
        while self.worker.run_once():
            pass
        (job,) = self.jobs.find('crm.deliver')
        self.assertEqual((job.state, job.attempts), ('done', 2))
        with self.registry._transaction() as db:
            self.assertEqual(db.execute('SELECT message_ref, message_id FROM crm_cards').fetchone(), (1, 1001))

    def test_a_card_that_changed_while_its_message_was_being_sent_is_edited(self) -> None:
        gateway = self.slow()
        data = self.payload('Log contact')
        gateway.sent = True
        self.assertEqual(self.push({'data': data, 'chat': TELEGRAM[ADA], 'message_id': 1001}, TELEGRAM[ADA]), {'outcome': 'shown'})
        self.assertIn('Log contact: Night Ferry', gateway.shown[list(gateway.shown)[-1]])
        self.assertEqual([path for path, _ in gateway.calls], ['/notify', '/edit'])


if __name__ == '__main__':
    unittest.main()
