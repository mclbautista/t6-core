"""The questions of a new, proposed, won or lost Lead (#985): one card, one question at a time, each answer saved to the fake Notion.

The API with a temporary database, the fake Notion and the main worker. All names are made up."""
import contextlib
import os
import threading
import unittest
import unittest.mock
from datetime import datetime, timezone
from typing import Any

from crm_helper import ADA, BEN
from test_crm_cards import CAL, DEE, OWN, TELEGRAM
from test_crm_move import MoveCase
from test_server_app import notion_request
from t6.apps.server.testing import FakeClock
from t6.apps.worker import Worker
from t6.apps.worker.crm_asks import CrmAsks
from t6.apps.worker.crm_cards import CrmCardDelivery
from t6.apps.worker.gateway import GatewayClient
from t6.apps.worker.internal_queue import InternalQueueClient
from t6.ids import EntityKind, T6Id
from t6.integrations.notion.generated import ProjectsRow
from t6.integrations.notion.source import NotionSource
from t6.integrations.notion.testing import date, relation, rich_text, select, title
from t6.integrations.notion.writes import update_row
from t6.projects.registry.core import normalize_page_id
from t6.studios import asks
from t6.studios.cards import CrmCards
from t6.studios.fields import CrmFields

ASK_ENV = {'T6_NOTION_TOKEN': 'fake', 'T6_NOTION_PROJECTS_DATA_SOURCE': 'projects', 'T6_NOTION_CONTACTS_DATA_SOURCE': 'contacts',
           'T6_CRM_DEFAULT_OWNER_PERSON_ID': OWN}
NOT_SAVED = 'Not saved yet. Notion did not answer.'
TYPES = ('Serial TV', 'Film', 'TVC', 'Music Video', 'Short', 'Trailer', 'Documentary', 'Web', 'Corporate', 'Event', 'Game', 'Stage',
         'Audio', 'Art', 'Pilot', 'Other')


class AskCase(MoveCase):
    def setUp(self) -> None:
        super().setUp()
        properties = self.notion._data_sources['projects']['properties']
        properties['Project Type']['select']['options'] = [{'id': f'type-{number}', 'name': name} for number, name in enumerate(TYPES)]
        for person, name in ((CAL, 'Cal Post'), (OWN, 'Olive Owner'), (DEE, 'Dee Staff')):
            page = self.notion.add_page('contacts', {'Name': title(name)})['id']
            self.registry.bind_entity('notion', page, T6Id.parse(person, EntityKind.PERSON), actor='setup')
            self.contacts[person] = page
        self.environ = {**self.ENVIRON, **ASK_ENV}
        self.boot(self.environ)

    def boot(self, environ: dict[str, str]) -> None:
        """The server and main worker of `MoveCase`, with `crm.ask` as the worker runs it."""
        self.start(environ)
        client = self.notion.client()
        self.addCleanup(client.close)
        delivery = CrmCardDelivery(self.registry, GatewayClient(self.gateway, 'secret'), on=environ.get('T6_CRM_CARDS') == '1')
        asking = CrmAsks(self.registry, delivery, environ, NotionSource(client))
        handlers = {**self.worker._handlers, **asking.handlers()}
        self.worker = Worker(InternalQueueClient(self.jobs), 'main', handlers)
        self.webhooks = Worker(self.webhooks._clients[0], 'main', handlers)

    def created(self, name: str = 'Paper Kite', **properties: Any) -> str:
        """A Projects page made in Notion, and its `page.created` webhook."""
        page = str(self.notion.add_page('projects', {'Name': title(name), **properties})['id'])
        self.events += 1
        event = {'id': f'created-{self.events}', 'timestamp': datetime.fromtimestamp(self.now, timezone.utc).isoformat(),
                 'type': 'page.created', 'entity': {'id': page, 'type': 'page'}, 'authors': [{'id': 'user-1', 'name': 'Ben'}], 'data': {}}
        self.assertEqual(self.app.public(notion_request(FakeClock(self.now), event)).status, 200)
        self.drain()
        return page

    def asked(self) -> list[tuple[int, str]]:
        """(chat, text) of every question card sent."""
        return [(payload['to'], payload['text']) for path, payload in self.gateway.calls if path == '/notify']

    def newest(self) -> tuple[int, dict[str, Any]]:
        """The ref of the newest card sent, and what Telegram shows on it now."""
        ref = self.cards_sent()[-1]
        shown = [payload for number, (path, payload) in enumerate(self.gateway.calls, 1)
                 if number == ref or (path == '/edit' and payload['message_ref'] == ref)]
        return ref, shown[-1]

    def card(self) -> tuple[str, list[dict[str, str]]]:
        payload = self.newest()[1]
        return payload['text'], [button for row in payload['buttons'] for button in row]

    def text(self) -> str:
        return str(self.card()[0])

    def tap_card(self, label: str, person: str, *, data: str | None = None, key: str | None = None) -> dict[str, Any]:
        """Tap a button of the newest card sent."""
        if data is None:
            data = next(b['payload'] for b in self.card()[1] if b['text'].startswith(label))
        self.assertLessEqual(len(data.encode()), 53, data)
        telegram = TELEGRAM[person]
        answer = self.push({'data': data, 'chat': telegram, 'message_id': 1000 + self.newest()[0]}, telegram, key)
        self.drain()
        return answer

    def answer(self, text: str, person: str, **more: Any) -> dict[str, Any]:
        answer = self.type(text, person, **more)
        self.drain()
        return answer

    def held(self, project_or_page: str, attribute: str) -> Any:
        page = self.page(project_or_page) if project_or_page.startswith('t6p_') else project_or_page
        return getattr(ProjectsRow.from_page(self.notion.page(page)), attribute)

    def typed_as(self, project_type: str) -> dict[str, Any]:
        return {'Project Type': select(project_type)}

    def writes(self) -> int:
        return len([r for r in self.notion.requests if r.method == 'PATCH'])

    def dies_during(self, request: Any) -> None:
        """The server stops after it kept the answer that `request` sends and before Notion has it."""
        class Died(BaseException):
            pass

        with unittest.mock.patch('t6.studios.fields.update_row', side_effect=Died), self.assertRaises(Died):
            request()

    def silence(self) -> None:
        self.notion.fail_next(500, times=50)

    def speak(self) -> None:
        self.notion._failures.clear()

    def onboarding(self, name: str = 'Night Ferry', **more: Any) -> str:
        """A Lead moved to Onboarding on the Post Producer's card."""
        project = self.lead(name, 'Proposal Made', owner=BEN, **more)
        self.command('leads', CAL, name)
        self.tap_card('Move to Onboarding', CAL)
        return project

    def during(self, method: str, then: Any) -> None:
        """Run `then` once, while the next call of `CrmFields.<method>` is in flight."""
        real = getattr(CrmFields, method)

        def held(*args: Any, **kwargs: Any) -> Any:
            patched.stop()
            found = real(*args, **kwargs)
            then()
            return found

        patched = unittest.mock.patch.object(CrmFields, method, held)
        patched.start()
        self.addCleanup(unittest.mock.patch.stopall)


