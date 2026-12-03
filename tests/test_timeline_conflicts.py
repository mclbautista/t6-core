"""Timeline conflicts (#274): duplicate and missing stamps over the bay stamp observations, with honest coverage, and nothing written."""
from __future__ import annotations

import datetime as dt
import inspect
import unittest
from typing import Any

import t6.timeline_conflicts as module
from t6.timeline_conflicts import TimelineConflicts, canonical
from t6.verbs import VERBS, Done, Refused, catalogue
from test_bay_stamps import STAMP_A, STAMP_B, BayStampCase, copy


class ConflictCase(BayStampCase):
    def report(self, server_uuid: str | None = None) -> dict[str, Any]:
        outcome = TimelineConflicts(self.registry).read(self.project, None if server_uuid is None else (lambda ref: server_uuid))
        assert isinstance(outcome, Done), outcome
        return outcome.result

    def names(self, rows: list[dict[str, Any]]) -> list[list[str]]:
        return [[t['name'] for t in row['timelines']] for row in rows]


class FindingTests(ConflictCase):
    def test_duplicates_and_observed_missing_stamps_are_reported_with_bay_and_project_copy(self) -> None:
        self.stamp('SH010', STAMP_A)
        self.stamp('SH020', None)
        self.stamp('SH030', STAMP_A)
        self.stamp('SH040', STAMP_B)
        self.observe()
        report = self.report()
        [duplicate] = report['duplicates']
        self.assertEqual(duplicate['stamp'], STAMP_A)
        [seen] = duplicate['copies']
        self.assertEqual((seen['bay_id'], seen['project_name'], seen['project_unique_id'], seen['matched_by'], seen['status']),
                         (self.bay_a, 'Ep1', 'fake-project-uuid', 'unique_id', 'observed'))
        self.assertEqual([t['name'] for t in seen['timelines']], ['SH010', 'SH030'])
        [unstamped] = report['unstamped']
        self.assertEqual((unstamped['bay_id'], unstamped['project_unique_id']), (self.bay_a, 'fake-project-uuid'))
        self.assertEqual([t['name'] for t in unstamped['timelines']], ['Ep1 v1', 'SH020'])

    def test_a_stamp_held_once_is_not_a_duplicate_and_stamped_timelines_are_not_unstamped(self) -> None:
        self.resolve._timeline_named('Ep1 v1').markers[0] = {'color': 'Blue', 'name': 'T6', 'note': '', 'duration': 1, 'customData': STAMP_B}
        self.stamp('SH010', STAMP_A)
        self.observe()
        report = self.report()
        self.assertEqual((report['duplicates'], report['unstamped']), ([], []))

    def test_a_duplicate_carries_the_registered_timeline_when_t6_knows_the_stamp(self) -> None:
        with self.registry._transaction() as db:
            db.execute("INSERT INTO timelines (id, project_id, resolve_media_id, label, stamp_state) VALUES (?, ?, 't6m_r', 'Ep1 main', 'stamped')", (STAMP_A, self.project))
        self.stamp('SH010', STAMP_A)
        self.stamp('SH030', STAMP_A)
        self.stamp('SH040', STAMP_B)
        self.stamp('SH050', STAMP_B)
        self.observe()
        known = {row['stamp']: row['registered'] for row in self.report()['duplicates']}
        self.assertEqual(known[STAMP_A], {'label': 'Ep1 main', 'stamp_state': 'stamped', 'canonical_resolve_project': 'Local/Show/Ep1'})
        self.assertIsNone(known[STAMP_B])


