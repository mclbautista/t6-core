"""The fields the CRM questions fill in (t6-core #984): read and written by Notion ID, through `t6.studios.fields`. All names are made up."""
import json
import unittest
from datetime import date
from typing import Any

from crm_helper import ADA, CrmCase
from t6.domain import FULL_POST, LeadType, LostReason, Service
from t6.integrations.notion.generated import ProjectsRow
from t6.integrations.notion.schema import load_snapshot
from t6.integrations.notion.testing import FakeNotion
from t6.studios.actions import Actions
from t6.studios.entries import EntryRefused, Request
from t6.studios.fields import CrmFields, NotSaved, Option, Saved

PROJECTS = 'ds-projects'
SERVICES = 'Main T6 Services '


class SnapshotTests(unittest.TestCase):
    def test_the_snapshot_records_the_ids_written_on_the_notion_ticket(self) -> None:
        projects = load_snapshot()['databases']['projects']
        named = projects['named_options']
        self.assertEqual(named['lead_type']['property'], 'di%3Ab')
        self.assertEqual(named['lost_reason']['property'], 'TZX%7B')
        self.assertEqual(named['main_t6_services']['property'], 'LFMd')
        self.assertEqual(named['lead_type']['values']['FESTIVAL_OR_MARKET'], 'fbdd28a4-876d-42f1-ae84-021924ff4b60')
        self.assertEqual(named['lost_reason']['values']['WENT_QUIET'], '2f02c7e3-f887-480f-9105-5f82c0b404a0')
        self.assertEqual(named['main_t6_services']['values']['GRADING'], 'v;@I')
        self.assertEqual(named['main_t6_services']['values']['PROMO_EDITOR'], '13d740e0-598a-45a4-92e8-181fdb1fc341')
        self.assertEqual(ProjectsRow.notion_id('session_limits'), 'Pkgj')
        self.assertEqual(set(named['lead_type']['values']), {m.name for m in LeadType})
        self.assertEqual(set(named['lost_reason']['values']), {m.name for m in LostReason})
        self.assertEqual(set(named['main_t6_services']['values']), {m.name for m in Service})
        options = {p['name']: set(p.get('options', ())) for p in projects['properties']}
        for name, attribute in (('Lead Type', 'lead_type'), ('Lost Reason', 'lost_reason'), (SERVICES, 'main_t6_services')):
            self.assertLessEqual(set(named[attribute]['values'].values()), options[name])
        self.assertEqual(len(options[SERVICES]), 33)  # 24 new names and the 9 old ones

    def test_the_services_are_in_the_studios_order_and_full_post_is_the_first_eight(self) -> None:
        self.assertEqual([s.value for s in Service], [
            'Proxies', 'Offline Prep', 'Offline Edit', 'Online', 'Grading', 'Sound Post', 'Titles', 'Mastering', 'VFX', 'DCP', 'KDM',
            'Offline room only', 'Online room only', 'Grading room only', 'Sound room only', 'Trailer', 'Teaser', 'IMF',
            'Subtitle Encoding', 'Live Sound Recording', 'Music', 'DIT', 'Post Supervision', 'Promo Editor'])
        self.assertEqual(FULL_POST, tuple(Service)[:8])
        self.assertNotIn('Full post', [s.value for s in Service])


class FieldsCase(CrmCase):
    def setUp(self) -> None:
        super().setUp()
        self.notion = FakeNotion()
        self.notion.add_snapshot_data_source(PROJECTS, 'projects')
        self.drama = self.notion.add_option(PROJECTS, 'Project Type', 'Example Drama Series')
        self.page = self.notion.add_page(PROJECTS, {})['id']
        self.lead = self.project(self.page)
        client = self.notion.client()
        self.addCleanup(client.close)
        self.fields = CrmFields(client, self.registry)

    def write(self, changes: dict[str, Any], key: str = 'k1') -> Saved | NotSaved:
        return self.fields.write(self.lead, changes, actor=ADA, key=key)

    def saved(self, changes: dict[str, Any], key: str = 'k1') -> Saved:
        answer = self.write(changes, key)
        assert isinstance(answer, Saved), answer
        return answer

    def records(self) -> list[tuple[Any, ...]]:
        with self.registry._transaction() as db:
            return [(kind, actor, json.loads(before), json.loads(after))
                    for kind, actor, before, after in db.execute('SELECT kind, actor, before, after FROM crm_actions ORDER BY rowid')]

    def held(self, name: str) -> Any:
        prop = next(p for p in self.notion.page(self.page)['properties'].values()
                    if p['id'] == self.notion.client().retrieve_data_source(PROJECTS)['properties'][name]['id'])
        return prop[prop['type']]

    def patches(self) -> list[bytes]:
        return [r.content for r in self.notion.requests if r.method == 'PATCH']