class NewLeadTests(AskCase):
    def known(self, project_type: str | None = None) -> dict[str, Any]:
        """The properties of a page that already has its Lead Type and Lead Owner."""
        found: dict[str, Any] = {'Lead Type': select('Referral'), 'Lead Owner': relation(self.contacts[ADA])}
        if project_type:
            found['Project Type'] = select(project_type)
        return found

    def test_a_page_made_in_notion_asks_the_default_owner_three_questions(self) -> None:
        for number, owner in enumerate((BEN, BEN, ADA)):
            self.lead(f'Show {number}', owner=owner)
        page = self.created()
        ((chat, text),) = self.asked()
        self.assertEqual(chat, TELEGRAM[OWN])
        self.assertIn('<b>Paper Kite</b>\nNew Lead', text)
        self.assertEqual(self.buttons(), ['Ben Lead', 'Ada Lead', 'Skip'])
        self.tap_card('Ada', OWN)
        self.assertEqual(self.held(page, 'lead_owner'), (self.contacts[ADA],))
        self.assertIn('Saved: Lead Owner Ada Lead.', self.text())
        self.assertEqual(self.buttons()[-3:], ['Back', 'Skip', 'Undo Lead Owner'])
        self.tap_card('Referral', OWN)
        self.assertEqual(self.held(page, 'lead_type'), 'Referral')
        self.tap_card('Film', OWN)
        self.assertEqual(self.held(page, 'project_type'), 'Film')
        self.assertIn('That is all', self.text())
        self.assertEqual(self.buttons(), ['Undo Lead Owner', 'Undo Lead Type', 'Undo Project Type'])

    def test_filled_fields_are_not_asked_and_a_card_with_nothing_to_ask_is_not_sent(self) -> None:
        self.created('Half Known', **self.known())
        self.assertIn('What type of Project', self.text())
        self.assertEqual(self.buttons()[-1], 'Skip')
        self.gateway.calls.clear()
        self.created('All Known', **self.known('Film'))
        self.assertEqual(self.asked(), [])

    def test_a_page_made_already_started_or_lost_asks_nothing(self) -> None:
        for status in ('🚨 In-Progress', 'Lost'):
            self.created(status, Status=select(status))
        self.assertEqual(self.asked(), [])

    def test_skip_and_back_go_through_the_questions_and_write_nothing(self) -> None:
        page = self.created()
        self.tap_card('Skip', OWN)
        self.assertIn('What type of Lead', self.text())
        self.tap_card('Back', OWN)
        self.assertIn('Who is the Lead Owner', self.text())
        self.assertNotIn('Back', self.buttons())
        for _ in range(3):
            self.tap_card('Skip', OWN)
        self.assertIn('That is all', self.text())
        self.assertEqual((self.held(page, 'lead_owner'), self.held(page, 'lead_type'), self.held(page, 'project_type')), ((), None, None))

    def test_lead_owner_offers_at_most_five_who_own_open_leads_the_most_first(self) -> None:
        for number, owner in enumerate((CAL, CAL, CAL, DEE, DEE, ADA, BEN, OWN, ADA, ADA, ADA)):
            self.lead(f'Show {number}', owner=owner)
        with self.registry._transaction() as db:
            db.execute('UPDATE persons SET active = 0 WHERE id = ?', (BEN,))
        self.created()
        self.assertEqual(self.buttons(), ['Ada Lead', 'Cal Post', 'Dee Staff', 'Olive Owner', 'Skip'])

    def test_the_sixth_lead_owner_is_not_offered(self) -> None:
        fay = 't6n_' + 'f' * 32
        with self.registry._transaction() as db:
            db.execute("INSERT INTO persons VALUES (?, 'staff', '[]', '[]', 706, 0, 1)", (fay,))
        self.contacts[fay] = str(self.notion.add_page('contacts', {'Name': title('Fay Sixth')})['id'])
        self.registry.bind_entity('notion', self.contacts[fay], T6Id.parse(fay, EntityKind.PERSON), actor='setup')
        for number, owner in enumerate((ADA, BEN, CAL, DEE, OWN) * 2 + (fay,)):
            self.lead(f'Show {number}', owner=owner)
        self.created()
        self.assertEqual(self.buttons(), ['Ada Lead', 'Ben Lead', 'Cal Post', 'Dee Staff', 'Olive Owner', 'Skip'])

    def test_back_does_not_return_to_a_question_filled_in_notion_meanwhile(self) -> None:
        page = self.created()
        self.notion.update_page(page, {'Lead Type': select('Referral')})
        self.tap_card('Skip', OWN)
        self.assertIn('What type of Project', self.text())
        self.tap_card('Back', OWN)
        self.assertIn('Who is the Lead Owner', self.text())

    def test_a_new_answer_after_undo_passes_over_the_other_filled_fields(self) -> None:
        self.created()
        self.answer('dee', OWN)
        self.tap_card('Referral', OWN)
        self.tap_card('Film', OWN)
        self.tap_card('Undo Lead Owner', OWN)
        self.answer('ada', OWN)
        self.assertIn('That is all', self.text())

    def test_skip_after_back_passes_over_questions_already_answered(self) -> None:
        self.created()
        self.tap_card('Skip', OWN)
        self.tap_card('Referral', OWN)
        self.tap_card('Back', OWN)
        self.tap_card('Back', OWN)
        self.tap_card('Skip', OWN)
        self.assertIn('What type of Project', self.text())

    def test_project_type_offers_the_six_used_most_then_more_at_most_eight(self) -> None:
        for number, name in enumerate(('Web', 'Web', 'Web', 'Game', 'Game', 'Art')):
            self.lead(f'Show {number}', **self.typed_as(name))
        page = self.created(**self.known())
        self.assertEqual(self.buttons(), ['Web', 'Game', 'Art', 'Serial TV', 'Film', 'TVC', 'More types', 'Skip'])
        self.tap_card('More types', OWN)
        self.assertEqual(self.buttons()[:8], ['Music Video', 'Short', 'Trailer', 'Documentary', 'Corporate', 'Event', 'Stage', 'Audio'])
        self.assertEqual(self.buttons()[8:], ['More types', 'Back', 'Skip'])
        self.tap_card('More types', OWN)
        self.assertEqual(self.buttons(), ['Pilot', 'Other', 'Back', 'Skip'])
        self.tap_card('Back', OWN)
        self.tap_card('Stage', OWN)
        self.assertEqual(self.held(page, 'project_type'), 'Stage')

    def test_a_person_with_a_replaced_contact_page_is_set_as_owner_by_the_page_in_use(self) -> None:
        old = self.contacts[DEE]
        now = str(self.notion.add_page('contacts', {'Name': title('Dee Staff')})['id'])
        for current, replaced in ((now, old), (old, now)):  # whichever page Notion lists last
            self.registry.bind_entity('notion', current, T6Id.parse(DEE, EntityKind.PERSON), actor='setup')
            page = self.created()
            self.answer('dee', OWN)
            self.assertEqual(self.held(page, 'lead_owner'), (current,), replaced)

    def test_a_name_tapped_after_its_contact_page_was_replaced_sets_the_page_in_use(self) -> None:
        self.lead('Paper Kite', owner=DEE)
        properties: dict[str, Any] = {'Lead Type': select('Referral')}
        page = self.created(**properties)
        now = str(self.notion.add_page('contacts', {'Name': title('Dee Staff')})['id'])
        self.registry.bind_entity('notion', now, T6Id.parse(DEE, EntityKind.PERSON), actor='setup')
        self.tap_card('Dee Staff', OWN)
        self.assertEqual([normalize_page_id(owner) for owner in self.held(page, 'lead_owner')], [normalize_page_id(now)])

    def new_contact_page(self, person: str, name: str) -> str:
        """The Contact page that replaces the one `person` had, without hyphens."""
        page = str(self.notion.add_page('contacts', {'Name': title(name)})['id'])
        self.registry.bind_entity('notion', page, T6Id.parse(person, EntityKind.PERSON), actor='setup')
        return normalize_page_id(page)

    def owner_pages(self, page: str) -> list[str]:
        return [normalize_page_id(owner) for owner in self.held(page, 'lead_owner')]

    def test_try_again_and_undo_use_the_contact_page_in_use(self) -> None:
        properties: dict[str, Any] = {'Lead Type': select('Referral')}
        page = self.created(**properties)
        self.notion.fail_next(500, after=1)
        self.answer('dee', OWN)
        self.assertIn(NOT_SAVED, self.text())
        dee = self.new_contact_page(DEE, 'Dee Staff')
        self.tap_card('Try again', OWN)
        self.assertEqual(self.owner_pages(page), [dee])
        self.new_contact_page(DEE, 'Dee Staff')
        self.tap_card('Undo Lead Owner', OWN)  # Notion still shows the page of before, which is the same Person
        self.assertEqual(self.owner_pages(page), [])

    def test_project_types_are_counted_by_option_id_so_a_new_name_keeps_its_place(self) -> None:
        for number, name in enumerate(('Web', 'Web', 'Game')):
            self.lead(f'Show {number}', **self.typed_as(name))
        options = self.notion._data_sources['projects']['properties']['Project Type']['select']['options']
        next(option for option in options if option['name'] == 'Web')['name'] = 'Online series'
        self.created(**self.known())
        self.assertEqual(self.buttons()[:2], ['Online series', 'Game'])

    def test_a_typed_name_finds_any_active_staff_person(self) -> None:
        page = self.created()
        self.assertTrue(self.asks())
        self.answer('nobody at all', OWN)
        self.assertIn('No staff name has that', self.text())
        self.answer('lead', OWN)
        self.assertEqual(self.buttons()[:2], ['Ada Lead', 'Ben Lead'])
        self.answer('dee', OWN)
        self.assertEqual(self.held(page, 'lead_owner'), (self.contacts[DEE],))
        self.assertNotIn('nobody at all', self.stored())

    def test_an_answer_from_somebody_else_is_refused_and_its_text_is_not_kept(self) -> None:
        page = self.created()
        card = self.cards_sent()[-1]
        data = next(b['payload'] for b in self.card()[1] if b['text'] == 'Skip')
        self.assertEqual(self.answer('zebra pancake', ADA, ref=card), {'outcome': 'rejected'})
        self.assertEqual(self.tap_card('Skip', ADA, data=data), {'outcome': 'rejected'})
        self.assertNotIn('zebra pancake', self.stored())
        self.assertEqual(self.held(page, 'lead_owner'), ())