class HonestCoverageTests(ConflictCase):
    def test_a_project_nobody_read_has_no_findings_and_is_not_complete(self) -> None:
        report = self.report()
        self.assertEqual((report['duplicates'], report['unstamped'], report['not_current']), ([], [], []))
        self.assertFalse(report['coverage']['complete'])
        self.assertEqual({gap['status'] for gap in report['coverage']['gaps']}, {'no_observation'})

    def test_not_inspected_failed_and_stale_reads_are_never_unstamped_timelines(self) -> None:
        self.stamp('SH010', None)
        self.observe()
        self.now += 3 * 86400 + 1  # the read is now stale
        report = self.report()
        self.assertEqual((report['unstamped'], report['duplicates']), ([], []))
        [old] = report['not_current']
        self.assertEqual((old['bay_id'], old['status']), (self.bay_a, 'stale'))
        self.assertNotIn('timelines', old)
        self.assertIn({'bay_id': self.bay_a, 'status': 'stale'}, report['coverage']['gaps'])
        self.assertFalse(report['coverage']['complete'])

    def test_a_later_try_that_read_nothing_is_a_gap_while_the_current_older_read_still_counts(self) -> None:
        self.stamp('SH010', None)
        self.observe()
        self.now += 60
        self.resolve.project_open = False
        self.run_job_without_readiness()
        report = self.report()
        self.assertIn({'bay_id': self.bay_a, 'status': 'not_inspected: no_project_open'}, report['coverage']['gaps'])
        self.assertFalse(report['coverage']['complete'])
        self.assertEqual(len(report['unstamped']), 1)  # the earlier read is within three days, and it is shown as that read

    def run_job_without_readiness(self) -> None:
        from t6.agent.adapter import Readiness
        from t6.agent.agent import Agent, run_inline
        from t6.agent.home import AgentHome
        from t6.agent.resolve_adapter import ResolveAdapter
        from test_bay_stamps import Bridge, HOST, SERIAL
        with self.registry._transaction() as db:
            self.jobs().enqueue_observe(db, host=HOST, key=f'late-{self.now}')
        adapter = ResolveAdapter(self.resolve.scriptapp, inspect=lambda: Readiness(True, None, '20', ['Ep1']), serial=lambda: SERIAL,
                                 now=lambda: dt.datetime.fromtimestamp(self.now, dt.timezone.utc))
        Agent(Bridge(self.registry, HOST, self.bays), [adapter], AgentHome(self.tmp / 'agent'), runner=run_inline, version='0.0.0').run_once()

    def test_a_copy_the_scanner_knows_but_nobody_read_is_a_gap_and_not_an_unstamped_finding(self) -> None:
        self.stamp('SH010', STAMP_A)
        self.scan(self.bay_a, copy('fake-project-uuid'), copy('other-uuid', folder='Archive'))
        self.observe()
        report = self.report()
        self.assertEqual(report['unstamped'][0]['timelines'][0]['name'], 'Ep1 v1')
        self.assertIn({'bay_id': self.bay_a, 'status': 'not_inspected: other_copies', 'project_name': 'Ep1', 'project_uuid': 'other-uuid'}, report['coverage']['gaps'])
        self.assertFalse(report['coverage']['complete'])

    def test_coverage_is_complete_only_when_every_bay_is_read_now_and_no_copy_is_left_unread(self) -> None:
        with self.registry._transaction() as db:
            db.execute('DELETE FROM bays WHERE id = ?', (self.bay_b,))
        self.stamp('SH010', STAMP_A)
        self.observe()
        coverage = self.report()['coverage']
        self.assertEqual((coverage['complete'], coverage['gaps']), (True, []))
        self.assertIn('not a clean scan', coverage['note'])