ALL = {
    'lead_type': LeadType.REPEAT_CLIENT, 'lost_reason': LostReason.PRICE, 'session_limits': '40 hours of grading',
    'services': (Service.GRADING, Service.PROXIES), 'eps': 8, 'playdate': date(2027, 6, 1),
}


class ReadWriteTests(FieldsCase):
    def test_a_blank_page_reads_as_empty(self) -> None:
        facts = self.fields.read(self.lead)
        self.assertEqual((facts.lead_type, facts.lost_reason, facts.session_limits, facts.services, facts.eps, facts.playdate, facts.project_type),
                         (None, None, None, (), None, None, None))

    def test_each_field_writes_and_reads_back(self) -> None:
        self.saved({**ALL, 'project_type': self.drama})
        facts = self.fields.read(self.lead)
        self.assertEqual(facts.lead_type, LeadType.REPEAT_CLIENT)
        self.assertEqual(facts.lost_reason, LostReason.PRICE)
        self.assertEqual(facts.session_limits, '40 hours of grading')
        self.assertEqual(facts.services, (Service.PROXIES, Service.GRADING))
        self.assertEqual((facts.eps, facts.playdate), (8, date(2027, 6, 1)))
        self.assertEqual(facts.project_type, Option(self.drama, 'Example Drama Series'))

    def test_each_field_reads_and_writes_after_its_property_and_option_were_renamed(self) -> None:
        self.saved({**ALL, 'project_type': self.drama})
        for name, option, renamed in (('Lead Type', 'Repeat client', 'Returning'), ('Lost Reason', 'Price', 'Too dear'),
                                      (SERVICES, 'Grading', 'Colour'), ('Project Type', 'Example Drama Series', 'Drama Serial')):
            self.notion.rename_option(PROJECTS, name, option, renamed)
        for name in ('Lead Type', 'Lost Reason', SERVICES, 'Project Type', 'Session Limits', 'Eps', 'Playdate'):
            self.notion.rename_property(PROJECTS, name, f'{name} (renamed)')
        facts = self.fields.read(self.lead)
        self.assertEqual((facts.lead_type, facts.lost_reason, facts.services),
                         (LeadType.REPEAT_CLIENT, LostReason.PRICE, (Service.PROXIES, Service.GRADING)))
        self.assertEqual(facts.project_type, Option(self.drama, 'Drama Serial'))
        self.assertEqual((facts.session_limits, facts.eps, facts.playdate), ('40 hours of grading', 8, date(2027, 6, 1)))

        self.saved({**ALL, 'project_type': self.drama, 'eps': 9, 'session_limits': 'None agreed'}, 'k2')
        facts = self.fields.read(self.lead)
        self.assertEqual((facts.lead_type, facts.lost_reason, facts.services, facts.eps, facts.session_limits),
                         (LeadType.REPEAT_CLIENT, LostReason.PRICE, (Service.PROXIES, Service.GRADING), 9, 'None agreed'))
        self.assertEqual(self.held('Lead Type (renamed)')['name'], 'Returning')  # no new option under the old name
        self.assertEqual(self.notion.select_options(PROJECTS, f'{SERVICES} (renamed)').count('Grading'), 0)

    def test_a_write_can_clear_each_field(self) -> None:
        self.saved({**ALL, 'project_type': self.drama})
        self.saved({'lead_type': None, 'lost_reason': None, 'session_limits': None, 'services': (), 'eps': None, 'playdate': None,
                    'project_type': None}, 'k2')
        facts = self.fields.read(self.lead)
        self.assertEqual((facts.lead_type, facts.lost_reason, facts.session_limits, facts.services, facts.eps, facts.playdate, facts.project_type),
                         (None, None, None, (), None, None, None))


