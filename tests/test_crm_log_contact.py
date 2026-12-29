"""Find a Lead and log a contact from a CRM card, with Undo (#981): commands, taps and typed answers over `POST /tap`."""
import json
import sqlite3
import unittest
import unittest.mock
from datetime import date
from typing import Any

from crm_helper import ADA, BEN, manila
from test_crm_cards import CAL, DEE, OWN, TELEGRAM, CardCase
from t6.apps.worker import Worker
from t6.apps.worker.gateway import GatewayClient
from t6.apps.worker.internal_queue import InternalJobQueue, InternalQueueClient
from t6.integrations.notion.reads import ProjectReader
from t6.persons.person import People
from t6.preview import PreviewTokens
from t6.studios.config import CrmRoles
from t6.studios.entries import LogEntries, database_log
from t6.studios.reminder import CrmReminder, read_leads, stage_changes

CHANGED = "Changed after this, so I can't undo it."
SECRET = 'zebra pancake'
"""A typed text that must not be in the database unless it is a note."""
QUOTED = "Logged: quote sent for <b>Night Ferry</b>, today.\nI'll remind you from 8 Dec until it is done."
LINK = 'https://example.test/quote/7'


class LogCase(CardCase):
    ENVIRON = {'T6_CRM_CARDS': '1', 'T6_CRM_POST_PRODUCER_TELEGRAM_IDS': '703'}

    def start(self, environ: dict[str, str]) -> None:
        super().start(environ)
        self.api.secrets.update({'ada-secret': ADA, 'ben-secret': BEN})  # for the CLI verbs

    def command(self, name: str, person: str, args: str = '', key: str | None = None) -> dict[str, Any]:
        telegram = TELEGRAM[person]
        return self.push({'kind': 'command', 'command': name, 'args': args, 'chat': telegram, 'message_id': 5, 'update_id': 1}, telegram, key)

    def cards_sent(self) -> list[int]:
        """The gateway ref of every card sent, oldest first."""
        return [ref for ref, (path, _) in enumerate(self.gateway.calls, 1) if path == '/notify']

    def buttons(self) -> list[str]:
        return [button['text'] for button in self.card()[1]]

    def press(self, label: str, person: str, *, data: str | None = None, key: str | None = None) -> dict[str, Any]:
        """Tap a button of the newest message."""
        path, payload = self.gateway.calls[-1]
        ref = len(self.gateway.calls) if path == '/notify' else payload['message_ref']
        if data is None:
            data = next(b['payload'] for b in self.card()[1] if b['text'].startswith(label))
        self.assertLessEqual(len(data.encode()), 53, data)
        telegram = TELEGRAM[person]
        return self.push({'data': data, 'chat': telegram, 'message_id': 1000 + ref}, telegram, key)

    def type(self, text: str, person: str, *, ref: int | None = None, key: str | None = None) -> dict[str, Any]:
        """A typed answer as the gateway pushes it, by default to the newest card."""
        telegram = TELEGRAM[person]
        return self.push({'kind': 'reply', 'text': text, 'chat': telegram, 'message_id': 9, 'update_id': 2,
                          'reply_to_message_ref': self.cards_sent()[-1] if ref is None else ref}, telegram, key)

    def asks(self) -> bool:
        return bool(self.gateway.calls[-1][1]['expects_answer'])

    def entries(self) -> list[Any]:
        return LogEntries(self.registry).current()

    def days_since_contact(self, project: str) -> int:
        last = database_log(self.registry).last_contact(project, stage_changes(self.registry))
        assert last is not None
        return (date(2026, 12, 1) - last).days

    def stored(self) -> str:
        """Everything in the database."""
        db = sqlite3.connect(self.tmp / 't6.db')
        self.addCleanup(db.close)
        return '\n'.join(db.iterdump())

    def morning(self) -> str:
        """The 10:00 AM message as the Post Producer gets it."""
        projects = ProjectReader(self.notion.client(), 'projects').list()
        reminder = CrmReminder(People(self.registry, PreviewTokens('test')), InternalJobQueue(self.registry, clock=lambda: self.now),
                               GatewayClient(self.gateway, 'secret'), OWN, lambda: read_leads(self.registry, projects),
                               lambda _: None, roles=CrmRoles(post_producer=frozenset({703})), clock=lambda: self.now)
        reminder.schedule()
        self.assertTrue(Worker(InternalQueueClient(reminder.queue), 'main', {'crm.reminder': reminder.handle}).run_once())
        return '\n'.join(call['text'] for path, call in self.gateway.calls if path == '/notify' and call['to'] == 703)

    def logged(self, button: str = 'Call', person: str = ADA) -> None:
        self.command('log', person, 'night')
        self.press(button, person)