class MomentTests(AskCase):
    def test_a_move_in_telegram_asks_the_person_who_moved_it(self) -> None:
        project = self.onboarding()
        chat, text = self.asked()[-1]
        self.assertEqual(chat, TELEGRAM[CAL])
        self.assertIn('<b>Night Ferry</b>\nOnboarding', text)
        self.assertIn('When is the Playdate', text)
        self.answer('5 June 2027', CAL)
        self.assertEqual(str(self.held(project, 'playdate')), '2027-06-05')
        self.answer('two weeks of grading', CAL)
        self.assertEqual(self.held(project, 'session_limits'), 'two weeks of grading')
        self.assertIn('Saved: Session limits.', self.text())
        self.assertNotIn('two weeks', self.text())

    def test_lead_move_asks_the_person_who_ran_it(self) -> None:
        project = self.lead('Night Ferry', owner=BEN)
        self.move(project, 'Lost', secret='ben-secret')
        chat, text = self.asked()[-1]
        self.assertEqual(chat, TELEGRAM[BEN])
        self.assertIn('Why was it lost', text)
        self.tap_card('Price', BEN)
        self.assertEqual(self.held(project, 'lost_reason'), 'Price')

    def test_a_proposal_from_a_card_and_an_onboarding_in_notion_ask_too(self) -> None:
        series = self.lead('Soap', 'Negotiations', owner=BEN, **self.typed_as('Serial TV'))
        self.command('leads', CAL, 'soap')
        self.tap_card('Move to Proposal Made', CAL)
        self.assertEqual(self.asked()[-1][0], TELEGRAM[CAL])
        self.assertIn('How many episodes', self.text())
        self.notion_edit(series, 'Onboarding')
        self.assertEqual(self.asked()[-1][0], TELEGRAM[BEN])
        self.assertIn('When is the Playdate', self.text())

    def test_a_move_replaced_by_notion_closes_its_card_and_asks_for_theirs(self) -> None:
        project = self.lead('Night Ferry', owner=ADA)
        self.move(project, 'Lost', secret='ben-secret', drain=False)
        self.notion.client().update_page(self.page(project), {'properties': {'Status': {'select': {'name': 'Onboarding'}}}})
        self.drain()
        self.assertEqual([chat for chat, _ in self.asked()], [TELEGRAM[ADA]])
        self.assertIn('When is the Playdate', self.text())

    def test_a_move_in_notion_asks_the_lead_owner_else_the_default_owner(self) -> None:
        owned, ownerless = self.lead('Night Ferry', owner=ADA), self.lead('Glass Night')
        self.notion_edit(owned, 'Lost')
        self.notion_edit(ownerless, 'Lost')
        self.assertEqual([chat for chat, _ in self.asked()], [TELEGRAM[ADA], TELEGRAM[OWN]])

    def test_an_owner_with_no_telegram_is_passed_over(self) -> None:
        with self.registry._transaction() as db:
            db.execute('UPDATE persons SET telegram_id = 0 WHERE id = ?', (ADA,))
        self.notion_edit(self.lead('Night Ferry', owner=ADA), 'Lost')
        self.assertEqual([chat for chat, _ in self.asked()], [TELEGRAM[OWN]])

    def test_eps_is_asked_only_for_a_series_and_takes_a_whole_number_of_one_or_more(self) -> None:
        film = self.lead('Long Film', 'Negotiations', owner=ADA, **self.typed_as('Film'))
        self.notion_edit(film, 'Proposal Made')
        self.assertEqual(self.asked(), [])
        for project_type in ('Limited Series', 'SERIES'):
            self.assertTrue(asks.is_series(project_type))
        known = self.lead('Ten Parts', 'Negotiations', owner=ADA, Eps={'number': 10}, **self.typed_as('Serial TV'))
        self.notion_edit(known, 'Proposal Made')
        self.assertEqual(self.asked(), [])
        series = self.lead('Soap', 'Negotiations', owner=ADA, **self.typed_as('Serial TV'))
        self.notion_edit(series, 'Proposal Made')
        self.assertIn('How many episodes', self.text())
        for unreadable in ('0', '2.5', 'ten'):
            self.answer(unreadable, ADA)
            self.assertIn("I couldn't read that.", self.text())
            self.assertIn('How many episodes', self.text())
            self.assertTrue(self.asks())
        self.answer('12', ADA)
        self.assertEqual(self.held(series, 'eps'), 12)

    def test_a_month_is_saved_as_its_first_day_and_the_card_says_so(self) -> None:
        project = self.onboarding()
        self.answer('next June', CAL)
        self.assertIn("I couldn't read that.", self.text())
        self.answer('June 2027', CAL)
        self.assertEqual(str(self.held(project, 'playdate')), '2027-06-01')
        self.assertIn('Saved: Playdate 1 June 2027.', self.text())
        self.assertIn('You gave a month, so it was saved as its first day.', self.text())

    def test_the_dates_a_playdate_can_be_typed_as(self) -> None:
        for text, day, month in (('2027-06-05', 5, False), ('2027-06', 1, True), ('5th June 2027', 5, False), ('June 5, 2027', 5, False),
                                 ('Jun 2027', 1, True)):
            found = asks.parse_playdate(text)
            assert found is not None, text
            self.assertEqual((found[0].isoformat(), found[1]), (f'2027-06-0{day}', month), text)
        for text in ('31 June 2027', '5 June', 'June 5', '2027'):
            self.assertIsNone(asks.parse_playdate(text), text)

    def test_a_filled_playdate_is_not_asked(self) -> None:
        self.onboarding(Playdate=date('2027-03-01'))
        self.assertIn('session limits', self.text())
        self.assertNotIn('Back', self.buttons())

    def test_skipping_session_limits_leaves_it_empty(self) -> None:
        project = self.onboarding()
        self.tap_card('Skip', CAL)
        self.tap_card('Skip', CAL)
        self.assertIsNone(self.held(project, 'session_limits'))

    def test_a_field_filled_in_notion_meanwhile_is_not_asked(self) -> None:
        project = self.onboarding()
        self.notion.update_page(self.page(project), {'Session Limits': {'rich_text': [{'plain_text': 'ten', 'text': {'content': 'ten'}}]}})
        self.tap_card('Skip', CAL)
        self.assertIn('That is all', self.text())


