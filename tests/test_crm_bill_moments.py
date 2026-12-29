"""Bills appear by themselves from the Status and the production Stage (#991). Names and payment periods are made up.

The API with a temporary database and the fake Notion, as in the move tests."""
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest.mock import patch

from crm_helper import ADA, BEN, manila
from test_crm_move import MoveCase
from test_server_app import notion_request
from t6.apps.server.testing import FakeClock
from t6.integrations.notion.generated import ProjectsRow
from t6.studios.bill_import import load
from t6.studios.bills import Bills

DAYS = '9'  # a made-up payment period
STAGES = {'Grading': 'opt-grading', 'Locked': 'PJZ<', 'Online': 'G`Pl', 'Quality Control': '\\MKw', 'Mastering': 'Hn{P',
          'Festival Rounds': '6c657ba4-b894-4ad3-9f26-ae4049963279', 'Archiving': 'eaS\\',
          'Waiting for Payment': '2d4eaadc-4602-4165-992c-a8d61341fd7f', 'For Drives Turnover': '3244d87f-9f88-4521-8400-7727a3f0c53f'}
NONE = ('waiting', None)
BOTH_WAIT = {'picture_lock': NONE, 'final_delivery': NONE}


class MomentCase(MoveCase):
    ENVIRON = {'T6_CRM_CARDS': '1', 'T6_CRM_BILL_PAYMENT_DAYS': DAYS, 'T6_CRM_POST_PRODUCER_TELEGRAM_IDS': '703'}

    def setUp(self) -> None:
        env = patch.dict(os.environ, {'T6_CRM_CARDS': '', 'T6_CRM_BILL_PAYMENT_DAYS': '', **self.ENVIRON})
        env.start()
        self.addCleanup(env.stop)
        super().setUp()
        self.now = manila('2026-12-01T10:00')
        stage = self.notion._data_sources['projects']['properties']['Stage']
        stage['select']['options'] = [{'id': option, 'name': name} for name, option in STAGES.items()]

    def bills(self, project: str) -> dict[str, tuple[str, str | None]]:
        """Kind to (state, due date), removed bills left out."""
        with self.registry._transaction() as db:
            rows = db.execute("SELECT kind, state, due FROM crm_bill_versions v WHERE project_id = ? AND revision = "
                              "(SELECT MAX(revision) FROM crm_bill_versions n WHERE n.bill_id = v.bill_id) AND state != 'removed'",
                              (project,)).fetchall()
        self.assertEqual(len(rows), len({row[0] for row in rows}), 'a kind was added twice')
        return {str(kind): (str(state), due) for kind, state, due in rows}

    def bill_versions(self) -> int:
        with self.registry._transaction() as db:
            return int(db.execute('SELECT COUNT(*) FROM crm_bill_versions').fetchone()[0])

    def due(self, day: str = '2026-12-01') -> tuple[str, str]:
        return 'to_send', day

    def set_stage(self, project: str, stage: str, *, deliver: bool = True) -> str:
        """Somebody sets the production Stage in Notion; returns the event ID of its webhook."""
        self.notion.client().update_page(self.page(project), {'properties': {'Stage': {'select': {'name': stage}}}})
        self.events += 1
        event = f'stage-{self.events}'
        if deliver:
            self.stage_webhook(project, event)
        return event

    def stage_webhook(self, project: str, event: str) -> None:
        page = self.page(project)
        prop = self.notion.page(page)['properties']['Stage']['id']
        body = {'id': event, 'timestamp': datetime.fromtimestamp(self.now, timezone.utc).isoformat(), 'type': 'page.properties_updated',
                'entity': {'id': page, 'type': 'page'}, 'authors': [{'id': 'user-1', 'name': 'Ben'}], 'data': {'updated_properties': [prop]}}
        self.assertEqual(self.app.public(notion_request(FakeClock(self.now), body)).status, 200)
        self.drain()

    def started(self, name: str = 'Night Ferry') -> str:
        """A Project whose three bills were added by the move to Onboarding."""
        project = self.lead(name, 'Proposal Made')
        self.assertEqual(self.move(project, 'Onboarding', key=name)['outcome'], 'done')
        return project