class FindTests(LogCase):
    def setUp(self) -> None:
        super().setUp()
        self.lead('Night Ferry', owner=ADA)
        self.lead('Glass Night', 'Negotiations', owner=BEN)
        for number in range(6):
            self.lead(f'Harbor {number}', owner=BEN)

    def test_one_match_opens_its_card_also_of_another_lead_owner(self) -> None:
        self.assertEqual(self.command('leads', ADA, 'gLASS'), {'outcome': 'opened'})
        self.assertIn('<b>Glass Night</b>\nNegotiations', self.card()[0])
        self.assertEqual(self.buttons(), ['Move to Proposal Made', 'More', 'Log contact'])
        self.assertFalse(self.asks())
        self.command('log', ADA, 'glass')
        self.assertIn('<b>Log contact: Glass Night</b>\nTap what happened today, 1 Dec.', self.card()[0])
        self.assertEqual(self.buttons(), ['Call', 'Message', 'Meeting', 'Quote sent', 'Back'])

    def test_several_matches_show_as_buttons(self) -> None:
        self.command('leads', ADA, 'night')
        self.assertEqual(sorted(self.buttons()), ['Glass Night', 'Night Ferry'])
        self.assertFalse(self.asks())
        self.press('Glass', ADA)
        self.assertIn('<b>Glass Night</b>\nNegotiations', self.card()[0])
        self.command('log', ADA, 'night')
        self.press('Night Ferry', ADA)
        self.assertIn('Log contact: Night Ferry', self.card()[0])

    def test_more_than_five_matches_show_five_buttons_and_ask_for_more_of_the_name(self) -> None:
        for name in ('leads', 'log'):
            self.command(name, ADA, 'harbor')
            self.assertEqual(self.buttons(), [f'Harbor {n}' for n in range(5)])
            self.assertIn('6 open Leads match', self.card()[0])
            self.assertTrue(self.asks())

    def test_no_match_says_so_and_asks_for_another_part(self) -> None:
        for name in ('leads', 'log'):
            self.command(name, ADA, SECRET)
            self.assertEqual(self.card()[0], 'No open Lead has that in its name. Try another part of it.')
            self.assertEqual(self.buttons(), [])
            self.assertTrue(self.asks())
        self.assertEqual(self.type('glass', ADA), {'outcome': 'shown'})
        self.assertEqual(self.gateway.calls[-1][0], '/notify')
        self.assertIn('Log contact: Glass Night', self.card()[0])
        self.assertNotIn(SECRET, self.stored())

    def test_log_alone_offers_the_callers_five_most_recently_contacted_leads_and_takes_a_typed_name(self) -> None:
        for number, day in enumerate(range(20, 26)):
            self.lead(f'Recent {number}', registered=f'2026-11-{day}', owner=ADA)
        self.command('log', ADA)
        self.assertEqual(self.buttons(), [f'Recent {n}' for n in (5, 4, 3, 2, 1)])
        self.assertIn('Reply with part of the project name, or tap a recent one.', self.card()[0])
        self.assertTrue(self.asks())
        self.assertEqual(self.type('  night FERRY ', ADA), {'outcome': 'shown'})
        self.assertIn('Log contact: Night Ferry', self.card()[0])
        self.assertNotIn('night FERRY', self.stored())

    def test_somebody_without_the_command_is_refused(self) -> None:
        self.assertEqual(self.command('log', DEE, 'night'), {'outcome': 'rejected'})
        self.assertEqual(self.gateway.calls, [])