class SavingTests(AskCase):
    def test_not_saved_yet_offers_try_again_and_saves_once_notion_answers(self) -> None:
        project = self.onboarding()
        self.silence()
        self.answer('June 2027', CAL)
        self.assertIn(NOT_SAVED, self.text())
        self.assertNotIn('Saved: Playdate', self.text())
        self.assertIn('Try again', self.buttons())
        self.speak()
        self.tap_card('Try again', CAL)
        self.assertEqual(str(self.held(project, 'playdate')), '2027-06-01')
        self.assertIn('Saved: Playdate 1 June 2027.', self.text())
        self.assertIn('first day', self.text())

    def test_a_playdate_range_added_in_notion_is_not_overwritten(self) -> None:
        project = self.onboarding()
        self.notion.update_page(self.page(project), {'Playdate': date('2027-03-01', '2027-03-05')})
        self.answer('June 2027', CAL)
        self.assertIn('The Playdate has an end date. Change it in Notion.', self.text())
        self.assertNotIn('Saved: Playdate', self.text())
        self.assertEqual(str(self.held(project, 'playdate')), '2027-03-01')

    def test_try_again_does_not_overwrite_a_playdate_range_added_meanwhile(self) -> None:
        project = self.onboarding()
        self.notion.fail_next(500, after=1)  # the write itself, after the read
        self.answer('June 2027', CAL)
        self.assertIn(NOT_SAVED, self.text())
        self.notion.update_page(self.page(project), {'Playdate': date('2027-03-01', '2027-03-05')})
        self.tap_card('Try again', CAL)
        self.assertIn('The Playdate has an end date', self.text())
        self.assertEqual(str(self.held(project, 'playdate')), '2027-03-01')

    def test_undo_clears_the_answer_and_asks_again(self) -> None:
        page = self.created()
        self.tap_card('Skip', OWN)
        self.tap_card('Referral', OWN)
        self.tap_card('Undo Lead Type', OWN)
        self.assertIsNone(self.held(page, 'lead_type'))
        self.assertIn('Undone.', self.text())
        self.assertIn('What type of Lead', self.text())

    def test_undo_after_a_change_in_notion_is_refused(self) -> None:
        page = self.created()
        self.tap_card('Skip', OWN)
        self.tap_card('Referral', OWN)
        self.notion.update_page(page, {'Lead Type': select('Inbound')})
        self.tap_card('Undo Lead Type', OWN)
        self.assertIn("Changed after this, so I can't undo it.", self.text())
        self.assertEqual(self.held(page, 'lead_type'), 'Inbound')

    def test_undo_is_refused_when_notion_already_holds_the_value_before(self) -> None:
        page = self.created()
        self.tap_card('Skip', OWN)
        self.tap_card('Referral', OWN)
        self.notion.update_page(page, {'Lead Type': {'select': None}})
        self.tap_card('Undo Lead Type', OWN)
        self.assertIn("Changed after this, so I can't undo it.", self.text())
        self.assertNotIn('Undone.', self.text())

    def test_undo_whose_answer_was_lost_is_done_when_tried_again(self) -> None:
        page = self.created()
        self.tap_card('Skip', OWN)
        self.tap_card('Referral', OWN)
        self.notion.lose_response_next(after=1)
        self.tap_card('Undo Lead Type', OWN)
        self.assertIn(NOT_SAVED, self.text())
        self.assertIsNone(self.held(page, 'lead_type'))
        self.tap_card('Try again', OWN)
        self.assertIn('Undone.', self.text())

    def test_undo_that_notion_refused_leaves_no_uncertain_attempt(self) -> None:
        page = self.created()
        self.tap_card('Skip', OWN)
        self.tap_card('Referral', OWN)
        self.notion.fail_next(400, after=1)
        self.tap_card('Undo Lead Type', OWN)
        self.assertIn(NOT_SAVED, self.text())
        self.notion.update_page(page, {'Lead Type': {'select': None}})
        self.tap_card('Try again', OWN)
        self.assertIn("Changed after this, so I can't undo it.", self.text())

    def test_undo_with_no_answer_from_notion_can_be_tried_again(self) -> None:
        page = self.created()
        self.tap_card('Skip', OWN)
        self.tap_card('Referral', OWN)
        self.silence()
        self.tap_card('Undo Lead Type', OWN)
        self.assertIn(NOT_SAVED, self.text())
        self.speak()
        self.tap_card('Try again', OWN)
        self.assertIsNone(self.held(page, 'lead_type'))

    def test_a_typed_reply_pushed_again_after_undo_writes_nothing(self) -> None:
        project = self.onboarding()
        self.answer('5 June 2027', CAL, key='first')
        self.tap_card('Undo Playdate', CAL)
        writes = len([r for r in self.notion.requests if r.method == 'PATCH'])
        self.assertEqual(self.answer('5 June 2027', CAL, key='first'), {'outcome': 'already_handled'})
        self.assertIsNone(self.held(project, 'playdate'))
        self.assertEqual(len([r for r in self.notion.requests if r.method == 'PATCH']), writes)

    def meanwhile(self, request: Any) -> tuple[threading.Thread, list[dict[str, Any]]]:
        """Start `request` on a second server thread and give it time to finish, or to wait its turn."""
        answers: list[dict[str, Any]] = []
        thread = threading.Thread(target=lambda: answers.append(request()))
        thread.start()
        thread.join(1)
        return thread, answers

    def test_skip_during_a_typed_write_waits_and_the_reply_counts_once(self) -> None:
        project = self.onboarding()
        skip = next(b['payload'] for b in self.card()[1] if b['text'] == 'Skip')
        second: list[tuple[threading.Thread, list[dict[str, Any]]]] = []
        self.during('capture', lambda: second.append(self.meanwhile(lambda: self.tap_card('Skip', CAL, data=skip))))
        self.assertEqual(self.answer('June 2027', CAL, key='first'), {'outcome': 'saved'})
        ((thread, answers),) = second
        thread.join()
        self.assertEqual(answers, [{'outcome': 'already_handled'}])
        self.assertIn('Saved: Playdate 1 June 2027.', self.text())
        self.assertIn('Undo Playdate', self.buttons())
        writes = len([r for r in self.notion.requests if r.method == 'PATCH'])
        self.assertEqual(self.answer('June 2027', CAL, key='first'), {'outcome': 'saved'})  # the card shows it already
        self.assertEqual(len([r for r in self.notion.requests if r.method == 'PATCH']), writes)
        self.assertIsNone(self.held(project, 'session_limits'))

    def test_a_reply_that_waited_for_skip_is_not_saved_to_the_next_question(self) -> None:
        project = self.onboarding()
        second: list[tuple[threading.Thread, list[dict[str, Any]]]] = []
        self.during('read', lambda: second.append(self.meanwhile(lambda: self.answer('June 2027', CAL, key='late'))))
        self.tap_card('Skip', CAL)
        ((thread, answers),) = second
        thread.join()
        self.assertEqual(answers, [{'outcome': 'already_handled'}])
        self.assertEqual(self.answer('June 2027', CAL, key='late'), {'outcome': 'already_handled'})
        self.assertIsNone(self.held(project, 'session_limits'))

    def test_a_reply_counts_once_when_the_card_changed_during_its_write(self) -> None:
        project = self.onboarding()
        cards = CrmCards(self.registry)

        def move_on() -> None:
            """What another process does: the card gets a new view while the write is in flight."""
            card = cards.by_ref(TELEGRAM[CAL], self.newest()[0])
            assert card is not None
            cards.show(card, *asks.render({**card.state, 'at': 1, 'trail': [0]}), '')

        self.during('capture', move_on)
        self.assertEqual(self.answer('June 2027', CAL, key='first'), {'outcome': 'already_handled'})
        self.assertEqual(str(self.held(project, 'playdate')), '2027-06-01')
        self.assertEqual(self.answer('June 2027', CAL, key='first'), {'outcome': 'already_handled'})
        self.assertIsNone(self.held(project, 'session_limits'))

    def test_a_tap_pushed_twice_writes_once(self) -> None:
        self.created()
        self.tap_card('Skip', OWN)
        data = next(b['payload'] for b in self.card()[1] if b['text'] == 'Referral')
        self.tap_card('Referral', OWN, data=data, key='same')
        writes = len([r for r in self.notion.requests if r.method == 'PATCH'])
        self.tap_card('', OWN, data=data, key='same')
        self.tap_card('', OWN, data=data, key='other')
        self.assertEqual(len([r for r in self.notion.requests if r.method == 'PATCH']), writes)