class DownPaymentTests(MomentCase):
    def test_a_move_to_onboarding_adds_all_three_and_only_the_down_payment_is_due(self) -> None:
        project = self.started()
        self.assertEqual(self.bills(project), {'down_payment': self.due(), **BOTH_WAIT})

    def test_a_lead_that_moves_straight_to_in_progress_or_tvc_gets_them_too(self) -> None:
        for number, project in enumerate((self.lead('Night Ferry'), self.typed('Soap Spot', 'TVC'))):
            self.move(project, 'In-Progress', key=f'k{number}')
            self.assertEqual(self.bills(project), {'down_payment': self.due(), **BOTH_WAIT})

    def test_a_move_to_any_other_stage_adds_none(self) -> None:
        project = self.lead('Night Ferry')
        for stage in ('Negotiations', 'Proposal Made', 'Lost', 'Leads'):
            self.move(project, stage, key=stage)
        self.assertEqual(self.bills(project), {})

    def test_a_move_from_telegram_and_one_from_notion_give_the_same_bills(self) -> None:
        for number, status in enumerate(('Onboarding', '🚨 In-Progress', '📺 In-Progress TVC')):
            here, there = self.lead(f'Here {number}', 'Proposal Made', owner=ADA), self.lead(f'Away {number}', 'Proposal Made')
            if status == 'Onboarding':
                self.command('leads', ADA, f'Here {number}')
                self.press('Move to Onboarding', ADA)
            else:
                if status.startswith('📺'):
                    self.notion.update_page(self.page(here), {'Project Type': {'type': 'select', 'select': {'name': 'TVC'}}})
                self.move(here, 'In-Progress', key=f'k{number}')
            self.notion_edit(there, status)
            self.assertEqual(self.bills(here), {'down_payment': self.due(), **BOTH_WAIT}, status)
            self.assertEqual(self.bills(there), self.bills(here), status)

    def test_a_lead_started_from_standby_in_notion_gets_them(self) -> None:
        unrecorded, recorded = self.lead('Night Ferry', 'Proposal Made'), self.lead('Glass Gate', 'Negotiations')
        self.notion_edit(recorded, 'Proposal Made')
        for project in (unrecorded, recorded):
            self.notion_edit(project, 'Standby')
            self.notion_edit(project, '🚨 In-Progress')
            self.assertEqual(self.bills(project), {'down_payment': self.due(), **BOTH_WAIT})

    def test_a_running_project_resumed_from_standby_in_notion_gets_none(self) -> None:
        project = self.lead('Running', '🚨 In-Progress')
        self.notion_edit(project, 'Standby')
        self.notion_edit(project, '🚨 In-Progress')
        self.assertEqual(self.bills(project), {})

    def started_before_stages_were_recorded(self, name: str = 'Night Ferry') -> str:
        """A Lead started from Standby before #991: resumed, with its Status row in History and no stage recorded."""
        from t6.integrations.notion.edits import NotionEdits
        project = self.lead(name, 'Proposal Made')
        self.notion_edit(project, 'Standby')
        with patch.object(NotionEdits, '_record_stage'):
            self.notion_edit(project, '🚨 In-Progress')
        return project

    def test_a_project_started_from_standby_earlier_gets_none_when_paused_and_resumed(self) -> None:
        for operator in (False, True):  # the editor's `resume` is refused, then applied
            if operator:
                with self.registry._transaction() as db:
                    db.execute("INSERT INTO person_permissions VALUES (?, 'operator')", (BEN,))
            project = self.started_before_stages_were_recorded(f'Night Ferry {operator}')
            self.now += 86400
            self.notion_edit(project, 'Standby')
            self.notion_edit(project, '🚨 In-Progress')
            self.assertEqual(self.bills(project), {}, operator)

    def test_a_project_started_from_standby_earlier_gets_none_when_switched_to_tvc(self) -> None:
        project = self.started_before_stages_were_recorded()
        self.notion_edit(project, '📺 In-Progress TVC')
        self.assertEqual(self.bills(project), {})

    def test_a_page_created_at_onboarding_gets_them(self) -> None:
        page = str(self.notion.add_page('projects', {'Name': {'type': 'title', 'title': []}})['id'])
        from t6.integrations.notion.edits import NotionEdits
        made = NotionEdits(self.registry, bills_on=True).register_created_page(page, 'new-1', 'Onboarding', None, 'main-worker')
        self.assertEqual(self.bills(made['project_id']), {'down_payment': self.due(), **BOTH_WAIT})

    def test_back_and_forward_again_changes_nothing(self) -> None:
        project = self.started()
        versions = self.bill_versions()
        self.now += 3 * 86400
        for number, stage in enumerate(('Negotiations', 'Onboarding', 'In-Progress')):
            self.assertEqual(self.move(project, stage, key=f'm{number}')['outcome'], 'done')
        self.assertEqual((self.bills(project), self.bill_versions()), ({'down_payment': self.due(), **BOTH_WAIT}, versions))

    def test_back_and_forward_in_notion_changes_nothing(self) -> None:
        project = self.lead('Night Ferry', 'Proposal Made')
        self.notion_edit(project, 'Onboarding')
        self.assertEqual(self.bills(project), {'down_payment': self.due(), **BOTH_WAIT})
        versions = self.bill_versions()
        self.notion_edit(project, 'Proposal Made')
        self.notion_edit(project, 'Onboarding')
        self.assertEqual(self.bill_versions(), versions)

    def test_a_removed_bill_does_not_come_back(self) -> None:
        project = self.started()
        with self.registry._transaction() as db:
            (bill,) = db.execute("SELECT bill_id FROM crm_bill_versions WHERE kind = 'picture_lock'").fetchone()
        self.allow_billing(ADA)
        removed = self.call('/v1/bill/remove', {'bill': bill, 'revision': 1, 'idempotency_key': 'r'})
        self.assertEqual(removed['outcome'], 'done', removed)
        self.move(project, 'Negotiations', key='back')
        self.move(project, 'In-Progress', key='again')
        self.set_stage(project, 'Locked')
        self.assertEqual(sorted(self.bills(project)), ['down_payment', 'final_delivery'])

    def test_the_messages_that_confirm_a_move_say_nothing_about_bills(self) -> None:
        verb = self.move(self.lead('Glass Gate', 'Proposal Made'), 'Onboarding')
        self.assertEqual(verb['result']['message'], 'Moved to Onboarding.')
        self.lead('Night Ferry', 'Proposal Made', owner=ADA)
        self.open_card()
        self.press('Move to Onboarding', ADA)
        self.assertEqual((self.card()[0], self.buttons()), ('Moved <b>Night Ferry</b> from Proposal Made to Onboarding.', ['Undo']))


