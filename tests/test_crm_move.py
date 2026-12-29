"""Move a Lead or start a Project from a CRM card or `lead move`, with Undo (#982).

The API with a temporary database and the fake Notion; the main worker writes the Status and reads the page-changed job."""
import os
import unittest
import unittest.mock
from datetime import datetime, timezone
from typing import Any

from crm_helper import ADA, BEN
from test_crm_cards import OWN
from test_crm_log_contact import CHANGED, LogCase
from test_server_app import NOTION_TOKEN, InProcess, notion_request
from t6.apps.server import Grant, ServerConfig, WebhookApp
from t6.apps.server.queue import JobQueue
from t6.apps.server.testing import FakeClock
from t6.apps.server.verbs import VerbAPI
from t6.apps.worker import QueueClient, Worker
from t6.apps.worker.crm_cards import CrmCardDelivery
from t6.apps.worker.gateway import GatewayClient
from t6.apps.worker.internal_queue import InternalJobQueue, InternalQueueClient
from t6.apps.worker.registry import RegistryClient
from t6.ids import EntityKind, T6Id
from t6.integrations.notion.edits import NotionEdits
from t6.integrations.notion.generated import ProjectsRow
from t6.integrations.notion.projection import ProjectProjection
from t6.integrations.notion.testing import select
from t6.persons.person import People
from t6.preview import PreviewTokens
from t6.studios.config import card_settings

STATUS_PROPERTY = str(ProjectsRow.notion_id('status')).encode()
IN_PROGRESS = 'aaa56a90-52ad-4d74-bd69-fa55b53fe1eb'
TVC_STATUS = 'd4eddd31-a547-4259-9c95-307394093966'
TVC_TYPE = '7c1cb1bd-b069-4c0c-9d95-b0c12b78df9a'
STATUSES = {'Leads': 'opt-leads', 'Negotiations': 'opt-neg', 'Proposal Made': 'opt-prop', 'Onboarding': 'opt-onb', 'Lost': 'opt-lost',
            '🚨 In-Progress': IN_PROGRESS, '📺 In-Progress TVC': TVC_STATUS, 'Standby': 'opt-standby'}
REPLACED = 'Replaced: the Status was changed in Notion, and theirs is kept.'
WORKER = 'worker-secret'