class CloseRaceTests(AskCase):
    """The move is taken back, by the worker's `crm.ask` job, while the server changes the same card."""

    def moved(self) -> tuple[str, str]:
        """An Onboarding Lead moved by Ada, who is asked, and the move's action."""
        project = self.lead('Night Ferry', 'Proposal Made', owner=BEN)
        return project, self.move(project, 'Onboarding')['result']['action']

    def take_back(self, action: str) -> None:
        self.undo_verb(action)  # it runs the worker's jobs

    def assert_closed_with(self, *buttons: str) -> None:
        self.assertIn('stopped asking', self.text())
        self.assertEqual(self.buttons(), list(buttons))
        self.assertFalse(self.asks())

    def test_a_close_during_a_write_keeps_the_undo_of_the_answer(self) -> None:
        project, action = self.moved()
        self.during('capture', lambda: self.take_back(action))
        self.assertEqual(self.answer('5 June 2027', ADA), {'outcome': 'saved'})
        self.assert_closed_with('Undo Playdate')
        self.tap_card('Undo Playdate', ADA)
        self.assertIsNone(self.held(project, 'playdate'))

    def test_a_close_during_a_write_that_fails_offers_no_try_again(self) -> None:
        _, action = self.moved()
        self.notion.fail_next(500, after=1)
        self.during('capture', lambda: self.take_back(action))
        self.answer('5 June 2027', ADA)
        self.assert_closed_with()

    def test_an_answer_saved_while_the_worker_closes_is_kept_and_the_card_closes(self) -> None:
        project, action = self.moved()
        real = CrmCards.show

        def late(*args: Any) -> int | None:
            if args[2].get('closed'):
                patched.stop()
                self.type('5 June 2027', ADA)  # after the worker read the card, before it shows it closed
            return real(*args)

        patched = unittest.mock.patch.object(CrmCards, 'show', late)
        patched.start()
        self.addCleanup(unittest.mock.patch.stopall)
        self.take_back(action)
        self.assertEqual(str(self.held(project, 'playdate')), '2027-06-05')
        self.assert_closed_with('Undo Playdate')

    def test_a_close_before_an_answer_is_recorded_keeps_none_of_its_text(self) -> None:
        _, action = self.moved()
        self.tap_card('Skip', ADA)
        self.during('read', lambda: self.take_back(action))
        with unittest.mock.patch('t6.studios.fields.update_row') as sent:
            self.type('Two rooms at most', ADA)
        sent.assert_not_called()
        self.assertIn('stopped asking', self.text())
        with self.registry._transaction() as db:
            self.assertNotIn('Two rooms', '\n'.join(db.iterdump()))

    def test_a_close_that_read_the_card_before_an_answer_the_server_died_on_keeps_none_of_its_text(self) -> None:
        _, action = self.moved()
        self.tap_card('Skip', ADA)
        real = CrmCards.show

        def late(*args: Any) -> int | None:
            if args[2].get('closed'):
                patched.stop()
                self.dies_during(lambda: self.type('Two rooms at most', ADA))
            return real(*args)

        patched = unittest.mock.patch.object(CrmCards, 'show', late)
        patched.start()
        self.addCleanup(unittest.mock.patch.stopall)
        self.take_back(action)
        self.assertIn('stopped asking', self.text())
        with self.registry._transaction() as db:
            self.assertNotIn('Two rooms', '\n'.join(db.iterdump()))

    def test_a_close_during_an_undo_keeps_the_card_closed(self) -> None:
        project, action = self.moved()
        self.answer('5 June 2027', ADA)
        self.during('undo', lambda: self.take_back(action))
        self.tap_card('Undo Playdate', ADA)
        self.assertIsNone(self.held(project, 'playdate'))
        self.assertIn('Undone.', self.text())
        self.assert_closed_with()

    def test_a_close_keeps_the_undo_of_an_answer_whose_reply_was_lost(self) -> None:
        project, action = self.moved()
        self.notion.lose_response_next(after=1)
        self.answer('5 June 2027', ADA)
        self.take_back(action)
        self.assert_closed_with('Undo Playdate')
        self.tap_card('Undo Playdate', ADA)
        self.assertIsNone(self.held(project, 'playdate'))