class StageTests(MomentCase):
    def test_locked_makes_the_picture_lock_bill_due(self) -> None:
        project = self.started()
        self.now = manila('2026-12-05T10:00')
        self.set_stage(project, 'Locked')
        self.assertEqual(self.bills(project), {'down_payment': self.due(), 'picture_lock': self.due('2026-12-05'), 'final_delivery': NONE})

    def test_a_skipped_locked_stage_still_makes_picture_lock_due(self) -> None:
        for number, stage in enumerate(('Online', 'Quality Control', 'Mastering', 'Festival Rounds', 'Archiving')):
            self.now = manila('2026-12-01T10:00')
            project = self.started(f'Show {number}')
            self.now = manila('2026-12-05T10:00')
            self.set_stage(project, stage)
            self.assertEqual(self.bills(project), {'down_payment': self.due(), 'picture_lock': self.due('2026-12-05'),
                                                   'final_delivery': NONE}, stage)

    def test_for_drives_turnover_or_waiting_for_payment_make_both_due(self) -> None:
        for number, stage in enumerate(('For Drives Turnover', 'Waiting for Payment')):
            self.now = manila('2026-12-01T10:00')
            project = self.started(f'Show {number}')
            self.now = manila('2026-12-05T10:00')
            self.set_stage(project, stage)
            self.assertEqual(self.bills(project), {'down_payment': self.due(), 'picture_lock': self.due('2026-12-05'),
                                                   'final_delivery': self.due('2026-12-05')}, stage)

    def test_a_stage_is_dated_only_the_first_time(self) -> None:
        project = self.started()
        self.set_stage(project, 'Locked')
        self.now = manila('2026-12-08T10:00')
        self.set_stage(project, 'Grading')
        self.set_stage(project, 'Locked')
        self.set_stage(project, 'For Drives Turnover')
        self.now = manila('2026-12-09T10:00')
        self.set_stage(project, 'Waiting for Payment')
        self.assertEqual(self.bills(project), {'down_payment': self.due(), 'picture_lock': self.due(),
                                               'final_delivery': self.due('2026-12-08')})

    def test_another_stage_dates_nothing(self) -> None:
        project = self.started()
        self.set_stage(project, 'Grading')
        self.assertEqual(self.bills(project), {'down_payment': self.due(), **BOTH_WAIT})

    def test_a_renamed_stage_option_is_read_by_its_id(self) -> None:
        project = self.started()
        options = self.notion._data_sources['projects']['properties']['Stage']['select']['options']
        next(o for o in options if o['id'] == STAGES['Locked'])['name'] = 'Frozen'
        self.set_stage(project, 'Frozen')
        self.assertEqual(self.bills(project)['picture_lock'], self.due())

    def test_a_repeated_page_changed_event_changes_nothing(self) -> None:
        project = self.started()
        event = self.set_stage(project, 'Locked')
        versions = self.bill_versions()
        self.now = manila('2026-12-08T10:00')
        self.stage_webhook(project, event)
        self.stage_webhook(project, 'another-event')
        self.assertEqual((self.bill_versions(), self.stage_rows(project)), (versions, [STAGES['Locked']]))

    def stage_rows(self, project: str) -> list[str]:
        with self.registry._transaction() as db:
            return [str(row[0]) for row in db.execute(
                'SELECT option_id FROM project_production_stage_history WHERE project_id = ? ORDER BY id', (project,))]

    def test_a_page_changed_job_for_another_property_reads_no_stage(self) -> None:
        project = self.started()
        self.set_stage(project, 'Locked', deliver=False)
        self.webhook(project)  # names the Status only
        self.assertEqual(self.bills(project)['picture_lock'], NONE)

    def test_a_stage_edit_alone_adds_no_bills(self) -> None:
        running, lead = self.lead('Running', '🚨 In-Progress'), self.lead('Night Ferry', 'Negotiations')
        for project in (running, lead):
            for stage in ('Locked', 'For Drives Turnover'):
                self.set_stage(project, stage)
            self.assertEqual(self.bills(project), {})

    def test_the_stage_is_read_from_the_property_of_the_schema(self) -> None:
        self.assertEqual(ProjectsRow.notion_id('stage'), '%3B%60%60B')