class LogTests(LogCase):
    def setUp(self) -> None:
        super().setUp()
        self.project_id = self.lead('Night Ferry', owner=ADA)

    def test_one_tap_on_call_writes_one_call_entry_for_today(self) -> None:
        self.command('log', ADA, 'night')
        data = next(b['payload'] for b in self.card()[1] if b['text'] == 'Call')
        self.assertEqual(self.press('', ADA, data=data, key='tap-1'), {'outcome': 'shown'})
        self.assertEqual(self.press('', ADA, data=data, key='tap-1'), {'outcome': 'shown'})
        self.assertEqual(self.press('', ADA, data=data, key='tap-2'), {'outcome': 'already_handled'})
        (entry,) = self.entries()
        self.assertEqual((entry.values.kind, entry.values.day, entry.values.project_id, entry.values.by, entry.values.remind_on, entry.revision),
                         ('call', date(2026, 12, 1), self.project_id, 'Ada Lead', None, 1))
        self.assertEqual(self.days_since_contact(self.project_id), 0)
        self.assertEqual(self.card()[0], 'Logged: call with <b>Night Ferry</b>, today.\nReply with a note if you want to add one.')
        self.assertEqual(self.buttons(), ['Undo'])
        self.assertTrue(self.asks())

    def test_the_log_contact_button_of_a_lead_card_logs_a_message_and_a_meeting(self) -> None:
        for button, kind in (('Message', 'message'), ('Meeting', 'meeting')):
            self.command('leads', ADA, 'night')
            self.press('Log contact', ADA)
            self.press(button, ADA)
            self.assertEqual(self.entries()[-1].values.kind, kind)

    def test_quote_sent_has_a_reminder_seven_days_later_and_asks_for_a_link_or_a_note(self) -> None:
        self.logged('Quote sent')
        (entry,) = self.entries()
        self.assertEqual((entry.values.kind, entry.values.day, entry.values.remind_on), ('quote', date(2026, 12, 1), date(2026, 12, 8)))
        self.assertEqual(self.card()[0], f"{QUOTED}\nReply with the quote's link, a note, or both.")
        self.assertEqual(self.buttons(), ['Undo'])
        self.assertTrue(self.asks())

    def test_a_typed_note_is_saved_on_that_entry_only(self) -> None:
        self.logged('Meeting')
        self.logged('Call')
        self.assertEqual(self.type(SECRET, ADA, key='reply-7'), {'outcome': 'saved'})
        self.assertEqual(self.type(SECRET, ADA, key='reply-7'), {'outcome': 'saved'})
        meeting, call = self.entries()
        self.assertEqual((meeting.values.note, meeting.revision, call.values.note, call.revision), (None, 1, SECRET, 2))
        self.assertIn('Note saved.', self.card()[0])
        self.assertNotIn(SECRET, self.card()[0])
        self.assertFalse(self.asks())
        self.assertEqual(self.stored().count(SECRET), 1)  # the note of the entry, and nowhere else

    def test_a_typed_message_with_no_question_open_or_from_another_person_is_refused_and_not_stored(self) -> None:
        self.logged()
        ref = self.cards_sent()[-1]
        for person in (BEN, CAL, OWN, DEE):
            self.assertEqual(self.type(SECRET, person), {'outcome': 'rejected'})
        self.assertEqual(self.type(SECRET, ADA, ref=ref + 40), {'outcome': 'rejected'})
        self.assertEqual(self.type('first note', ADA), {'outcome': 'saved'})
        self.assertEqual(self.type(SECRET, ADA), {'outcome': 'rejected'})
        self.assertEqual(self.entries()[0].values.note, 'first note')
        self.assertNotIn(SECRET, self.stored())

    def test_an_answer_typed_before_the_worker_saw_its_card_sent_still_counts(self) -> None:
        send = self.gateway.send

        def queued(method: str, path: str, headers: object, body: bytes) -> tuple[int, dict[str, Any]]:
            return (200, {'state': 'queued'}) if method == 'GET' else send(method, path, headers, body)

        with unittest.mock.patch.object(self.gateway, 'send', queued):
            self.command('log', ADA)
        self.assertEqual(self.type('night', ADA), {'outcome': 'shown'})
        self.assertIn('Log contact: Night Ferry', self.card()[0])

    def test_a_command_closes_the_question(self) -> None:
        self.logged()
        ref = self.cards_sent()[-1]
        self.command('jo', ADA)
        self.assertEqual(self.type(SECRET, ADA, ref=ref), {'outcome': 'rejected'})
        self.assertNotIn(SECRET, self.stored())