class LostAnswerTests(AskCase):
    """Notion saved an answer and its reply was lost."""

    def lost_lead_type(self) -> str:
        page = self.created()
        self.tap_card('Skip', OWN)
        self.notion.lose_response_next(after=1)
        self.tap_card('Referral', OWN)
        self.assertIn(NOT_SAVED, self.text())
        self.assertEqual(self.held(page, 'lead_type'), 'Referral')
        return page

    def test_try_again_keeps_an_edit_made_in_notion_meanwhile(self) -> None:
        page = self.lost_lead_type()
        self.notion.update_page(page, {'Lead Type': select('Inbound')})
        writes = self.writes()
        self.tap_card('Try again', OWN)
        self.assertEqual((self.held(page, 'lead_type'), self.writes()), ('Inbound', writes))
        self.assertIn('Changed in Notion', self.text())
        self.assertNotIn('Try again', self.buttons())
        self.assertNotIn('Saved: Lead Type', self.text())

    def test_try_again_finds_the_answer_saved_and_does_not_write_it_again(self) -> None:
        page = self.lost_lead_type()
        writes = self.writes()
        self.tap_card('Try again', OWN)
        self.assertEqual(self.writes(), writes)
        self.assertIn('Saved: Lead Type Referral.', self.text())
        self.tap_card('Undo Lead Type', OWN)
        self.assertIsNone(self.held(page, 'lead_type'))

    def test_skip_keeps_the_undo_of_an_answer_that_reached_notion(self) -> None:
        page = self.lost_lead_type()
        self.tap_card('Skip', OWN)
        self.assertIn('What type of Project', self.text())
        self.tap_card('Undo Lead Type', OWN)
        self.assertIsNone(self.held(page, 'lead_type'))

    def test_skip_after_a_write_that_did_not_reach_notion_saves_nothing(self) -> None:
        page = self.created()
        self.tap_card('Skip', OWN)
        self.notion.fail_next(500, after=1)
        self.tap_card('Referral', OWN)
        self.tap_card('Skip', OWN)
        self.assertIsNone(self.held(page, 'lead_type'))
        self.assertNotIn('Undo Lead Type', self.buttons())


    def test_the_text_of_an_answer_that_did_not_reach_notion_is_not_kept_after_skip(self) -> None:
        project = self.onboarding()
        self.tap_card('Skip', CAL)
        self.notion.fail_next(500, after=1)
        self.answer('Two rooms at most', CAL)
        self.assertIn(NOT_SAVED, self.text())
        self.tap_card('Skip', CAL)
        self.assertIsNone(self.held(project, 'session_limits'))
        with self.registry._transaction() as db:
            self.assertNotIn('Two rooms', '\n'.join(db.iterdump()))

    def test_the_text_of_an_answer_is_not_kept_when_notion_stays_silent(self) -> None:
        self.onboarding()
        self.tap_card('Skip', CAL)
        self.notion.fail_next(500, after=1)
        self.answer('Two rooms at most', CAL)
        self.assertIn(NOT_SAVED, self.text())
        self.silence()
        self.tap_card('Skip', CAL)
        with self.registry._transaction() as db:
            self.assertNotIn('Two rooms', '\n'.join(db.iterdump()))

    def test_a_refused_undo_leaves_no_try_again_for_an_answer_that_was_dropped(self) -> None:
        project = self.onboarding()
        self.answer('June 2027', CAL)
        self.notion.fail_next(500, after=1)
        self.answer('Two rooms at most', CAL)
        self.assertIn('Try again', self.buttons())
        self.notion.update_page(self.page(project), {'Playdate': date('2027-07-01')})
        self.tap_card('Undo Playdate', CAL)
        self.assertIn("I can't undo it", self.text())
        self.assertNotIn('Try again', self.buttons())
        self.assertEqual(self.answer('Two rooms at most', CAL, key='again'), {'outcome': 'saved'})
        self.assertEqual(self.held(project, 'session_limits'), 'Two rooms at most')

    def test_an_answer_after_the_server_died_offers_try_again_for_the_first_and_is_not_kept(self) -> None:
        project = self.onboarding()
        self.tap_card('Skip', CAL)
        self.dies_during(lambda: self.answer('Two rooms at most', CAL))
        self.answer('Three rooms at most', CAL, key='second')
        self.assertIn(NOT_SAVED, self.text())
        with self.registry._transaction() as db:
            self.assertNotIn('Three rooms', '\n'.join(db.iterdump()))
        self.tap_card('Try again', CAL)
        self.assertEqual(self.held(project, 'session_limits'), 'Two rooms at most')

    def test_a_tap_after_the_server_died_offers_try_again_for_the_first_answer(self) -> None:
        page = self.created()
        self.tap_card('Skip', OWN)
        self.dies_during(lambda: self.tap_card('Referral', OWN))
        self.tap_card('Inbound', OWN)
        self.assertIn(NOT_SAVED, self.text())
        self.tap_card('Try again', OWN)
        self.assertEqual(self.held(page, 'lead_type'), 'Referral')

    def test_the_text_of_an_answer_is_not_kept_after_skip_when_the_server_died_during_its_write(self) -> None:
        self.onboarding()
        self.tap_card('Skip', CAL)
        self.dies_during(lambda: self.answer('Two rooms at most', CAL))
        self.tap_card('Skip', CAL)
        with self.registry._transaction() as db:
            self.assertNotIn('Two rooms', '\n'.join(db.iterdump()))

    def test_a_credential_in_an_answer_is_withheld_before_it_is_kept_and_undo_still_works(self) -> None:
        project = self.onboarding()
        self.tap_card('Skip', CAL)
        self.notion.fail_next(500, after=1)
        self.answer('Two rooms. password: kite-4471', CAL)
        self.assertIn('Try again', self.buttons())  # the answer waits on the card
        with self.registry._transaction() as db:
            self.assertNotIn('kite-4471', '\n'.join(db.iterdump()))
        self.tap_card('Try again', CAL)
        self.assertIn('Two rooms.', self.held(project, 'session_limits'))
        self.assertNotIn('kite-4471', self.held(project, 'session_limits'))
        self.tap_card('Undo Session limits', CAL)
        self.assertIsNone(self.held(project, 'session_limits'))

    def test_the_text_of_an_answer_refused_for_a_newer_edit_is_not_kept(self) -> None:
        project = self.onboarding()
        self.tap_card('Skip', CAL)
        self.notion.lose_response_next(after=1)
        self.answer('Two rooms at most', CAL)
        self.notion.update_page(self.page(project), {'Session Limits': rich_text('Ask first')})
        self.tap_card('Try again', CAL)
        self.assertIn('Changed in Notion', self.text())
        with self.registry._transaction() as db:
            self.assertNotIn('Two rooms', '\n'.join(db.iterdump()))