class CanonicalTests(ConflictCase):
    def test_without_the_project_server_id_the_canonical_copy_is_not_identifiable(self) -> None:
        self.observe()
        self.assertEqual(self.report()['canonical'], {'status': 'not_identifiable', 'reason': 'server_project_id_unknown', 'bay_id': None})

    def test_a_server_id_nobody_read_is_not_observed(self) -> None:
        self.observe()
        self.assertEqual(self.report('server-uuid')['canonical']['reason'], 'not_observed')

    def test_a_copy_with_the_server_id_that_the_fresh_scan_does_not_list_locally_is_the_project_server_copy(self) -> None:
        self.stamp('SH010', None)
        self.scan(self.bay_a, copy('some-local-uuid'))
        self.observe()
        report = self.report('fake-project-uuid')
        self.assertEqual(report['canonical'], {'status': 'identified', 'reason': None, 'bay_id': self.bay_a})
        self.assertTrue(report['unstamped'][0]['project_server_copy'])

    def test_a_local_copy_with_the_same_id_cannot_be_told_from_the_server_copy(self) -> None:
        self.scan(self.bay_a, copy('fake-project-uuid'))
        self.observe()
        report = self.report('fake-project-uuid')
        self.assertEqual((report['canonical']['status'], report['canonical']['reason']), ('not_identifiable', 'cannot_tell_from_bay_local_copy'))
        self.assertFalse(report['unstamped'][0]['project_server_copy'])

    def test_without_a_scan_nothing_shows_the_copy_is_not_local(self) -> None:
        self.observe()
        report = self.report('fake-project-uuid')
        self.assertEqual((report['canonical']['status'], report['canonical']['reason']), ('not_identifiable', 'cannot_tell_from_bay_local_copy'))

    def test_a_stale_read_is_not_identified(self) -> None:
        self.scan(self.bay_a, copy('other'))
        self.observe()
        self.now += 3 * 86400 + 1
        self.assertEqual(self.report('fake-project-uuid')['canonical']['reason'], 'only_stale_observations')

    def test_more_than_one_candidate_is_not_guessed(self) -> None:
        bays = [{'bay_id': 'a', 'copies': [{'project_unique_id': 'u', 'status': 'observed'}]}, {'bay_id': 'b', 'copies': [{'project_unique_id': 'u', 'status': 'observed'}]}]
        scans = {bay: {'state': 'fresh', 'status': 'ok', 'local_copies': []} for bay in ('a', 'b')}
        self.assertEqual(canonical(bays, scans, 'u'), {'status': 'not_identifiable', 'reason': 'more_than_one_candidate', 'bay_id': None})


class ReadOnlyTests(ConflictCase):
    def test_the_report_writes_nothing_and_a_project_without_a_resolve_location_is_refused(self) -> None:
        self.stamp('SH010', STAMP_A)
        self.stamp('SH020', STAMP_A)
        self.observe()
        tables = ('timelines', 'bay_stamp_observations', 'bay_stamp_coverage', 'internal_jobs')
        with self.registry._transaction() as db:
            before = [db.execute(f'SELECT * FROM {t}').fetchall() for t in tables]
        self.report()
        with self.registry._transaction() as db:
            self.assertEqual(before, [db.execute(f'SELECT * FROM {t}').fetchall() for t in tables])
        outcome = TimelineConflicts(self.registry).read('t6p_none')
        self.assertIsInstance(outcome, Refused)

    def test_the_module_has_no_write_statement_or_resolve_call(self) -> None:
        source = inspect.getsource(module)
        for forbidden in ('INSERT', 'UPDATE', 'DELETE', '.write(', 'open(', 'enqueue', 'restamp'):
            self.assertNotIn(forbidden, source.split('"""', 2)[2])


class CatalogueTests(unittest.TestCase):
    def test_timeline_conflicts_is_a_read_only_reader_verb_in_the_catalogue(self) -> None:
        [verb] = [v for v in VERBS if (v.noun, v.verb) == ('timeline', 'conflicts')]
        self.assertEqual((verb.role, verb.read_only), ('reader', True))
        self.assertIn(('timeline', 'conflicts'), {(e['noun'], e['verb']) for e in catalogue()})

    def test_the_cli_takes_timeline_conflicts_with_a_project(self) -> None:
        from t6.cli import _build_parser
        args = _build_parser().parse_args(['timeline', 'conflicts', 't6p_x'])
        self.assertEqual(args.project, 't6p_x')