class QuoteAnswerTests(LogCase):
    """The typed answer after Quote sent: the entry's link, its note, or both (#1004)."""

    def setUp(self) -> None:
        super().setUp()
        self.project_id = self.lead('Night Ferry', owner=ADA)

    def answered(self, text: str) -> tuple[str | None, str | None]:
        self.logged('Quote sent')
        self.assertEqual(self.type(text, ADA), {'outcome': 'saved'})
        values = self.entries()[-1].values
        return values.link, values.note

    def project_links(self) -> dict[str, list[str]]:
        self.api.secrets['own-secret'] = OWN
        answer = self.call('/v1/project/links', {'project': self.project_id}, 'own-secret')
        self.assertEqual(answer['outcome'], 'done', answer)
        return dict(answer['result']['links'])

    def test_a_link_alone_sets_no_note(self) -> None:
        for typed in (LINK, f'  {LINK}\n', f'({LINK})', f'<{LINK}>', f'{LINK}.'):
            with self.subTest(typed):
                self.assertEqual(self.answered(typed), (LINK, None))
        for link in ('HTTPS://Example.test/A', 'http://example.test/wiki/Ferry_(film)'):
            with self.subTest(link):
                self.assertEqual(self.answered(link), (link, None))

    def test_an_answer_without_an_address_sets_only_the_note(self) -> None:
        for typed in ('Sent the deck by email', 'see example.test/q or ftp://example.test/q'):
            with self.subTest(typed):
                self.assertEqual(self.answered(typed), (None, typed))

    def test_the_words_around_the_first_address_are_the_note(self) -> None:
        other = 'http://example.test/two'
        for typed, note in ((f'Sent today {LINK} for both eps', 'Sent today for both eps'),
                            (f'Sent today\n{LINK}\nfor both eps', 'Sent today\n\nfor both eps'),
                            (f'It is at {LINK}.', 'It is at'),
                            (f'{LINK} and {other}', f'and {other}')):
            with self.subTest(typed):
                self.assertEqual(self.answered(typed), (LINK, note))

    def test_the_card_then_shows_what_was_saved_and_keeps_undo(self) -> None:
        self.answered(f'Two <eps> {LINK}?a=1&b=2')
        self.assertEqual(self.card()[0], f'{QUOTED}\n\nSaved.\nLink: {LINK}?a=1&amp;b=2\nNote: Two &lt;eps&gt;')
        self.assertEqual(self.buttons(), ['Undo'])
        self.assertFalse(self.asks())
        self.answered(LINK)
        self.assertEqual(self.card()[0], f'{QUOTED}\n\nSaved.\nLink: {LINK}')
        self.answered('only words')
        self.assertEqual(self.card()[0], f'{QUOTED}\n\nSaved.\nNote: only words')

    def test_a_very_long_note_is_saved_whole_and_cut_on_the_card(self) -> None:
        note = 'n' * 4000
        self.assertEqual(self.answered(f'{LINK} {note}'), (LINK, note))
        self.assertLess(len(self.card()[0]), 4096)

    def test_the_note_is_kept_only_on_the_entry_and_the_undo_record_holds_none(self) -> None:
        self.answered(f'{SECRET} {LINK}')
        self.assertEqual(self.stored().count(SECRET), 1)
        with self.registry._transaction() as db:
            (after,) = db.execute('SELECT after FROM crm_actions').fetchone()
        self.assertEqual((json.loads(after)['link'], json.loads(after)['revision']), (LINK, 2))
        self.assertNotIn(SECRET, after)

    def test_a_repeated_answer_changes_nothing_and_a_second_answer_is_refused(self) -> None:
        self.logged('Quote sent')
        for _ in range(2):
            self.assertEqual(self.type(f'first {LINK}', ADA, key='reply-7'), {'outcome': 'saved'})
        self.assertEqual(self.type(SECRET, ADA), {'outcome': 'rejected'})
        (entry,) = self.entries()
        self.assertEqual((entry.values.note, entry.values.link, entry.revision), ('first', LINK, 2))
        self.assertNotIn(SECRET, self.stored())

    def test_not_answering_leaves_the_entry_as_it_was_saved(self) -> None:
        self.logged('Quote sent')
        self.command('leads', ADA, 'night')
        (entry,) = self.entries()
        self.assertEqual((entry.values.link, entry.values.note, entry.values.remind_on, entry.revision, entry.cancelled),
                         (None, None, date(2026, 12, 8), 1, False))

    def test_undo_cancels_the_entry_with_its_link_and_note(self) -> None:
        self.answered(f'gone {LINK}')
        self.press('Undo', ADA)
        (entry,) = self.entries()
        self.assertTrue(entry.cancelled)
        self.assertEqual(self.card()[0], f'{QUOTED}\n\nUndone.')
        self.assertEqual(self.project_links(), {})

    def test_undo_without_an_answer_takes_the_question_away(self) -> None:
        self.logged('Quote sent')
        self.press('Undo', ADA)
        self.assertEqual(self.card()[0], f'{QUOTED}\n\nUndone.')
        self.assertFalse(self.asks())

    def test_after_a_newer_change_undo_is_refused(self) -> None:
        self.answered(f'mine {LINK}')
        entry = self.entries()[0]
        self.done('update', {'entry': entry.entry_id, 'revision': 2, 'note': 'changed elsewhere'}, 'ben-secret')
        self.press('Undo', ADA)
        self.assertIn(CHANGED, self.card()[0])
        self.assertFalse(self.entries()[0].cancelled)

    def test_an_answer_for_an_entry_changed_elsewhere_is_not_saved(self) -> None:
        self.logged('Quote sent')
        self.done('update', {'entry': self.entries()[0].entry_id, 'revision': 1, 'note': 'changed elsewhere'}, 'ben-secret')
        self.assertEqual(self.type(f'{SECRET} {LINK}', ADA), {'outcome': 'saved'})
        self.assertIn('This entry changed after you logged it, so I did not add your answer.', self.card()[0])
        self.assertNotIn(SECRET, self.stored())
        self.assertIsNone(self.entries()[0].values.link)

    def test_project_links_lists_the_link_under_quotes(self) -> None:
        self.answered(f'deck {LINK}')
        self.assertEqual(self.project_links(), {'quote': [LINK]})

    def test_the_quotes_reminder_shows_the_saved_link_and_note(self) -> None:
        self.answered(f'two episodes {LINK}')
        self.now = manila('2026-12-08T10:00')
        self.assertIn(f'Quote due 2026-12-08: Night Ferry, two episodes {LINK}', self.morning())