class MoveUndoTests(AskCase):
    def test_undo_of_a_move_closes_the_question_card(self) -> None:
        project = self.lead('Night Ferry', 'Proposal Made', owner=BEN)
        self.command('leads', CAL, 'night')
        self.tap_card('Move to Onboarding', CAL)
        ask_ref = self.cards_sent()[-1]
        data = next(b['payload'] for _, payload in reversed(self.gateway.calls) for row in payload['buttons'] for b in row if b['text'] == 'Undo')
        self.push({'data': data, 'chat': TELEGRAM[CAL], 'message_id': 1000 + self.cards_sent()[0]}, TELEGRAM[CAL])
        self.drain()
        self.assertEqual(self.status(project), 'opt-prop')
        closed = next(payload for path, payload in reversed(self.gateway.calls) if path == '/edit' and payload['message_ref'] == ask_ref)
        self.assertIn("The move was taken back, so I've stopped asking.", closed['text'])
        self.assertEqual((closed['buttons'], closed['expects_answer']), ([], False))
        self.assertEqual(self.answer('June 2027', CAL, ref=ask_ref), {'outcome': 'rejected'})

    def test_undo_by_the_verb_closes_it_too(self) -> None:
        project = self.lead('Night Ferry')
        action = self.move(project, 'Lost')['result']['action']
        self.undo_verb(action)
        self.assertIn('stopped asking', self.text())

    def test_a_move_undone_before_the_card_is_opened_sends_none(self) -> None:
        project = self.lead('Night Ferry')
        action = self.move(project, 'Lost', drain=False)['result']['action']
        with unittest.mock.patch.dict(os.environ, {'T6_CRM_CARDS': '1'}):
            self.call('/v1/lead/undo', {'action': action, 'idempotency_key': 'u'})
        self.drain()
        self.assertEqual(self.asked(), [])