class MoveCase(LogCase):
    def setUp(self) -> None:
        self.events = 0
        super().setUp()
        properties = self.notion._data_sources['projects']['properties']
        properties['Status']['select']['options'] = [{'id': option, 'name': name} for name, option in STATUSES.items()]
        properties['Project Type']['select']['options'] = [{'id': TVC_TYPE, 'name': 'TVC'}, {'id': 'type-film', 'name': 'Film'}]
        self.registry.bind_entity('notion_user', 'user-1', T6Id.parse(BEN, EntityKind.PERSON), actor='setup')

    def start(self, environ: dict[str, str]) -> None:
        queue = JobQueue(str(self.tmp / 'cards-queue'))
        self.jobs = InternalJobQueue(self.registry, clock=lambda: self.now)
        settings = card_settings(environ)
        config = ServerConfig(notion_webhook_token=NOTION_TOKEN, grants=(
            Grant(WORKER, claim=frozenset({'main'}), submit=frozenset({'main'}), registry_read=True, registry_sync=True, actor='main-worker'),))
        self.app = WebhookApp(queue, config, registry=self.registry, inside=self.jobs, clock=lambda: self.now,
                              bills_on=settings.bills_on)
        self.api = VerbAPI(People(self.registry, PreviewTokens('test')), queue,
                           {'gateway-secret': 'gateway', 'ada-secret': ADA, 'ben-secret': BEN}, lambda _: self.notion.client(), self.app,
                           data_sources={name: name for name in ('projects', 'contacts', 'studios')}, crm_cards=settings)
        client = self.notion.client()
        self.addCleanup(client.close)
        projection = ProjectProjection(client, RegistryClient(InProcess(self.app), WORKER), 'projects')
        delivery = CrmCardDelivery(self.registry, GatewayClient(self.gateway, 'secret'), on=settings.on)
        handlers = {**projection.handlers(), **delivery.handlers(), 'chat.reply': self.reply, 'privacy_registry.rebuild': lambda job: None}
        self.worker = Worker(InternalQueueClient(self.jobs), 'main', handlers)  # work that starts inside T6
        self.webhooks = Worker(QueueClient(InProcess(self.app), WORKER), 'main', handlers)  # Notion's webhooks
        self.replies = []

    def lead(self, name: str, status: str = 'Leads', registered: str = '2026-11-01', owner: str | None = None, **more: Any) -> str:
        """As the live API reads it: every chosen option has its ID."""
        project = super().lead(name, status, registered, owner, **more)
        chosen = {'Status': select(status), **more}
        self.notion.update_page(self.page(project), chosen)
        NotionEdits(self.registry).projection(self.page(project), {'project_status': status}, record=True)  # the baseline t6 keeps
        return project

    def typed(self, name: str, project_type: str) -> str:
        """An Onboarding Lead with a Project Type."""
        project = self.lead(name, 'Onboarding')
        self.notion.update_page(self.page(project), {'Project Type': select(project_type)})
        return project

    def drain(self) -> None:
        while self.worker.run_once() or self.webhooks.run_once():
            pass

    def page(self, project: str) -> str:
        record = self.registry.get(project)
        assert record is not None and record.notion_page is not None
        return record.notion_page

    def status(self, project: str) -> str | None:
        found = self.notion.page(self.page(project))['properties']['Status']['select']
        return None if found is None else found['id']

    def status_writes(self, project: str) -> int:
        return sum(1 for request in self.notion.requests
                   if request.method == 'PATCH' and request.url.path.endswith(self.page(project)) and STATUS_PROPERTY in request.content)

    def history(self, project: str) -> list[tuple[Any, ...]]:
        with self.registry._transaction() as db:
            return db.execute('SELECT actor, field, from_value, to_value FROM project_stage_history WHERE project_id = ? ORDER BY id',
                              (project,)).fetchall()

    def notion_edit(self, project: str, status: str, editor: str = 'user-1', *, deliver: bool = True) -> None:
        """Somebody sets the Status in Notion, and (with `deliver`) Notion's webhook runs the page-changed job."""
        self.notion.client().update_page(self.page(project), {'properties': {'Status': {'select': {'name': status}}}})
        if deliver:
            self.webhook(project, editor)

    def webhook(self, project: str, editor: str = 'user-1') -> None:
        self.events += 1
        page = self.page(project)
        prop = self.notion.page(page)['properties']['Status']['id']
        event = {'id': f'edit-{self.events}', 'timestamp': datetime.fromtimestamp(self.now, timezone.utc).isoformat(),
                 'type': 'page.properties_updated', 'entity': {'id': page, 'type': 'page'},
                 'authors': [{'id': editor, 'name': 'Ben'}], 'data': {'updated_properties': [prop]}}
        self.assertEqual(self.app.public(notion_request(FakeClock(self.now), event)).status, 200)
        self.drain()

    def move(self, project: str, stage: str, key: str = 'move-1', secret: str = 'ada-secret', *, drain: bool = True) -> dict[str, Any]:
        with unittest.mock.patch.dict(os.environ, {'T6_CRM_CARDS': '1'}):
            answer = self.call('/v1/lead/move', {'project': project, 'stage': stage, 'idempotency_key': key}, secret)
        if drain:
            self.drain()
        return answer

    def undo_verb(self, action: str, key: str = 'undo-1') -> dict[str, Any]:
        with unittest.mock.patch.dict(os.environ, {'T6_CRM_CARDS': '1'}):
            answer = self.call('/v1/lead/undo', {'action': action, 'idempotency_key': key})
        self.drain()
        return answer

    def open_card(self, name: str = 'night') -> None:
        self.command('leads', ADA, name)