class OldServiceTests(FieldsCase):
    def old(self) -> None:
        self.notion.add_option(PROJECTS, SERVICES, 'Offline Preps')
        self.notion.add_option(PROJECTS, SERVICES, 'Grading')
        self.notion.update_page(self.page, {SERVICES: {'multi_select': [{'name': 'Offline Preps'}, {'name': 'Grading'}]}})

    def test_an_old_option_is_read_without_an_error(self) -> None:
        self.old()
        self.assertEqual(self.fields.read(self.lead).services, ('Offline Preps', Service.GRADING))

    def test_an_old_option_is_never_written(self) -> None:
        self.old()
        with self.assertRaises(EntryRefused):
            self.write({'services': ('Offline Preps',)})
        self.assertEqual(self.patches(), [])
        self.saved({'eps': 2}, 'k2')
        self.saved({'services': (Service.OFFLINE_PREP,)}, 'k3')
        self.assertNotIn(b'Offline Preps', b''.join(self.patches()))
        self.assertNotIn(b'42b3fc21-c79d-4068-b6ef-3659052a6a41', b''.join(self.patches()))
        self.assertEqual(self.records()[-1][2]['values'], {'services': ['Offline Preps', 'Grading']})


class RecordTests(FieldsCase):
    def test_a_write_keeps_the_value_before_and_after_of_what_it_changed(self) -> None:
        self.saved({'eps': 6, 'lead_type': LeadType.INBOUND})
        answer = self.saved({'eps': 8}, 'k2')
        self.assertEqual((answer.before, answer.after), ({'eps': 6}, {'eps': 8}))
        self.assertEqual(self.records()[-1], ('fields', ADA, {'project_id': self.lead, 'values': {'eps': 6}},
                                              {'project_id': self.lead, 'values': {'eps': 8}, 'saved': True}))

    def test_a_playdate_range_is_kept_whole_in_the_value_before(self) -> None:
        self.notion.update_page(self.page, {'Playdate': {'date': {'start': '2027-06-01', 'end': '2027-06-04'}}})
        self.assertEqual(self.saved({'playdate': date(2027, 7, 1)}).before, {'playdate': '2027-06-01', 'playdate_end': '2027-06-04'})

    def test_a_repeated_key_writes_nothing_more(self) -> None:
        first = self.saved({'eps': 6})
        self.notion.update_page(self.page, {'Eps': {'number': 10}})
        self.assertEqual(self.saved({'eps': 6}), first)
        self.assertEqual((self.held('Eps'), len(self.patches()), len(self.records())), (10, 1, 1))
        with self.assertRaises(EntryRefused):
            self.write({'eps': 7})

    def test_lead_undo_refuses_a_field_write_for_now(self) -> None:
        answer = self.saved({'eps': 6})
        with self.assertRaises(EntryRefused):
            Actions(self.registry).undo(answer.action_id, actor=ADA, source='api', request=Request('u1', '{}'))

    def test_an_unknown_project_or_field_is_refused(self) -> None:
        with self.assertRaises(EntryRefused):
            self.fields.write('t6n_' + '0' * 32, {'eps': 1}, actor=ADA, key='k1')
        with self.assertRaises(EntryRefused):
            self.write({'status': 'Leads'})


class NotSavedTests(FieldsCase):
    def test_a_write_notion_does_not_answer_is_reported_as_not_saved(self) -> None:
        self.notion.fail_next(503, after=1)  # the read before succeeds, the write fails
        self.assertIsInstance(self.write({'eps': 6}), NotSaved)

    def test_a_read_notion_does_not_answer_is_reported_as_not_saved(self) -> None:
        self.notion.time_out_next(times=10)
        self.assertIsInstance(self.write({'eps': 6}), NotSaved)
        self.assertEqual(self.records(), [])

    def test_a_refused_write_keeps_no_record(self) -> None:
        self.assertIsInstance(self.write({'project_type': 'no-such-option'}), NotSaved)
        self.assertEqual(self.records(), [])

    def test_trying_again_after_a_lost_answer_keeps_the_first_value_before(self) -> None:
        self.saved({'eps': 4})
        self.notion.lose_response_next(after=1)
        self.assertIsInstance(self.write({'eps': 6}, 'k2'), NotSaved)
        self.assertEqual(self.held('Eps'), 6)  # Notion did the write
        self.assertEqual(self.saved({'eps': 6}, 'k2').before, {'eps': 4})
        self.assertEqual(len(self.records()), 2)


if __name__ == '__main__':
    unittest.main()