class VerbTests(AskCase):
    def capture(self, project: str, field: str, value: str, key: str = 'c1') -> dict[str, Any]:
        with unittest.mock.patch.dict(os.environ, {**ASK_ENV, 'T6_CRM_CARDS': '1'}):
            return self.call('/v1/lead/capture', {'project': project, 'field': field, 'value': value, 'idempotency_key': key})

    def test_lead_capture_writes_once_and_lead_undo_takes_it_back(self) -> None:
        project = self.lead('Night Ferry')
        first = self.capture(project, 'playdate', 'June 2027')
        self.assertEqual(first['outcome'], 'done', first)
        self.assertIn('first day', first['result']['message'])
        self.assertEqual(self.capture(project, 'playdate', 'June 2027'), first)
        self.assertEqual(self.capture(project, 'playdate', 'July 2027')['rule'], 'idempotency_key')
        self.assertEqual(self.undo_verb(first['result']['action'])['outcome'], 'done')
        self.assertIsNone(self.held(project, 'playdate'))

    def test_lead_capture_tried_again_keeps_an_edit_made_in_notion_meanwhile(self) -> None:
        project = self.lead('Night Ferry')
        self.notion.lose_response_next(after=1)
        self.assertEqual(self.capture(project, 'eps', '6')['rule'], 'notion')
        self.notion.update_page(self.page(project), {'Eps': {'number': 10}})
        self.assertEqual(self.capture(project, 'eps', '6')['rule'], 'changed')
        self.assertEqual(self.held(project, 'eps'), 10)

    def both(self, project: str, path: str, *bodies: dict[str, Any]) -> list[dict[str, Any]]:
        """Send `bodies` to `path` at the same time, and set Eps to 10 in Notion straight after the first write of t6's own.

        Without a turn for each, all read Notion before any writes, and the rest go on while the first write is in flight.
        """
        real_read, real_update = CrmFields.read, update_row
        all_read, others_done, written = threading.Barrier(len(bodies)), threading.Event(), threading.Event()
        answers: list[dict[str, Any]] = []

        def read(*args: Any) -> Any:
            found = real_read(*args)
            if not written.is_set():
                with contextlib.suppress(threading.BrokenBarrierError):
                    all_read.wait(1)
            return found

        def update(*args: Any) -> Any:
            answer = real_update(*args)
            if not written.is_set():
                written.set()
                self.notion.update_page(self.page(project), {'Eps': {'number': 10}})
                others_done.wait(1)
            return answer

        def send(one: dict[str, Any]) -> None:
            answers.append(self.call(path, one))
            others_done.set()

        with unittest.mock.patch.dict(os.environ, {**ASK_ENV, 'T6_CRM_CARDS': '1'}), \
                unittest.mock.patch.object(CrmFields, 'read', read), unittest.mock.patch('t6.studios.fields.update_row', update):
            threads = [threading.Thread(target=send, args=(one,)) for one in bodies]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        return answers

    def test_two_lead_captures_at_once_with_one_key_write_once_and_keep_an_edit_made_in_notion(self) -> None:
        project = self.lead('Night Ferry')
        writes = self.writes()
        body = {'project': project, 'field': 'eps', 'value': '6', 'idempotency_key': 'c1'}
        first, second = self.both(project, '/v1/lead/capture', body, body)
        self.assertEqual(first['outcome'], 'done', first)
        self.assertEqual(second, first)
        self.assertEqual(self.writes(), writes + 1)
        self.assertEqual(self.held(project, 'eps'), 10)

    def test_two_undos_of_a_capture_at_once_write_once_and_keep_an_edit_made_in_notion(self) -> None:
        project = self.lead('Night Ferry')
        action = self.capture(project, 'eps', '6')['result']['action']
        writes = self.writes()
        first, second = self.both(project, '/v1/lead/undo', {'action': action, 'idempotency_key': 'u1'}, {'action': action, 'idempotency_key': 'u2'})
        self.assertEqual((first['outcome'], second['outcome']), ('done', 'done'), (first, second))
        self.assertEqual(self.writes(), writes + 1)
        self.assertEqual(self.held(project, 'eps'), 10)

    def test_lead_undo_is_refused_after_a_newer_capture_of_the_field_also_when_the_value_is_the_same_again(self) -> None:
        project = self.lead('Night Ferry', Eps={'number': 3})
        older = self.capture(project, 'eps', '4', 'c1')['result']['action']
        self.notion.update_page(self.page(project), {'Eps': {'number': 5}})
        newer = self.capture(project, 'eps', '4', 'c2')['result']['action']
        self.assertEqual(self.undo_verb(older)['rule'], 'changed')
        self.assertEqual(self.held(project, 'eps'), 4)
        self.assertEqual(self.undo_verb(newer, 'undo-2')['outcome'], 'done')
        self.assertEqual(self.held(project, 'eps'), 5)

    def test_lead_undo_is_refused_after_a_newer_capture_whose_answer_was_lost(self) -> None:
        project = self.lead('Night Ferry', Eps={'number': 3})
        older = self.capture(project, 'eps', '4', 'c1')['result']['action']
        self.notion.update_page(self.page(project), {'Eps': {'number': 5}})
        self.notion.lose_response_next(after=1)
        self.assertEqual(self.capture(project, 'eps', '4', 'c2')['rule'], 'notion')
        self.assertEqual(self.undo_verb(older)['rule'], 'changed')
        self.assertEqual(self.held(project, 'eps'), 4)

    def test_lead_undo_puts_back_the_owner_by_the_contact_page_in_use(self) -> None:
        project = self.lead('Night Ferry', owner=ADA)
        action = self.capture(project, 'lead_owner', DEE)['result']['action']
        now = str(self.notion.add_page('contacts', {'Name': title('Ada Staff')})['id'])
        self.registry.bind_entity('notion', now, T6Id.parse(ADA, EntityKind.PERSON), actor='setup')
        self.assertEqual(self.undo_verb(action)['outcome'], 'done')
        self.assertEqual([normalize_page_id(owner) for owner in self.held(project, 'lead_owner')], [normalize_page_id(now)])

    def test_lead_capture_with_the_same_key_after_the_contact_page_was_replaced_is_the_same_request(self) -> None:
        project = self.lead('Night Ferry')
        first = self.capture(project, 'lead_owner', DEE)
        now = str(self.notion.add_page('contacts', {'Name': title('Dee Staff')})['id'])
        self.registry.bind_entity('notion', now, T6Id.parse(DEE, EntityKind.PERSON), actor='setup')
        writes = self.writes()
        self.assertEqual(self.capture(project, 'lead_owner', DEE), first)
        self.assertEqual(self.writes(), writes)

    def test_a_value_that_undo_could_not_put_back_is_not_written_over(self) -> None:
        for field, column, value in (('lead_type', 'Lead Type', 'Referral'), ('lost_reason', 'Lost Reason', 'Price')):
            self.notion._data_sources['projects']['properties'][column]['select']['options'].append({'id': f'old-{field}', 'name': 'Old one'})
            properties: dict[str, Any] = {column: select('Old one')}
            project = self.lead(f'Night {field}', **properties)
            writes = self.writes()
            refused = self.capture(project, field, value, field)
            self.assertEqual((refused['outcome'], refused['rule']), ('refused', 'unknown_value'))
            self.assertIn('Change it in Notion', refused['reason'])
            self.assertEqual(self.writes(), writes)

    def test_undo_of_a_capture_that_changed_nothing_is_written_once_when_its_answer_was_lost(self) -> None:
        project = self.lead('Night Ferry', Eps={'number': 4})
        action = self.capture(project, 'eps', '4')['result']['action']
        self.notion.lose_response_next(after=1)
        self.assertEqual(self.undo_verb(action)['rule'], 'notion')
        self.assertEqual(self.undo_verb(action)['outcome'], 'done')
        sent = [r for r in self.notion.requests if r.method == 'PATCH' and b'"number":4' in r.content]
        self.assertEqual(len(sent), 2)  # the capture and one Undo; the sync of the T6 ID is not counted

    def test_captures_are_undone_step_by_step(self) -> None:
        project = self.lead('Night Ferry', Eps={'number': 3})
        first = self.capture(project, 'eps', '4', 'c1')['result']['action']
        second = self.capture(project, 'eps', '5', 'c2')['result']['action']
        self.assertEqual(self.undo_verb(first, 'u1')['rule'], 'changed')
        self.assertEqual(self.undo_verb(second, 'u2')['outcome'], 'done')
        self.assertEqual(self.undo_verb(first, 'u3')['outcome'], 'done')
        self.assertEqual(self.held(project, 'eps'), 3)

    def test_undos_of_two_captures_at_once_with_one_key_take_back_only_one(self) -> None:
        project = self.lead('Night Ferry')
        actions = [self.capture(project, field, value, key)['result']['action']
                   for field, value, key in (('eps', '6', 'c1'), ('session_limits', 'Two rooms', 'c2'))]
        writes = self.writes()
        answers = self.both(project, '/v1/lead/undo', *({'action': action, 'idempotency_key': 'u1'} for action in actions))
        self.assertEqual(sorted(answer.get('rule') or answer['outcome'] for answer in answers), ['done', 'idempotency_key'], answers)
        self.assertEqual(self.writes(), writes + 1)

    def test_lead_capture_tried_again_does_not_write_over_a_newer_capture_that_put_the_value_back(self) -> None:
        project = self.lead('Night Ferry', Eps={'number': 3})
        self.notion.lose_response_next(after=1)
        self.assertEqual(self.capture(project, 'eps', '4', 'c1')['rule'], 'notion')
        self.assertEqual(self.capture(project, 'eps', '3', 'c2')['outcome'], 'done')
        self.assertEqual(self.capture(project, 'eps', '4', 'c1')['rule'], 'changed')
        self.assertEqual(self.held(project, 'eps'), 3)

    def test_lead_capture_does_not_write_over_a_playdate_range(self) -> None:
        project = self.lead('Night Ferry', Playdate=date('2027-03-01', '2027-03-05'))
        self.assertEqual(self.capture(project, 'playdate', 'June 2027')['rule'], 'input')
        self.assertEqual(str(self.held(project, 'playdate')), '2027-03-01')

    def test_lead_capture_checks_the_range_on_the_read_that_keeps_the_value_before(self) -> None:
        project = self.lead('Night Ferry')
        start = len(self.notion.requests)
        self.assertEqual(self.capture(project, 'playdate', 'June 2027')['outcome'], 'done')
        page = self.page(project).replace('-', '')
        methods = [r.method for r in self.notion.requests[start:] if r.url.path.replace('-', '').endswith('/pages/' + page)]
        # A second read before the write could see a range that the check did not.
        self.assertEqual(methods[:methods.index('PATCH')], ['GET'])

    def test_lead_capture_refuses_the_key_of_a_move(self) -> None:
        project = self.lead('Night Ferry')
        self.assertEqual(self.move(project, 'Lost', key='shared')['outcome'], 'done')
        for field, value in (('playdate', 'June 2027'), ('eps', '2')):
            self.assertEqual(self.capture(project, field, value, 'shared')['rule'], 'idempotency_key')
        self.assertIsNone(self.held(project, 'playdate'))

    def test_lead_capture_reads_names_and_options_and_refuses_what_it_cannot(self) -> None:
        project = self.lead('Night Ferry')
        for number, (field, value) in enumerate((('lead_owner', 'dee'), ('project_type', 'film'), ('lead_type', 'referral'))):
            self.assertEqual(self.capture(project, field, value, f'k{number}')['outcome'], 'done')
        self.assertEqual((self.held(project, 'lead_owner'), self.held(project, 'project_type'), self.held(project, 'lead_type')),
                         ((self.contacts[DEE],), 'Film', 'Referral'))
        for number, (field, value) in enumerate((('eps', '0'), ('lead_owner', 'lead'), ('services', 'DIT'))):
            self.assertEqual(self.capture(project, field, value, f'r{number}')['rule'], 'input')


class OffTests(AskCase):
    def test_with_the_switch_unset_nothing_is_asked_and_the_verb_is_refused(self) -> None:
        self.boot({name: value for name, value in self.environ.items() if name != 'T6_CRM_CARDS'})
        self.created()
        self.notion_edit(self.lead('Night Ferry'), 'Lost')
        self.assertEqual(self.gateway.calls, [])
        with unittest.mock.patch.dict(os.environ):
            os.environ.pop('T6_CRM_CARDS', None)
            answer = self.call('/v1/lead/capture', {'project': 'x', 'field': 'eps', 'value': '1', 'idempotency_key': 'k'})
        self.assertEqual((answer['outcome'], answer['rule']), ('refused', 'crm_cards_off'))


class TrialTests(AskCase):
    def test_during_the_trial_only_the_trial_person_is_messaged(self) -> None:
        self.boot({**self.environ, 'T6_CRM_DM_TRIAL_PERSON_ID': CAL})
        self.notion_edit(self.lead('Night Ferry', owner=ADA), 'Lost')
        self.created()
        self.assertEqual([chat for chat, _ in self.asked()], [TELEGRAM[CAL], TELEGRAM[CAL]])


del MoveCase


if __name__ == '__main__':
    unittest.main()
