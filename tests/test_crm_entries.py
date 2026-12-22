"""CRM log entries through the API (t6-core #925): log, update, done, cancel, their history, and the DM buttons."""
import sqlite3
from datetime import date

from crm_helper import ADA, BEN, STALE, CrmCase, manila
from t6.studios.entries import database_log


class LogEntryTests(CrmCase):
    def test_a_logged_contact_is_an_entry_with_who_when_and_from_where(self) -> None:
        project = self.project()
        entry = self.done('log', {'project': project, 'kind': 'call', 'note': 'Synthetic note'})['entry']
        self.assertEqual({key: entry[key] for key in ('project_id', 'date', 'kind', 'note', 'link', 'by', 'remind_on', 'done', 'cancelled', 'revision')},
                         {'project_id': project, 'date': '2026-12-01', 'kind': 'call', 'note': 'Synthetic note', 'link': None, 'by': None,
                          'remind_on': None, 'done': False, 'cancelled': False, 'revision': 1})
        self.assertEqual(self.versions(entry['entry_id']), [(1, ADA, self.now, 'api', 'Synthetic note', 0, 0)])
        self.assertEqual(database_log(self.registry).last_contact(project, lambda _: date(2026, 11, 1)), date(2026, 12, 1))

    def test_last_contact_is_still_the_later_of_newest_entry_and_stage_change(self) -> None:
        project = self.project()
        self.done('log', {'project': project, 'kind': 'call', 'date': '2026-11-10'})
        self.assertEqual(database_log(self.registry).last_contact(project, lambda _: date(2026, 11, 20)), date(2026, 11, 20))
        self.assertEqual(database_log(self.registry).last_contact(project, lambda _: None), date(2026, 11, 10))

    def test_bad_input_is_refused_and_writes_nothing(self) -> None:
        project = self.project()
        for body, rule in (({'project': 'NOPE', 'kind': 'call'}, 'project'), ({'project': project, 'kind': 'lunch'}, 'kind'),
                           ({'project': project, 'kind': 'call', 'date': '01/12'}, 'date'),
                           ({'project': project, 'kind': 'quote', 'remind_on': 'soon'}, 'remind_on')):
            with self.subTest(body=body):
                answer = self.call('/v1/crm/log', body)
                self.assertEqual((answer['outcome'], answer['rule']), ('refused', rule))
        self.assertEqual(database_log(self.registry).by_project, {})

    def test_a_service_that_is_no_person_cannot_log(self) -> None:
        answer = self.call('/v1/crm/log', {'project': self.project(), 'kind': 'call'}, 'reports-secret')
        self.assertEqual((answer['outcome'], answer['rule']), ('refused', 'permission'))

    def test_a_retried_log_with_one_idempotency_key_adds_one_entry(self) -> None:
        body = {'project': self.project(), 'kind': 'call', 'idempotency_key': 'once'}
        self.assertEqual(self.done('log', body), self.done('log', body))
        self.assertEqual(len(next(iter(database_log(self.registry).by_project.values()))), 1)

    def test_an_update_adds_a_version_and_an_outdated_one_is_refused(self) -> None:
        project = self.project()
        entry = self.done('log', {'project': project, 'kind': 'call', 'note': 'first'})['entry']['entry_id']
        self.now = manila('2026-12-01T11:00')
        self.assertEqual(self.done('update', {'entry': entry, 'revision': 1, 'note': 'second'}, 'ben-secret')['entry']['revision'], 2)
        refused = self.call('/v1/crm/update', {'entry': entry, 'revision': 1, 'note': 'overwrite'})
        self.assertEqual((refused['outcome'], refused['reason']), ('refused', STALE))
        self.assertEqual([(v[0], v[1], v[4]) for v in self.versions(entry)], [(1, ADA, 'first'), (2, BEN, 'second')])

    def test_an_update_changes_only_what_is_sent_and_an_empty_text_clears(self) -> None:
        entry = self.done('log', {'project': self.project(), 'kind': 'quote', 'note': 'n', 'link': 'https://example.invalid/q',
                                  'remind_on': '2026-12-05'})['entry']['entry_id']
        changed = self.done('update', {'entry': entry, 'revision': 1, 'link': ''})['entry']
        self.assertEqual((changed['note'], changed['link'], changed['remind_on']), ('n', None, '2026-12-05'))

    def test_versions_are_append_only(self) -> None:
        entry = self.done('log', {'project': self.project(), 'kind': 'call'})['entry']['entry_id']
        for statement in ('UPDATE crm_log_versions SET note = 1', 'DELETE FROM crm_log_versions'):
            with self.subTest(statement), self.assertRaises(sqlite3.DatabaseError), self.registry._transaction() as db:
                db.execute(statement)
        self.assertEqual(len(self.versions(entry)), 1)

    def test_a_cancelled_entry_is_kept_but_no_longer_counts(self) -> None:
        project = self.project()
        entry = self.done('log', {'project': project, 'kind': 'call'})['entry']['entry_id']
        self.assertTrue(self.done('cancel', {'entry': entry, 'revision': 1})['entry']['cancelled'])
        self.assertEqual(database_log(self.registry).by_project, {})
        self.assertEqual([v[6] for v in self.versions(entry)], [0, 1])
        for verb, body in (('update', {'revision': 2, 'note': 'x'}), ('done', {})):
            answer = self.call('/v1/crm/' + verb, {'entry': entry, **body})
            self.assertEqual((answer['outcome'], answer['rule']), ('refused', 'cancelled'))
        listed = self.done('entries', {'project': project})['entries']
        self.assertEqual([(e['entry_id'], e['cancelled']) for e in listed], [(entry, True)])

    def test_done_and_undo_each_add_one_version_and_a_repeat_adds_none(self) -> None:
        entry = self.done('log', {'project': self.project(), 'kind': 'quote', 'remind_on': '2026-12-01'})['entry']['entry_id']
        self.assertTrue(self.done('done', {'entry': entry})['entry']['done'])
        self.done('done', {'entry': entry})
        self.assertFalse(self.done('done', {'entry': entry, 'undo': True})['entry']['done'])
        self.assertEqual([v[5] for v in self.versions(entry)], [0, 1, 0])
        self.assertEqual(self.call('/v1/crm/done', {'entry': 'crm_missing'})['rule'], 'entry')

    def test_a_retried_write_with_one_key_does_not_apply_again(self) -> None:
        entry = self.done('log', {'project': self.project(), 'kind': 'quote', 'remind_on': '2026-12-01'})['entry']['entry_id']
        finish = {'entry': entry, 'idempotency_key': 'finish'}
        first = self.done('done', finish)
        self.done('done', {'entry': entry, 'undo': True, 'idempotency_key': 'reopen'})
        self.assertEqual(self.done('done', finish), first)
        edit = {'entry': entry, 'revision': 3, 'note': 'edited', 'idempotency_key': 'edit'}
        changed = self.done('update', edit)
        self.assertEqual(self.done('update', edit), changed)
        cancel = {'entry': entry, 'revision': 4, 'idempotency_key': 'cancel'}
        self.assertEqual(self.done('cancel', cancel), self.done('cancel', cancel))
        self.assertEqual([(v[0], v[5], v[6]) for v in self.versions(entry)], [(1, 0, 0), (2, 1, 0), (3, 0, 0), (4, 0, 0), (5, 0, 1)])

    def test_a_key_reused_for_another_request_is_refused(self) -> None:
        project = self.project()
        entry = self.done('log', {'project': project, 'kind': 'call', 'idempotency_key': 'key'})['entry']['entry_id']
        for verb, body in (('log', {'project': project, 'kind': 'quote'}), ('update', {'entry': entry, 'revision': 1, 'note': 'x'}),
                           ('done', {'entry': entry}), ('cancel', {'entry': entry, 'revision': 1})):
            with self.subTest(verb):
                answer = self.call('/v1/crm/' + verb, {**body, 'idempotency_key': 'key'})
                self.assertEqual((answer['outcome'], answer['rule']), ('refused', 'idempotency_key'))
        self.assertEqual(len(self.versions(entry)), 1)

    def tap(self, data: str, telegram: int = 701, key: str | None = None) -> str:
        body = {'data': data, 'from': {'id': telegram}}
        headers = {'X-Telegram-User-Id': str(telegram), 'Idempotency-Key': data if key is None else key}
        return str(self.call('/tap', body, 'gateway-secret', **headers)['outcome'])

    def test_a_redelivered_tap_does_not_apply_again(self) -> None:
        entry = self.done('log', {'project': self.project(), 'kind': 'quote', 'remind_on': '2026-12-01'})['entry']['entry_id']
        self.assertEqual(self.tap('crm-done:' + entry, key='tap-1'), 'accepted')
        self.assertEqual(self.tap('crm-undo:' + entry, key='tap-2'), 'accepted')
        self.assertEqual(self.tap('crm-done:' + entry, key='tap-1'), 'accepted')
        self.assertEqual([v[5] for v in self.versions(entry)], [0, 1, 0])
        self.assertEqual(self.tap('crm-done:' + entry, key='tap-2'), 'rejected')  # that key was the undo
        self.assertEqual(self.tap('crm-done:' + entry, key=''), 'rejected')
        self.assertEqual(len(self.versions(entry)), 3)

    def test_a_tap_on_a_cancelled_entry_is_rejected(self) -> None:
        entry = self.done('log', {'project': self.project(), 'kind': 'quote', 'remind_on': '2026-12-01'})['entry']['entry_id']
        self.done('cancel', {'entry': entry, 'revision': 1})
        self.assertEqual(self.tap('crm-done:' + entry), 'rejected')
        self.assertEqual(len(self.versions(entry)), 2)

    def test_the_dm_buttons_finish_a_reminder_and_undo_a_wrong_tap(self) -> None:
        entry = self.done('log', {'project': self.project(), 'kind': 'quote', 'remind_on': '2026-12-01'})['entry']['entry_id']
        self.assertEqual(self.tap('crm-done:' + entry, 702), 'accepted')
        self.assertEqual(self.tap('crm-undo:' + entry, 702), 'accepted')
        self.assertEqual([(v[1], v[3], v[5]) for v in self.versions(entry)], [(ADA, 'api', 0), (BEN, 'telegram', 1), (BEN, 'telegram', 0)])
        self.assertEqual(self.tap('crm-done:crm_missing'), 'rejected')