class VerbTests(MoveCase):
    def test_every_stage_lost_and_back_add_one_history_row_and_one_status_write(self) -> None:
        project = self.lead('Night Ferry', owner=ADA)
        route = ['Negotiations', 'Lost', 'Proposal Made', 'Onboarding', 'Leads', 'Lost', 'Leads']
        options = {'Negotiations': 'opt-neg', 'Lost': 'opt-lost', 'Proposal Made': 'opt-prop', 'Onboarding': 'opt-onb', 'Leads': 'opt-leads'}
        before = 'Leads'
        for number, stage in enumerate(route):
            writes = self.status_writes(project)
            answer = self.move(project, stage, key=f'move-{number}')
            self.assertEqual(answer['outcome'], 'done', answer)
            self.assertEqual((self.status(project), self.status_writes(project) - writes), (options[stage], 1), stage)
            self.assertEqual(self.history(project)[-1], (ADA, 'crm_stage', before, stage))
            self.assertEqual(len(self.history(project)), number + 1)
            before = stage

    def test_the_same_key_moves_once_and_another_request_with_it_is_refused(self) -> None:
        project = self.lead('Night Ferry')
        first = self.move(project, 'Negotiations')
        self.assertEqual(self.move(project, 'Negotiations'), first)
        self.assertEqual((len(self.history(project)), self.status_writes(project)), (1, 1))
        self.assertEqual(self.move(project, 'Lost')['rule'], 'idempotency_key')

    def test_the_same_stage_an_unknown_stage_and_a_project_that_is_no_lead_are_refused(self) -> None:
        project = self.lead('Night Ferry')
        self.assertEqual(self.move(project, 'leads', key='a')['rule'], 'stage')
        self.assertEqual(self.move(project, 'Malayo Pa', key='b')['rule'], 'stage')
        running = self.lead('Running', 'Standby')
        self.assertEqual(self.move(running, 'Leads', key='c')['rule'], 'not_a_lead')
        self.assertEqual(self.history(project), [])

    def test_starting_a_tvc_gets_in_progress_tvc_and_a_blank_type_in_progress(self) -> None:
        tvc = self.typed('Soap Spot', 'TVC')
        blank = self.lead('Night Ferry', 'Onboarding')
        film = self.typed('Long Film', 'Film')
        for number, project in enumerate((tvc, blank, film)):
            self.assertEqual(self.move(project, 'In-Progress', key=f'k{number}')['outcome'], 'done')
        self.assertEqual([self.status(p) for p in (tvc, blank, film)], [TVC_STATUS, IN_PROGRESS, IN_PROGRESS])
        self.assertEqual(self.history(tvc), [(ADA, 'crm_stage', 'Onboarding', 'In-Progress')])

    def test_a_start_made_in_notion_gives_the_same_history(self) -> None:
        here, there = self.lead('Night Ferry', 'Onboarding'), self.lead('Glass Night', 'Onboarding')
        self.move(here, 'In-Progress', secret='ben-secret')
        self.notion_edit(there, '🚨 In-Progress')
        self.assertEqual(self.history(here), self.history(there))

    def test_the_page_changed_job_for_our_own_write_adds_nothing(self) -> None:
        project = self.lead('Night Ferry')
        self.move(project, 'Negotiations')
        rows = self.history(project)
        self.webhook(project, 'user-1')
        self.webhook(project, 'somebody-unknown')
        self.assertEqual(self.history(project), rows)
        self.assertEqual(self.registry.review_items(), ())

    def test_a_status_changed_in_notion_before_the_write_is_kept(self) -> None:
        for number, deliver in enumerate((True, False)):
            project = self.lead(f'Show {number}')
            self.move(project, 'Negotiations', key=f'k{number}', drain=False)
            self.notion.client().update_page(self.page(project), {'properties': {'Status': {'select': {'name': 'Proposal Made'}}}})
            if deliver:  # their page-changed job runs before our write
                self.jobs_first_webhook(project)
            else:
                self.drain()
                self.webhook(project)
            self.assertEqual(self.status(project), 'opt-prop', deliver)
            self.assertEqual(self.history(project)[-1][3], 'Proposal Made', deliver)
            self.assertEqual([row[3] for row in self.history(project)], ['Negotiations', 'Proposal Made'], deliver)

    def test_a_status_changed_in_notion_before_the_tap_is_kept(self) -> None:
        for number, status in enumerate(('Proposal Made', 'Standby', '🚨 In-Progress')):
            for moved_before in (False, True):
                project = self.lead(f'Show {number}{moved_before}')
                if moved_before:  # t6 already has stage history for it
                    self.move(project, 'Onboarding', key=f'first-{number}')
                rows = self.history(project)
                self.notion_edit(project, status, deliver=False)
                refused = self.move(project, 'Negotiations', key=f'k{number}{moved_before}')
                self.assertEqual((refused['outcome'], refused['rule'], refused['reason']), ('refused', 'replaced', REPLACED), status)
                self.assertEqual((self.status(project), self.history(project)), (STATUSES[status], rows), status)

    def test_a_renamed_status_option_is_no_change_made_in_notion(self) -> None:
        project = self.lead('Night Ferry')
        self.move(project, 'Negotiations', key='a')
        self.rename('Negotiations', 'Talks')
        self.assertEqual(self.move(project, 'Lost', key='b')['outcome'], 'done')
        self.assertEqual(self.status(project), 'opt-lost')

    def rename(self, name: str, new: str) -> None:
        """Rename a Status option; its ID and the pages that show it keep it."""
        options = self.notion._data_sources['projects']['properties']['Status']['select']['options']
        option = next(o for o in options if o['name'] == name)
        option['name'] = new
        for page in self.notion._pages.values():
            chosen = (page['properties'].get('Status') or {}).get('select')
            if chosen and chosen.get('id') == option['id']:
                chosen['name'] = new

    def edited_by(self, project: str, user: str) -> None:
        """What the live API says about who changed the page last."""
        self.notion._pages[self.notion._page_key(self.page(project))]['last_edited_by'] = {'object': 'user', 'id': user}

    def test_a_start_made_in_notion_while_a_move_waits_is_a_normal_start_by_its_editor(self) -> None:
        for number, option in enumerate(('🚨 In-Progress', '📺 In-Progress TVC')):
            project = self.lead(f'Show {number}')
            self.move(project, 'Negotiations', key=f'k{number}', drain=False)
            self.notion_edit(project, option, deliver=False)
            self.edited_by(project, 'user-1')
            self.drain()
            self.webhook(project)
            self.assertEqual(self.history(project), [(ADA, 'crm_stage', 'Leads', 'Negotiations'),
                                                     (BEN, 'crm_stage', 'Negotiations', 'In-Progress')], option)
            self.assertEqual((self.status(project), self.registry.review_items()), (STATUSES[option], ()), option)

    def test_the_same_start_in_notion_while_ours_waits_adds_no_second_start(self) -> None:
        for number, (option, webhook_first) in enumerate((('🚨 In-Progress', True), ('📺 In-Progress TVC', True),
                                                          ('📺 In-Progress TVC', False))):
            project = self.lead(f'Show {number}', 'Onboarding')
            self.move(project, 'In-Progress', key=f'k{number}', drain=False)
            self.notion.client().update_page(self.page(project), {'properties': {'Status': {'select': {'name': option}}}})
            if webhook_first:
                self.jobs_first_webhook(project)
            else:
                self.drain()
                self.webhook(project)
            self.assertEqual(self.history(project), [(ADA, 'crm_stage', 'Onboarding', 'In-Progress')], (option, webhook_first))
            self.assertEqual(self.registry.review_items(), (), (option, webhook_first))

    def test_a_start_is_known_by_its_option_id_also_when_renamed(self) -> None:
        project = self.lead('Night Ferry')
        self.rename('🚨 In-Progress', 'Running')
        self.move(project, 'Negotiations', drain=False)
        self.notion_edit(project, 'Running', deliver=False)
        self.drain()
        self.assertEqual(self.history(project)[-1][2:], ('Negotiations', 'In-Progress'))

    def jobs_first_webhook(self, project: str) -> None:
        with self.jobs._within(None) as db:  # hold our write back until theirs has been read
            db.execute("UPDATE internal_jobs SET run_at = run_at + 60 WHERE kind = 'project.status_sync'")
        self.webhook(project)
        self.now += 120
        self.drain()

    def test_a_start_replaced_by_notion_leaves_no_start(self) -> None:
        project = self.lead('Night Ferry', 'Onboarding')
        self.move(project, 'In-Progress', drain=False)
        self.notion_edit(project, 'Standby', 'somebody-unknown', deliver=False)
        self.drain()
        self.assertEqual(self.status(project), 'opt-standby')
        self.assertEqual(self.history(project)[-1][2:], ('In-Progress', 'Onboarding'))

    def test_undo_restores_the_stage_and_the_status(self) -> None:
        project = self.lead('Night Ferry', 'Onboarding', registered='2026-11-01')
        action = self.move(project, 'In-Progress')['result']['action']
        self.assertEqual(self.undo_verb(action)['outcome'], 'done')
        self.assertEqual((self.status(project), self.history(project)[-1][2:]), ('opt-onb', ('In-Progress', 'Onboarding')))
        self.assertEqual(self.days_since_contact(project), 30)  # a move taken back is not a contact
        self.assertEqual(self.undo_verb(action, 'undo-2')['outcome'], 'done')
        self.assertEqual(len(self.history(project)), 2)

    def test_undo_before_the_status_is_written_leaves_the_earlier_status(self) -> None:
        project = self.lead('Night Ferry')
        action = self.move(project, 'Negotiations', drain=False)['result']['action']
        self.assertEqual(self.undo_verb(action)['outcome'], 'done')
        self.assertEqual((self.status(project), self.history(project)[-1][3]), ('opt-leads', 'Leads'))

    def test_two_moves_waiting_for_the_worker_end_at_the_last(self) -> None:
        project = self.lead('Night Ferry')
        self.move(project, 'Negotiations', key='a', drain=False)
        self.move(project, 'Proposal Made', key='b')
        self.assertEqual(self.status(project), 'opt-prop')
        self.assertEqual([row[3] for row in self.history(project)], ['Negotiations', 'Proposal Made'])

    def test_undo_of_the_second_of_two_waiting_moves_leaves_the_status_of_the_first(self) -> None:
        project = self.lead('Night Ferry')
        self.move(project, 'Negotiations', key='a', drain=False)
        action = self.move(project, 'Proposal Made', key='b', drain=False)['result']['action']
        self.assertEqual(self.undo_verb(action)['outcome'], 'done')
        self.assertEqual((self.status(project), self.history(project)[-1][2:]), ('opt-neg', ('Proposal Made', 'Negotiations')))

    def test_undo_is_refused_after_a_later_edit_in_notion(self) -> None:
        for number, (status, editor, deliver) in enumerate((('Proposal Made', 'user-1', True), ('Standby', 'user-1', True),
                                                            ('Proposal Made', 'user-1', False))):
            project = self.lead(f'Show {number}')
            action = self.move(project, 'Negotiations', key=f'k{number}')['result']['action']
            self.notion_edit(project, status, editor, deliver=deliver)
            refused = self.undo_verb(action, f'u{number}')
            self.assertEqual((refused['outcome'], refused['reason']), ('refused', CHANGED), status)
            self.assertEqual(self.status(project), STATUSES[status])

    def test_undo_is_refused_after_a_newer_move(self) -> None:
        project = self.lead('Night Ferry')
        action = self.move(project, 'Negotiations', key='a')['result']['action']
        self.move(project, 'Leads', key='b')
        self.assertEqual(self.undo_verb(action)['reason'], CHANGED)