class UndoTests(LogCase):
    def setUp(self) -> None:
        super().setUp()
        self.project_id = self.lead('Night Ferry', registered='2026-11-01', owner=ADA)

    def action(self) -> str:
        with self.registry._transaction() as db:
            (row,) = db.execute('SELECT id FROM crm_actions').fetchall()
        return str(row[0])

    def test_undo_cancels_the_entry_and_restores_the_state_before(self) -> None:
        self.logged('Quote sent')
        self.assertEqual(self.days_since_contact(self.project_id), 0)
        self.now += 400 * 86400  # no time limit
        data = self.card()[1][0]['payload']
        self.assertEqual(self.press('', ADA, data=data, key='tap-u'), {'outcome': 'shown'})
        self.assertEqual(self.press('', ADA, data=data, key='tap-u'), {'outcome': 'shown'})
        (entry,) = self.entries()
        self.assertEqual((entry.cancelled, entry.revision, len(self.versions(entry.entry_id))), (True, 2, 2))
        self.assertEqual(self.days_since_contact(self.project_id), 30)
        self.assertIn('Undone.', self.card()[0])
        self.assertEqual(self.buttons(), [])

    def test_undo_after_a_note_cancels_the_entry_and_closes_the_question(self) -> None:
        self.logged()
        self.type('a note', ADA)
        self.press('Undo', ADA)
        self.assertTrue(self.entries()[0].cancelled)

    def test_the_action_records_who_when_and_the_values_without_the_note(self) -> None:
        self.logged()
        self.type(SECRET, ADA)
        with self.registry._transaction() as db:
            actor, at, before, after = db.execute('SELECT actor, at, before, after FROM crm_actions').fetchone()
        self.assertEqual((actor, at, json.loads(before)), (ADA, self.now, None))
        entry = self.entries()[0]
        self.assertEqual({k: json.loads(after)[k] for k in ('entry_id', 'revision', 'kind', 'date')},
                         {'entry_id': entry.entry_id, 'revision': 2, 'kind': 'call', 'date': '2026-12-01'})
        self.assertNotIn(SECRET, after)

    def test_after_a_newer_change_undo_is_refused(self) -> None:
        self.logged()
        entry = self.entries()[0]
        self.done('update', {'entry': entry.entry_id, 'revision': 1, 'note': 'changed elsewhere'}, 'ben-secret')
        self.press('Undo', ADA)
        self.assertIn(CHANGED, self.card()[0])
        self.assertEqual(self.buttons(), [])
        self.assertFalse(self.entries()[0].cancelled)

    def undo(self, secret: str = 'ada-secret', action: str | None = None, key: str = 'undo-1') -> dict[str, Any]:
        with unittest.mock.patch.dict('os.environ', {'T6_CRM_CARDS': '1'}):
            return self.call('/v1/lead/undo', {'action': action or self.action(), 'idempotency_key': key}, secret)

    def test_the_lead_undo_verb_takes_only_its_makers_call_and_repeats_harmlessly(self) -> None:
        self.logged()
        refused = self.undo('ben-secret')
        self.assertEqual((refused['outcome'], refused['reason']), ('refused', 'Only the Person who made the change can undo it.'))
        self.assertFalse(self.entries()[0].cancelled)
        first = self.undo()
        self.assertEqual(first['outcome'], 'done', first)
        self.assertEqual(self.undo(), first)
        self.assertEqual(self.undo(key='undo-2'), first)
        self.assertEqual(self.entries()[0].revision, 2)

    def test_the_lead_undo_verb_refuses_after_a_newer_change_and_an_unknown_action(self) -> None:
        self.logged()
        entry = self.entries()[0]
        self.done('cancel', {'entry': entry.entry_id, 'revision': 1})
        self.assertEqual(self.undo()['reason'], CHANGED)
        self.assertEqual(self.undo(action='nothing', key='undo-3')['rule'], 'action')