class ImportedBillTests(MomentCase):
    def test_a_later_move_and_stage_date_the_imported_bills_and_add_no_second_one(self) -> None:
        """#993: the named bills of the import file are the ones a Stage makes due."""
        project = self.lead('Night Ferry', 'Proposal Made')
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'bills.csv'
            path.write_text('project,bill,state,due_on,sent_on,paid_on,xero_invoice\n'
                            + ''.join(f'{project},{name},waiting,,,,\n' for name in ('Down payment', 'Picture lock', 'Final delivery')))
            self.assertTrue(load(path, Bills(self.registry), actor='test', apply=True)['applied'])
        self.move(project, 'Onboarding', key='go')
        self.set_stage(project, 'For Drives Turnover')
        self.assertEqual(self.bills(project), {'down_payment': self.due(), 'picture_lock': self.due(), 'final_delivery': self.due()})


class UndoTests(MomentCase):
    def moved(self) -> tuple[str, str]:
        project = self.lead('Night Ferry', 'Proposal Made')
        return project, self.move(project, 'Onboarding')['result']['action']

    def test_undo_removes_the_untouched_bills(self) -> None:
        project, action = self.moved()
        self.assertEqual(self.bills(project), {'down_payment': self.due(), **BOTH_WAIT})
        self.assertEqual(self.undo_verb(action)['outcome'], 'done')
        self.assertEqual(self.bills(project), {})
        versions = self.bill_versions()
        self.undo_verb(action, 'undo-2')
        self.assertEqual(self.bill_versions(), versions)

    def test_undo_keeps_a_bill_that_was_marked_sent(self) -> None:
        project, action = self.moved()
        self.allow_billing(ADA)
        with self.registry._transaction() as db:
            (bill,) = db.execute("SELECT bill_id FROM crm_bill_versions WHERE kind = 'down_payment'").fetchone()
        sent = self.call('/v1/bill/update', {'bill': bill, 'revision': 1, 'state': 'sent', 'idempotency_key': 's'})
        self.assertEqual(sent['outcome'], 'done', sent)
        self.undo_verb(action)
        self.assertEqual(self.bills(project), {'down_payment': ('sent', '2026-12-01')})
        self.move(project, 'Onboarding', key='again')
        self.assertEqual(self.bills(project), {'down_payment': ('sent', '2026-12-01'), **BOTH_WAIT})

    def test_a_later_real_move_adds_them_again(self) -> None:
        project, action = self.moved()
        self.undo_verb(action)
        self.move(project, 'Onboarding', key='again')
        self.assertEqual(self.bills(project), {'down_payment': self.due(), **BOTH_WAIT})

    def test_undo_removes_a_bill_that_only_the_stage_dated(self) -> None:
        project, action = self.moved()
        self.set_stage(project, 'Locked')
        self.assertEqual(self.bills(project)['picture_lock'], self.due())
        self.undo_verb(action)
        self.assertEqual(self.bills(project), {})

    def test_the_card_undo_removes_them_too(self) -> None:
        project = self.lead('Night Ferry', 'Proposal Made', owner=ADA)
        self.open_card()
        self.press('Move to Onboarding', ADA)
        self.assertEqual(self.bills(project), {'down_payment': self.due(), **BOTH_WAIT})
        self.press('Undo', ADA)
        self.assertEqual(self.bills(project), {})

    def test_undo_of_a_later_move_keeps_the_bills_of_the_earlier_one(self) -> None:
        project, _ = self.moved()
        action = self.move(project, 'In-Progress', key='start')['result']['action']
        self.undo_verb(action)
        self.assertEqual(self.bills(project), {'down_payment': self.due(), **BOTH_WAIT})

    def test_a_move_replaced_by_notion_leaves_no_bills(self) -> None:
        project = self.lead('Night Ferry', 'Proposal Made')
        self.move(project, 'Onboarding', drain=False)
        self.assertEqual(self.bills(project), {'down_payment': self.due(), **BOTH_WAIT})
        self.notion_edit(project, 'Standby', 'somebody-unknown', deliver=False)
        self.drain()
        self.assertEqual(self.bills(project), {})

    def test_a_move_replaced_by_a_start_in_notion_still_adds_them(self) -> None:
        project = self.lead('Night Ferry', 'Proposal Made')
        self.move(project, 'Lost', drain=False)
        self.notion_edit(project, 'Onboarding', deliver=False)
        self.drain()
        self.assertEqual(self.bills(project), {'down_payment': self.due(), **BOTH_WAIT})


class NoPeriodTests(MomentCase):
    ENVIRON = {'T6_CRM_CARDS': '1'}

    def test_without_a_payment_period_no_bill_is_added(self) -> None:
        here, there = self.lead('Night Ferry', 'Proposal Made'), self.lead('Glass Gate', 'Proposal Made')
        self.assertEqual(self.move(here, 'Onboarding')['outcome'], 'done')
        self.notion_edit(there, 'Onboarding')
        self.set_stage(here, 'Locked')
        self.assertEqual(self.bill_versions(), 0)


class SwitchOffTests(MomentCase):
    ENVIRON = {'T6_CRM_BILL_PAYMENT_DAYS': DAYS}

    def test_with_the_switch_off_an_edit_in_notion_adds_no_bill(self) -> None:
        project = self.lead('Night Ferry', 'Proposal Made')
        with patch.dict(os.environ, {'T6_CRM_CARDS': ''}):
            self.notion_edit(project, 'Onboarding')
            self.set_stage(project, 'Locked')
        self.assertEqual((self.bill_versions(), self.replies), (0, []))


if __name__ == '__main__':
    unittest.main()
