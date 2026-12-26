"""CRM log entries through the API (t6-core #925): log, update, done, cancel, their history, and the DM buttons."""
import os
import sqlite3
from datetime import date
from typing import Any
from unittest.mock import patch

from crm_helper import ADA, BEN, STALE, CrmCase, manila
from http_helper import start_test_server
from t6.client import Client
from t6.verbs import CrmCancelInput, CrmDoneInput, CrmEntriesInput, CrmLogInput, CrmPipelineInput, CrmUpdateInput, Done, Refused
from t6.apps.server.http import make_server
from t6.projects.registry import Rotation
from t6.studios.entries import LogEntries, database_log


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
        self.assertEqual((refused['outcome'], refused['rule'], refused['reason']), ('refused', 'stale', STALE + ': Note.'))
        self.assertEqual([v[:3] + (v[4],) for v in self.versions(entry)],
                         [(1, ADA, manila('2026-12-01T10:00'), 'first'), (2, BEN, manila('2026-12-01T11:00'), 'second')])

    def test_an_update_changes_only_what_is_sent_and_an_empty_text_clears(self) -> None:
        self.allow_billing(ADA)
        entry = self.done('log', {'project': self.project(), 'kind': 'quote', 'note': 'n', 'link': 'https://example.invalid/q',
                                  'remind_on': '2026-12-05'})['entry']['entry_id']
        changed = self.done('update', {'entry': entry, 'revision': 1, 'link': ''})['entry']
        self.assertEqual((changed['note'], changed['link'], changed['remind_on']), ('n', None, '2026-12-05'))
        other = self.project('page-2')
        changed = self.done('update', {'entry': entry, 'revision': 2, 'project': other, 'kind': 'Billing', 'date': '2026-11-30', 'by': 'Casey'})['entry']
        self.assertEqual([changed[key] for key in ('project_id', 'kind', 'date', 'by', 'note')], [other, 'billing', '2026-11-30', 'Casey', 'n'])
        cleared = self.done('update', {'entry': entry, 'revision': 3, 'note': '', 'by': '', 'remind_on': ''})['entry']
        self.assertEqual([cleared[key] for key in ('note', 'by', 'remind_on', 'kind')], [None, None, None, 'billing'])

    def test_versions_are_append_only(self) -> None:
        entry = self.done('log', {'project': self.project(), 'kind': 'call'})['entry']['entry_id']
        for statement in ('UPDATE crm_log_versions SET note = 1', 'DELETE FROM crm_log_versions'):
            with self.subTest(statement), self.assertRaises(sqlite3.DatabaseError), self.registry._transaction() as db:
                db.execute(statement)
        self.assertEqual(len(self.versions(entry)), 1)

    def test_a_cancelled_entry_is_kept_but_no_longer_counts(self) -> None:
        project = self.project()
        entry = self.done('log', {'project': project, 'kind': 'call'})['entry']['entry_id']
        outdated = self.call('/v1/crm/cancel', {'entry': entry, 'revision': 0})
        self.assertEqual((outdated['outcome'], outdated['reason']), ('refused', STALE))
        self.assertTrue(self.done('cancel', {'entry': entry, 'revision': 1})['entry']['cancelled'])
        self.assertEqual(database_log(self.registry).by_project, {})
        self.assertEqual([v[6] for v in self.versions(entry)], [0, 1])
        for verb, body in (('update', {'revision': 2, 'note': 'x'}), ('done', {'revision': 2})):
            answer = self.call('/v1/crm/' + verb, {'entry': entry, **body})
            self.assertEqual((answer['outcome'], answer['rule']), ('refused', 'cancelled'))
        listed = self.done('entries', {'project': project})['entries']
        self.assertEqual([(e['entry_id'], e['cancelled']) for e in listed], [(entry, True)])

    def test_done_and_undo_each_add_one_version_and_a_repeat_is_outdated(self) -> None:
        entry = self.done('log', {'project': self.project(), 'kind': 'quote', 'remind_on': '2026-12-01'})['entry']['entry_id']
        self.assertTrue(self.done('done', {'entry': entry, 'revision': 1})['entry']['done'])
        self.done('done', {'entry': entry, 'revision': 2})  # already done, and up to date: nothing to write
        for body in ({'revision': 1}, {'revision': 1, 'undo': True}):
            self.assertEqual(self.call('/v1/crm/done', {'entry': entry, **body})['reason'], STALE)
        self.assertFalse(self.done('done', {'entry': entry, 'revision': 2, 'undo': True})['entry']['done'])
        self.assertEqual([v[5] for v in self.versions(entry)], [0, 1, 0])
        self.assertEqual(self.call('/v1/crm/done', {'entry': 'crm_missing', 'revision': 1})['rule'], 'entry')

    def test_finishing_a_reminder_changed_since_it_was_read_is_refused(self) -> None:
        self.allow_billing(ADA)
        self.allow_billing(BEN)
        entry = self.done('log', {'project': self.project(), 'kind': 'billing', 'remind_on': '2026-12-01'})['entry']['entry_id']
        self.done('update', {'entry': entry, 'revision': 1, 'remind_on': '2026-12-20', 'note': 'moved'}, 'ben-secret')
        refused = self.call('/v1/crm/done', {'entry': entry, 'revision': 1})
        self.assertEqual((refused['outcome'], refused['reason']), ('refused', STALE))
        self.assertEqual(self.tap('crm-done:' + entry + ':1'), 'rejected')
        self.assertEqual([(v[0], v[5]) for v in self.versions(entry)], [(1, 0), (2, 0)])
        claimed = iter(lambda: self.api.queue.claim('main', 60), None)
        job = next(job for job in claimed if job.kind == 'chat.reply')  # the reason, in the tapper's own DM
        self.assertEqual((job.payload['chat'], job.payload['text']), (701, STALE))

    def test_an_outdated_update_goes_in_on_top_when_no_field_of_it_clashes(self) -> None:
        entry = self.done('log', {'project': self.project(), 'kind': 'call', 'note': 'first'})['entry']['entry_id']
        self.done('update', {'entry': entry, 'revision': 1, 'note': 'second'}, 'ben-secret')
        changed = self.done('update', {'entry': entry, 'revision': 1, 'link': 'https://example.invalid/q'})['entry']
        self.assertEqual((changed['link'], changed['revision'], self.versions(entry)[-1][4]), ('https://example.invalid/q', 3, 'second'))
        for note in ('second', 'first'):  # the same value as now, or the value it started from: nothing to write
            self.assertEqual(self.done('update', {'entry': entry, 'revision': 1, 'note': note})['entry']['revision'], 3)
        self.assertEqual([v[4] for v in self.versions(entry)], ['first', 'second', 'second'])

    def test_an_update_with_one_clashing_field_saves_neither(self) -> None:
        entry = self.done('log', {'project': self.project(), 'kind': 'call', 'note': 'first'})['entry']['entry_id']
        self.done('update', {'entry': entry, 'revision': 1, 'note': 'second'}, 'ben-secret')
        refused = self.call('/v1/crm/update', {'entry': entry, 'revision': 1, 'note': 'mine', 'by': 'Casey'})
        self.assertEqual((refused['rule'], refused['reason']), ('stale', STALE + ': Note.'))
        self.assertEqual(len(self.versions(entry)), 2)

    def test_an_update_from_an_unknown_revision_is_refused(self) -> None:
        entry = self.done('log', {'project': self.project(), 'kind': 'call'})['entry']['entry_id']
        for revision in (0, 2):
            with self.subTest(revision=revision):
                refused = self.call('/v1/crm/update', {'entry': entry, 'revision': revision, 'note': 'x'})
                self.assertEqual((refused['rule'], refused['reason']), ('stale', STALE))

    def test_a_merged_update_shows_no_note_to_someone_who_may_not_read_it(self) -> None:
        entry = self.done('log', {'project': self.project(), 'kind': 'call', 'note': 'first'})['entry']['entry_id']
        self.done('update', {'entry': entry, 'revision': 1, 'note': 'from Ben'}, 'ben-secret')
        clash = self.call('/v1/crm/update', {'entry': entry, 'revision': 1, 'note': 'mine'})
        self.assertEqual(clash['reason'], STALE + ': Note.')
        changed = self.done('update', {'entry': entry, 'revision': 1, 'note': 'first', 'by': 'Casey'})['entry']
        self.assertEqual((changed['note'], changed['note_hidden'], changed['by']), (None, True, 'Casey'))

    def test_an_outdated_cancel_is_refused_even_if_it_would_change_nothing(self) -> None:
        entry = self.done('log', {'project': self.project(), 'kind': 'call'})['entry']['entry_id']
        self.done('update', {'entry': entry, 'revision': 1, 'note': 'second'}, 'ben-secret')
        self.done('cancel', {'entry': entry, 'revision': 2}, 'ben-secret')
        self.assertEqual(self.call('/v1/crm/cancel', {'entry': entry, 'revision': 2})['reason'], STALE)
        self.assertEqual(len(self.versions(entry)), 3)

    def test_a_button_is_outdated_by_another_persons_tick(self) -> None:
        entry = self.done('log', {'project': self.project(), 'kind': 'quote', 'remind_on': '2026-12-01'})['entry']['entry_id']
        self.assertEqual(self.tap(f'crm-done:{entry}:1'), 'accepted')
        self.assertEqual(self.tap(f'crm-done:{entry}:1', key='again'), 'accepted')  # the same person again: nothing to change
        self.assertEqual(self.tap(f'crm-done:{entry}:1', 702, 'ben-done'), 'rejected')
        self.assertEqual(self.tap(f'crm-undo:{entry}:1', 702, 'ben-undo'), 'rejected')
        self.assertEqual([v[5] for v in self.versions(entry)], [0, 1])

    def test_a_tap_is_outdated_by_an_edit_that_was_put_back(self) -> None:
        entry = self.done('log', {'project': self.project(), 'kind': 'quote', 'note': 'first', 'remind_on': '2026-12-01'})['entry']['entry_id']
        self.done('update', {'entry': entry, 'revision': 1, 'note': 'second'})
        self.done('update', {'entry': entry, 'revision': 2, 'note': 'first'})  # the same person, and the entry reads as it did
        self.assertEqual(self.tap(f'crm-done:{entry}:1'), 'rejected')
        self.assertEqual([v[5] for v in self.versions(entry)], [0, 0, 0])

    def test_a_write_without_an_idempotency_key_is_refused(self) -> None:
        project = self.project()
        entry = self.done('log', {'project': project, 'kind': 'call'})['entry']['entry_id']
        for verb, body in (('log', {'project': project, 'kind': 'quote'}), ('update', {'entry': entry, 'revision': 1, 'note': 'x'}),
                           ('done', {'entry': entry, 'revision': 1}), ('cancel', {'entry': entry, 'revision': 1})):
            for key in (None, ' '):
                with self.subTest(verb, key=key):
                    answer = self.call('/v1/crm/' + verb, {**body, 'idempotency_key': key})
                    self.assertEqual((answer['outcome'], answer['rule']), ('refused', 'idempotency_key'))
        self.assertEqual((len(self.versions(entry)), len(database_log(self.registry).by_project[project])), (1, 1))

    def test_a_retried_write_with_one_key_does_not_apply_again(self) -> None:
        entry = self.done('log', {'project': self.project(), 'kind': 'quote', 'remind_on': '2026-12-01'})['entry']['entry_id']
        finish = {'entry': entry, 'revision': 1, 'idempotency_key': 'finish'}
        first = self.done('done', finish)
        self.done('done', {'entry': entry, 'revision': 2, 'undo': True, 'idempotency_key': 'reopen'})
        self.assertEqual(self.done('done', finish), first)
        edit = {'entry': entry, 'revision': 3, 'note': 'edited', 'idempotency_key': 'edit'}
        changed = self.done('update', edit)
        self.assertEqual(self.done('update', edit), changed)
        cancel = {'entry': entry, 'revision': 4, 'idempotency_key': 'cancel'}
        self.assertEqual(self.done('cancel', cancel), self.done('cancel', cancel))
        self.assertEqual([(v[0], v[5], v[6]) for v in self.versions(entry)], [(1, 0, 0), (2, 1, 0), (3, 0, 0), (4, 0, 0), (5, 0, 1)])

    def test_a_retried_write_still_answers_after_the_project_got_another_code(self) -> None:
        project = self.project()
        self.registry.set_code(project, 'OLD-1', actor='setup', idempotency_key='code-1', expected_revision=1)
        self.registry.set_rotation(project, Rotation.IN, actor='setup', idempotency_key='in', expected_revision=2)
        log = {'project': 'OLD-1', 'kind': 'call', 'idempotency_key': 'log'}
        logged = self.done('log', log)
        update = {'entry': logged['entry']['entry_id'], 'revision': 1, 'project': 'OLD-1', 'note': 'n', 'idempotency_key': 'update'}
        updated = self.done('update', update)
        self.registry.set_code(project, 'NEW-1', actor='setup', idempotency_key='code-2', expected_revision=3)
        self.assertEqual((self.done('log', log), self.done('update', update)), (logged, updated))
        self.assertEqual(self.call('/v1/crm/log', {'project': 'OLD-1', 'kind': 'call'})['rule'], 'project')

    def test_a_key_reused_for_another_request_is_refused(self) -> None:
        project = self.project()
        entry = self.done('log', {'project': project, 'kind': 'call', 'idempotency_key': 'key'})['entry']['entry_id']
        for verb, body in (('log', {'project': project, 'kind': 'quote'}), ('update', {'entry': entry, 'revision': 1, 'note': 'x'}),
                           ('done', {'entry': entry, 'revision': 1}), ('cancel', {'entry': entry, 'revision': 1})):
            with self.subTest(verb):
                answer = self.call('/v1/crm/' + verb, {**body, 'idempotency_key': 'key'})
                self.assertEqual((answer['outcome'], answer['rule']), ('refused', 'idempotency_key'))
        self.assertEqual(len(self.versions(entry)), 1)

    def test_a_billing_entry_does_not_exist_for_someone_without_the_permission(self) -> None:
        self.allow_billing(ADA)
        project = self.project()
        quote = self.done('log', {'project': project, 'kind': 'quote', 'note': 'seen'})['entry']['entry_id']
        bill = self.done('log', {'project': project, 'kind': 'billing', 'note': 'hidden', 'remind_on': '2026-12-01'})['entry']['entry_id']
        gone = self.done('log', {'project': project, 'kind': 'billing'})['entry']['entry_id']
        self.done('cancel', {'entry': gone, 'revision': 1})
        self.assertEqual([e['entry_id'] for e in self.done('entries', {'project': project})['entries']], [quote, bill, gone])
        with self.registry._transaction() as db:
            db.execute("INSERT INTO person_permissions VALUES (?, 'admin')", (BEN,))  # `admin` does not include it
        self.assertEqual([e['entry_id'] for e in self.done('entries', {'project': project}, 'ben-secret')['entries']], [quote])
        for entry in (bill, gone):
            for verb, body in (('update', {'note': 'x'}), ('done', {}), ('cancel', {})):
                for revision in (0, 1, 2):
                    with self.subTest(verb, revision=revision):
                        answer = self.call('/v1/crm/' + verb, {'entry': entry, 'revision': revision, **body}, 'ben-secret')
                        self.assertEqual(answer, self.call('/v1/crm/' + verb, {'entry': 'crm_missing', 'revision': revision, **body}, 'ben-secret'))
        self.assertEqual((len(self.versions(bill)), len(self.versions(gone))), (1, 2))

    def test_a_note_shows_only_to_the_permission(self) -> None:
        self.allow_billing(ADA)
        with self.registry._transaction() as db:
            db.execute("INSERT INTO person_permissions VALUES (?, 'operator')", (BEN,))  # `operator` does not include it
        project = self.project()
        entry = self.done('log', {'project': project, 'kind': 'quote', 'note': 'Client Corp asked'})['entry']['entry_id']
        self.done('log', {'project': project, 'kind': 'call'})

        def notes(secret: str) -> list[tuple[object, object]]:
            return [(e['note'], e['note_hidden']) for e in self.done('entries', {'project': project}, secret)['entries']]
        self.assertEqual(notes('ada-secret'), [('Client Corp asked', False), (None, False)])
        self.assertEqual(notes('ben-secret'), [(None, True), (None, False)])
        # nor does a write by someone else show it, one that changes nothing included
        for verb, body in (('update', {'revision': 1, 'kind': 'quote'}), ('done', {'revision': 1}), ('update', {'revision': 2, 'by': 'Casey'}), ('cancel', {'revision': 3})):
            with self.subTest(verb, **body):
                answer = self.done(verb, {'entry': entry, **body}, 'ben-secret')['entry']
                self.assertEqual((answer['note'], answer['note_hidden']), (None, True))
        self.assertEqual(notes('ada-secret')[0], ('Client Corp asked', False))  # the writes kept it

    def test_a_writer_still_gets_back_the_note_they_sent(self) -> None:
        project = self.project()
        logged = self.done('log', {'project': project, 'kind': 'call', 'note': 'own text'})['entry']
        self.assertEqual((logged['note'], logged['note_hidden']), ('own text', False))
        changed = self.done('update', {'entry': logged['entry_id'], 'revision': 1, 'note': 'new text'})['entry']
        self.assertEqual((changed['note'], changed['note_hidden']), ('new text', False))
        self.assertEqual([e['note'] for e in self.done('entries', {'project': project})['entries']], [None])

    def test_the_permission_shows_billing_from_the_next_request_on(self) -> None:
        project = self.project()
        entry = self.done('log', {'project': project, 'kind': 'billing'})['entry']['entry_id']  # anyone on staff may log a bill
        self.assertEqual(self.done('entries', {'project': project})['entries'], [])
        self.allow_billing(ADA)
        self.assertEqual([e['entry_id'] for e in self.done('entries', {'project': project})['entries']], [entry])
        self.assertTrue(self.done('done', {'entry': entry, 'revision': 1})['entry']['done'])

    def test_project_activity_shows_no_trace_of_a_billing_entry_without_the_permission(self) -> None:
        self.allow_billing(ADA)
        project, other = self.project(), self.project('page-2')
        self.done('log', {'project': project, 'kind': 'call'})
        self.done('log', {'project': project, 'kind': 'billing'})
        turned = self.done('log', {'project': project, 'kind': 'quote'})['entry']['entry_id']
        self.done('update', {'entry': turned, 'revision': 1, 'kind': 'billing'})
        back = self.done('log', {'project': other, 'kind': 'billing'})['entry']['entry_id']
        self.done('update', {'entry': back, 'revision': 1, 'kind': 'quote'})
        self.done('cancel', {'entry': back, 'revision': 2})
        with self.registry._transaction() as db:
            db.execute("INSERT INTO person_permissions VALUES (?, 'admin')", (BEN,))
        def seen(secret: str, **inputs: Any) -> list[str]:
            answer = self.call('/v1/project/activity', {'project': project, **inputs}, secret)
            return [item['summary'] for item in answer['result']['entries'] if item['action'] == 'crm_log']
        self.assertEqual(seen('ben-secret'), ['CRM log call entry added'])
        self.assertEqual(seen('ben-secret', project=other), [])  # nor of one that was billing
        self.assertEqual(len(seen('ada-secret', project=other)), 3)
        self.assertEqual(seen('ben-secret', limit=1), ['CRM log call entry added'])  # nor by a short page
        self.assertEqual(seen('ada-secret'), ['CRM log billing entry changed', 'CRM log quote entry added', 'CRM log billing entry added', 'CRM log call entry added'])

    def test_a_retried_write_that_made_an_entry_billing_still_answers(self) -> None:
        entry = self.done('log', {'project': self.project(), 'kind': 'quote'})['entry']['entry_id']
        change = {'entry': entry, 'revision': 1, 'kind': 'billing', 'idempotency_key': 'to-billing'}
        self.assertEqual(self.done('update', change), self.done('update', change))

    def test_a_retried_write_shows_no_billing_once_the_permission_is_gone(self) -> None:
        self.allow_billing(ADA)
        logged = {'project': self.project(), 'kind': 'billing', 'note': 'own text', 'idempotency_key': 'log'}
        entry = self.done('log', logged)['entry']['entry_id']
        writes = (('update', {'entry': entry, 'revision': 1, 'link': 'https://example.invalid/b', 'idempotency_key': 'update'}),
                  ('done', {'entry': entry, 'revision': 2, 'idempotency_key': 'done'}),
                  ('cancel', {'entry': entry, 'revision': 3, 'idempotency_key': 'cancel'}))
        for verb, body in writes:
            self.done(verb, body)
        with self.registry._transaction() as db:
            db.execute("DELETE FROM person_permissions WHERE person_id = ? AND permission = 'pipeline'", (ADA,))
        for verb, body in writes:
            with self.subTest(verb):
                self.assertEqual(self.call('/v1/crm/' + verb, body)['reason'], 'Entry not found')
        self.assertEqual(self.done('log', logged)['entry']['note'], 'own text')  # only what this caller sent

    def test_a_retried_write_that_changed_nothing_follows_the_entry_it_was_made_on(self) -> None:
        self.allow_billing(ADA)
        project = self.project()
        bill = self.done('log', {'project': project, 'kind': 'billing', 'note': 'hidden'})['entry']['entry_id']
        same = {'entry': bill, 'revision': 1, 'note': 'hidden', 'idempotency_key': 'same'}
        undo = {'entry': bill, 'revision': 1, 'undo': True, 'idempotency_key': 'undo'}
        self.assertEqual(self.done('update', same)['entry']['revision'], 1)
        self.assertEqual(self.done('done', undo)['entry']['revision'], 1)
        was_quote = self.done('log', {'project': project, 'kind': 'quote'})['entry']['entry_id']
        self.done('update', {'entry': was_quote, 'revision': 1, 'kind': 'billing'})
        still = {'entry': was_quote, 'revision': 2, 'kind': 'billing', 'idempotency_key': 'still'}
        self.assertEqual(self.done('update', still)['entry']['revision'], 2)
        gone = self.done('log', {'project': project, 'kind': 'billing'})['entry']['entry_id']
        self.done('cancel', {'entry': gone, 'revision': 1})
        again = {'entry': gone, 'revision': 2, 'idempotency_key': 'again'}
        self.assertEqual(self.done('cancel', again)['entry']['revision'], 2)
        turned = self.done('log', {'project': project, 'kind': 'billing'})['entry']['entry_id']
        turn = {'entry': turned, 'revision': 1, 'kind': 'quote', 'idempotency_key': 'turn'}
        self.assertEqual(self.done('update', turn), self.done('update', turn))
        with patch.dict(os.environ, {'T6_CRM_ACCOUNTANT_TELEGRAM_IDS': '702'}):
            self.assertEqual(self.tap(f'crm-undo:{bill}:1', 702, 'tap'), 'accepted')
        self.assertEqual(self.tap(f'crm-undo:{bill}:1', 702, 'tap'), 'rejected')  # no longer in the role
        with self.registry._transaction() as db:
            db.execute("DELETE FROM person_permissions WHERE person_id = ? AND permission = 'pipeline'", (ADA,))
        for verb, body in (('update', same), ('done', undo), ('update', still), ('cancel', again), ('update', turn)):
            with self.subTest(body['idempotency_key']):
                self.assertEqual(self.call('/v1/crm/' + verb, body).get('reason'), 'Entry not found')
        quote = {'entry': turned, 'revision': 2, 'kind': 'quote', 'idempotency_key': 'quote'}  # a quote now, and unchanged
        self.assertEqual(self.done('update', quote), self.done('update', quote))

    def test_billing_buttons_work_only_for_a_billing_role_or_the_permission(self) -> None:
        entry = self.done('log', {'project': self.project(), 'kind': 'billing', 'remind_on': '2026-12-01'})['entry']['entry_id']
        for revision in (0, 1, 9):  # an outdated button must not say more than one of an entry that does not exist
            with self.subTest(revision=revision):
                self.assertEqual(self.tap(f'crm-done:{entry}:{revision}', 702), 'rejected')
                self.assertEqual(self.tap(f'crm-done:crm_missing:{revision}', 702), 'rejected')
        with patch.object(self.api, '_refused_command') as told:
            self.tap(f'crm-done:{entry}:9', 702, 'outdated')
        told.assert_not_called()
        self.assertEqual(len(self.versions(entry)), 1)
        for role in ('POST_PRODUCER', 'ACCOUNTANT', 'FINANCE_HEAD'):
            with self.subTest(role), patch.dict(os.environ, {f'T6_CRM_{role}_TELEGRAM_IDS': '702'}):
                self.assertEqual(self.tap(f'crm-done:{entry}:1', 702, 'done ' + role), 'accepted')
                self.assertEqual(self.tap(f'crm-undo:{entry}:1', 702, 'undo ' + role), 'accepted')
        self.allow_billing(ADA)
        self.assertEqual(self.tap(f'crm-done:{entry}:7'), 'accepted')

    def test_a_restricted_reader_gets_no_billing_version_of_an_entry(self) -> None:
        self.allow_billing(ADA)
        entry = self.done('log', {'project': self.project(), 'kind': 'billing'})['entry']['entry_id']
        self.done('update', {'entry': entry, 'revision': 1, 'kind': 'quote'})
        everything, restricted = LogEntries(self.registry), LogEntries(self.registry, billing=False)
        self.assertEqual([getattr(everything.get(entry, revision), 'revision', None) for revision in (1, 2)], [1, 2])
        self.assertEqual([getattr(restricted.get(entry, revision), 'revision', None) for revision in (1, 2)], [None, 2])

    def tap(self, data: str, telegram: int = 701, key: str | None = None) -> str:
        body = {'data': data, 'from': {'id': telegram}}
        headers = {'X-Telegram-User-Id': str(telegram), 'Idempotency-Key': data if key is None else key}
        return str(self.call('/tap', body, 'gateway-secret', **headers)['outcome'])

    def test_a_redelivered_tap_does_not_apply_again(self) -> None:
        entry = self.done('log', {'project': self.project(), 'kind': 'quote', 'remind_on': '2026-12-01'})['entry']['entry_id']
        self.assertEqual(self.tap('crm-done:' + entry + ':1', key='tap-1'), 'accepted')
        self.assertEqual(self.tap('crm-undo:' + entry + ':1', key='tap-2'), 'accepted')
        self.assertEqual(self.tap('crm-done:' + entry + ':1', key='tap-1'), 'accepted')
        self.assertEqual([v[5] for v in self.versions(entry)], [0, 1, 0])
        self.assertEqual(self.tap('crm-done:' + entry + ':1', key='tap-2'), 'rejected')  # that key was the undo
        self.assertEqual(self.tap('crm-done:' + entry + ':1', key=''), 'rejected')
        self.assertEqual(len(self.versions(entry)), 3)

    def test_a_tap_on_a_cancelled_entry_is_rejected(self) -> None:
        entry = self.done('log', {'project': self.project(), 'kind': 'quote', 'remind_on': '2026-12-01'})['entry']['entry_id']
        self.done('cancel', {'entry': entry, 'revision': 1})
        self.assertEqual(self.tap('crm-done:' + entry + ':1'), 'rejected')
        self.assertEqual(len(self.versions(entry)), 2)

    def test_a_tap_that_cannot_apply_is_rejected_and_writes_nothing(self) -> None:
        entry = self.done('log', {'project': self.project(), 'kind': 'quote', 'remind_on': '2026-12-01', 'done': True})['entry']['entry_id']
        with self.registry._transaction() as db:
            db.execute("INSERT INTO persons VALUES (?, 'freelancer', '[]', '[]', 703, 0, 1)", ('t6n_' + 'c' * 32,))
        self.assertEqual(self.tap(f'crm-undo:{entry}:1', 703), 'rejected')  # not staff
        self.assertEqual(self.tap(f'crm-undo:{entry}'), 'rejected')  # no revision
        self.assertEqual(self.tap('crm-undo:crm_missing:1'), 'rejected')
        self.assertEqual(len(self.versions(entry)), 1)
        self.done('cancel', {'entry': entry, 'revision': 1})
        self.assertEqual(self.tap(f'crm-undo:{entry}:2'), 'rejected')
        self.assertEqual(len(self.versions(entry)), 2)

    def test_the_dm_buttons_finish_a_reminder_and_undo_a_wrong_tap(self) -> None:
        entry = self.done('log', {'project': self.project(), 'kind': 'quote', 'remind_on': '2026-12-01'})['entry']['entry_id']
        self.assertEqual(self.tap('crm-done:' + entry + ':1', 702), 'accepted')
        self.assertEqual(self.tap('crm-undo:' + entry + ':1', 702), 'accepted')
        self.assertEqual([(v[1], v[3], v[5]) for v in self.versions(entry)], [(ADA, 'api', 0), (BEN, 'telegram', 1), (BEN, 'telegram', 0)])
        self.assertEqual(self.tap('crm-done:crm_missing:1'), 'rejected')


class ClientTests(CrmCase):
    def test_every_crm_method_of_the_client_reaches_its_verb(self) -> None:
        server = make_server(('127.0.0.1', 0), self.api)
        thread = start_test_server(server)
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        client = Client(f'http://127.0.0.1:{server.server_port}', 'ada-secret')
        project = self.project()

        def result(outcome: object) -> dict[str, Any]:
            assert isinstance(outcome, Done), outcome
            return dict(outcome.result)

        entry = result(client.crm_log(CrmLogInput(project=project, kind='quote')))['entry']['entry_id']
        self.assertEqual(result(client.crm_update(CrmUpdateInput(entry=entry, revision=1, note='n')))['entry']['revision'], 2)
        self.assertTrue(result(client.crm_done(CrmDoneInput(entry=entry, revision=2)))['entry']['done'])
        self.assertTrue(result(client.crm_cancel(CrmCancelInput(entry=entry, revision=3)))['entry']['cancelled'])
        self.assertEqual([e['revision'] for e in result(client.crm_entries(CrmEntriesInput(project=project)))['entries']], [4])
        refused = client.crm_pipeline(CrmPipelineInput())
        assert isinstance(refused, Refused), refused
        self.assertEqual(refused.rule, 'permission')