class CardTests(MoveCase):
    def setUp(self) -> None:
        super().setUp()
        self.project_id = self.lead('Night Ferry', owner=ADA)

    def test_the_card_offers_the_next_stage_first_and_more_offers_the_rest(self) -> None:
        self.open_card()
        self.assertEqual(self.buttons(), ['Move to Negotiations', 'More', 'Log contact'])
        self.press('More', ADA)
        self.assertEqual(self.buttons(), ['Move to Proposal Made', 'Move to Onboarding', 'Move to In-Progress', 'Move to Lost', 'Back'])
        self.press('Back', ADA)
        self.assertEqual(self.buttons()[0], 'Move to Negotiations')

    def test_the_next_stage_of_onboarding_is_in_progress(self) -> None:
        self.lead('Glass Gate', 'Onboarding')
        self.open_card('gate')
        self.assertEqual(self.buttons()[0], 'Move to In-Progress')
        self.press('More', ADA)
        self.assertNotIn('Move to In-Progress', self.buttons())

    def test_one_tap_moves_and_undo_puts_it_back(self) -> None:
        self.open_card()
        data = self.card()[1][0]['payload']
        self.assertEqual(self.press('', ADA, data=data, key='tap-1'), {'outcome': 'shown'})
        self.assertEqual(self.press('', ADA, data=data, key='tap-1'), {'outcome': 'shown'})
        self.assertEqual(self.press('', ADA, data=data, key='tap-2'), {'outcome': 'already_handled'})
        self.assertEqual(self.card()[0], 'Moved <b>Night Ferry</b> from Leads to Negotiations.')
        self.assertEqual(self.buttons(), ['Undo'])
        self.assertEqual((self.status(self.project_id), self.history(self.project_id)), ('opt-neg', [(ADA, 'crm_stage', 'Leads', 'Negotiations')]))
        self.press('Undo', ADA)
        self.assertEqual(self.card()[0], 'Moved <b>Night Ferry</b> from Leads to Negotiations.\n\nUndone.')
        self.assertEqual((self.status(self.project_id), self.history(self.project_id)[-1][3]), ('opt-leads', 'Leads'))

    def test_the_card_says_that_the_move_was_replaced(self) -> None:
        self.open_card()
        with unittest.mock.patch.object(self.worker, 'run_once', lambda: False):
            self.press('Move to', ADA)
        self.notion_edit(self.project_id, 'Proposal Made', deliver=False)
        self.drain()
        self.assertEqual(self.card()[0], f'Moved <b>Night Ferry</b> from Leads to Negotiations.\n\n{REPLACED}')
        self.assertEqual(self.buttons(), [])

    def test_a_tap_after_an_unread_change_in_notion_moves_nothing_and_says_so(self) -> None:
        self.open_card()
        self.notion_edit(self.project_id, 'Proposal Made', deliver=False)
        self.press('Move to', ADA)
        self.assertEqual(self.card()[0], f'<b>Night Ferry</b>\n{REPLACED}')
        self.assertEqual((self.buttons(), self.history(self.project_id), self.status(self.project_id)), ([], [], 'opt-prop'))

    def test_a_tap_by_somebody_else_moves_nothing(self) -> None:
        self.open_card()
        for person in (BEN, OWN):
            self.assertEqual(self.press('Move to', person), {'outcome': 'rejected'})
        self.assertEqual(self.history(self.project_id), [])


class SwitchOffTests(MoveCase):
    ENVIRON = {'T6_CRM_POST_PRODUCER_TELEGRAM_IDS': '703'}

    def test_with_the_switch_off_lead_move_is_refused(self) -> None:
        project = self.lead('Night Ferry', owner=ADA)
        with unittest.mock.patch.dict(os.environ, {'T6_CRM_CARDS': ''}):
            refused = self.call('/v1/lead/move', {'project': project, 'stage': 'Lost', 'idempotency_key': 'k'})
        self.assertEqual((refused['outcome'], refused['rule']), ('refused', 'crm_cards_off'))
        self.assertEqual((self.history(project), self.status(project)), ([], 'opt-leads'))


if __name__ == '__main__':
    unittest.main()