class SwitchOffTests(LogCase):
    ENVIRON = {'T6_CRM_POST_PRODUCER_TELEGRAM_IDS': '703'}

    def test_with_the_switch_off_nothing_is_visible(self) -> None:
        self.lead('Night Ferry', owner=ADA)
        for args in ('', 'night'):
            self.assertEqual(self.command('log', ADA, args), {'outcome': 'ignored'})
        self.assertEqual(self.command('leads', ADA, 'night'), {'outcome': 'ignored'})
        self.assertEqual(self.type(SECRET, ADA, ref=1), {'outcome': 'ignored'})
        with unittest.mock.patch.dict('os.environ', {'T6_CRM_CARDS': ''}):
            refused = self.call('/v1/lead/undo', {'action': 'any', 'idempotency_key': 'k'})
        self.assertEqual((refused['outcome'], refused['rule']), ('refused', 'crm_cards_off'))
        self.assertEqual((self.gateway.calls, self.replies, self.jobs.find('crm.deliver')), ([], [], []))
        self.assertNotIn(SECRET, self.stored())

    def test_with_the_switch_off_the_10_am_message_keeps_showing_a_quote(self) -> None:
        project = self.lead('Night Ferry', owner=ADA)
        self.done('log', {'project': project, 'date': '2026-11-20', 'kind': 'quote', 'link': LINK, 'note': 'sent', 'remind_on': '2026-12-01'})
        self.assertIn(f'Quote due 2026-12-01: Night Ferry, sent {LINK}', self.morning())


if __name__ == '__main__':
    unittest.main()
