"""Bay stamp observations (#381): the agent's read-only `resolve.observe` job through the real agent loop and the fake Resolve, its report tied
to a Bay and kept, and `bay stamps` / `bay stamps refresh` reading and queueing it."""
from __future__ import annotations

import datetime as dt
import json
import tempfile
import unittest
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from t6.apps.agent.agent import Agent, run_inline
from t6.apps.agent.fake_resolve import FakeResolve
from t6.apps.agent.home import AgentHome
from t6.apps.agent.resolve_adapter import ResolveAdapter
from t6.bays.scan import FORMAT_VERSION, BayScans, BayScanReport
from t6.bays.stamps import BayStamps
from t6.ids import EntityKind, T6Id
from t6.projects.registry import Registered
from t6.integrations.resolve.agent_heartbeats import AgentHeartbeats
from t6.integrations.resolve.agent_jobs import OBSERVE, ClaimLost, Invalid, ResolveAgentJobs, agent_identity
from t6.verbs import VERBS, Done, Refused, catalogue
from test_person import MemoryRegistry
from test_resolve_agent import HEARTBEAT

HOST, REF, SERIAL = 'edit-a', 'Local/Show/Ep1', 'SERIAL-A'
NOW = dt.datetime(2026, 12, 3, 9, 30, tzinfo=dt.timezone.utc)
STAMP_A, STAMP_B = 't6t_' + 'a' * 32, 't6t_' + 'b' * 32
BEAT = {**HEARTBEAT, 'adapters': [{**HEARTBEAT['adapters'][0], 'kinds': ['resolve.plan', 'resolve.apply', 'resolve.observe']}, HEARTBEAT['adapters'][1]]}


class Bridge:
    """The agent's API calls answered in process by the server side, as `/v1/agent/*` answers them; `bay_of` ties a serial to a Bay."""

    def __init__(self, registry: MemoryRegistry, host: str, bays: dict[str, str]) -> None:
        self.jobs = ResolveAgentJobs(registry, lambda serial: (bays.get(serial.strip().casefold()), 'No Bays row has this serial'))
        self.actor = agent_identity(host)

    def agent_claim(self, kinds: Sequence[str] | None = None) -> dict[str, Any] | None:
        claim = self.jobs.claim(self.actor, None if kinds is None else list(kinds))
        return None if claim is None else {'job_id': claim.job_id, 'kind': claim.kind, 'payload': dict(claim.payload), 'dedupe_key': claim.dedupe_key,
                                           'token': claim.token, 'attempt': claim.attempt}

    def agent_heartbeat(self, report: dict[str, Any]) -> None:
        pass

    def agent_extend(self, job_id: int, token: str) -> None:
        self.jobs.extend(job_id, token, self.actor)

    def agent_check(self, job_id: int, token: str, state: dict[str, Any]) -> None:
        self.jobs.check(job_id, token, state, self.actor)

    def agent_report(self, job_id: int, token: str, data: dict[str, Any]) -> None:
        self.jobs.report(job_id, token, data, self.actor)

    def agent_fail(self, job_id: int, token: str, reason: str, data: dict[str, Any] | None = None) -> None:
        self.jobs.fail(job_id, token, reason, self.actor, data)


class BayStampCase(unittest.TestCase):
    def setUp(self) -> None:
        self.now = NOW.timestamp()
        self.registry = MemoryRegistry()
        self.addCleanup(self.registry.db.close)
        self.registry._clock = lambda: self.now
        self.registry._new_id = lambda: str(T6Id.mint(EntityKind.PROJECT))
        project = self.registry.register(actor='setup', idempotency_key='setup', notion_page_id='project')
        assert isinstance(project, Registered)
        self.project = project.project.id
        self.bay_a, self.bay_b = str(T6Id.mint(EntityKind.BAY)), str(T6Id.mint(EntityKind.BAY))
        with self.registry._transaction() as db:
            db.execute("INSERT INTO media_locations VALUES ('t6m_r', ?, ?, 'resolve-project', ?, 'resolve-project', 1, NULL)", (self.project, self.project, REF))
            db.executemany('INSERT INTO bays VALUES (?)', [(self.bay_a,), (self.bay_b,)])
        self.bays = {SERIAL.casefold(): self.bay_a}
        self.resolve = FakeResolve(project_name='Ep1', main_timeline='Ep1 v1')
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.tmp = Path(directory.name)
        self.stamps = BayStamps(self.registry)
        self.beat()

    def beat(self, host: str = HOST, *refs: str) -> None:
        AgentHeartbeats(self.registry).record(agent_identity(host), {**BEAT, 'projects': {'resolve': list(refs or (REF,)), 'premiere': []}})

    def jobs(self) -> ResolveAgentJobs:
        return ResolveAgentJobs(self.registry)

    def stamp(self, name: str, stamp: str | None) -> None:
        timeline = self.resolve._make_timeline(name, '01:00:00:00')
        if stamp is not None:
            timeline.markers[0] = {'color': 'Blue', 'name': 'T6', 'note': '', 'duration': 1, 'customData': stamp}

    def observe(self, serial: str = SERIAL) -> list[str | None]:
        """Queue one observation on HOST and run the real agent loop and Resolve adapter until it is idle."""
        with self.registry._transaction() as db:
            self.jobs().enqueue_observe(db, host=HOST, key=f'observe-{self.now}-{serial}')
        agent = Agent(Bridge(self.registry, HOST, self.bays), [ResolveAdapter(self.resolve.scriptapp, now=lambda: dt.datetime.fromtimestamp(self.now, dt.timezone.utc),
                                                                              serial=lambda: serial, restore_root=self.tmp / 'restore')],
                      AgentHome(self.tmp / 'agent'), runner=run_inline, version='0.0.0')
        outcomes: list[str | None] = []
        while (outcome := agent.run_once()) is not None:
            outcomes.append(outcome)
        return outcomes

    def bay_of(self, serial: str) -> tuple[str | None, str]:
        return self.bays.get(serial.strip().casefold()), 'No Bays row has this serial'

    def read(self) -> dict[str, Any]:
        outcome = self.stamps.read(self.project, self.bay_of)
        assert isinstance(outcome, Done), outcome
        return {bay['bay_id']: bay for bay in outcome.result['bays']}

    def scan(self, bay: str, *copies: dict[str, Any]) -> None:
        report = BayScanReport.model_validate(dict(format_version=FORMAT_VERSION, serial=SERIAL, scanner_version='1', scanned_at=NOW, resolve_version='20.3.1',
                                                   status='ok', local_copies=list(copies), errors=[]))
        BayScans(self.registry).ingest(report, bay, actor='scanner')


def copy(uuid: str, name: str = 'Ep1', folder: str = 'Show') -> dict[str, Any]:
    return dict(project_uuid=uuid, project_name=name, folder_path=folder, last_modified=1_700_000_000, timeline_count=2)


class ObservationTests(BayStampCase):
    def test_stamped_unstamped_and_duplicate_timelines_are_kept_with_their_bay_and_project_copy(self) -> None:
        self.stamp('SH010', STAMP_A)
        self.stamp('SH020', None)
        self.stamp('SH030', STAMP_A)  # a duplicate stamp stays as read
        self.assertEqual(self.observe(), ['done'])
        bay = self.read()[self.bay_a]
        self.assertEqual((bay['status'], bay['coverage']['status'], bay['coverage']['host']), ('observed', 'observed', HOST))
        [seen] = bay['copies']
        self.assertEqual((seen['project_name'], seen['project_unique_id'], seen['matched_by'], seen['status']), ('Ep1', 'fake-project-uuid', 'unique_id', 'observed'))
        self.assertEqual([(t['name'], t['stamp'], t['result']) for t in seen['timelines']],
                         [('Ep1 v1', None, 'no_stamp'), ('SH010', STAMP_A, 'stamped'), ('SH020', None, 'no_stamp'), ('SH030', STAMP_A, 'stamped')])
        self.assertEqual(self.read()[self.bay_b]['status'], 'no_observation')

    def test_a_stamp_round_trips_unchanged_and_a_renamed_timeline_keeps_it(self) -> None:
        self.stamp('SH010', STAMP_B)
        self.observe()
        before = {t['name']: t for t in self.read()[self.bay_a]['copies'][0]['timelines']}['SH010']
        self.resolve._timeline_named('SH010').name = 'SH010 renamed'
        self.now += 60
        self.observe()
        after = {t['name']: t for t in self.read()[self.bay_a]['copies'][0]['timelines']}['SH010 renamed']
        self.assertEqual((before['stamp'], after['stamp'], after['unique_id']), (STAMP_B, STAMP_B, before['unique_id']))
        self.assertEqual(len(self.read()[self.bay_a]['copies']), 1)  # the same project copy: the new read replaced the old

    def test_an_older_report_does_not_replace_a_newer_one(self) -> None:
        self.stamp('SH010', STAMP_A)
        self.now += 3600
        self.observe()
        self.resolve._timeline_named('SH010').markers.clear()
        self.now -= 3600
        self.observe()
        timelines = {t['name']: t for t in self.read()[self.bay_a]['copies'][0]['timelines']}
        self.assertEqual(timelines['SH010']['stamp'], STAMP_A)

    def test_a_project_without_a_unique_id_is_kept_by_name(self) -> None:
        self.resolve.project_unique_id = None
        self.observe()
        [seen] = self.read()[self.bay_a]['copies']
        self.assertEqual((seen['project_unique_id'], seen['matched_by']), (None, 'name'))

    def test_a_copy_the_scanner_knows_but_nobody_read_is_not_inspected_other_copies(self) -> None:
        self.scan(self.bay_a, copy('fake-project-uuid'), copy('other-uuid', folder='Archive'), copy('x', name='Other Show'))
        self.observe()
        bay = self.read()[self.bay_a]
        self.assertEqual([c['project_unique_id'] for c in bay['copies']], ['fake-project-uuid'])
        self.assertEqual(bay['other_copies'], [{'status': 'not_inspected: other_copies', 'project_name': 'Ep1', 'project_uuid': 'other-uuid', 'folder_path': 'Archive'}])

    def test_a_copy_read_by_name_is_not_also_an_other_copy(self) -> None:
        self.resolve.project_unique_id = None
        self.scan(self.bay_a, copy('scanned-uuid'), copy('x', name='Other Show'))
        self.observe()
        bay = self.read()[self.bay_a]
        self.assertEqual([c['matched_by'] for c in bay['copies']], ['name'])
        self.assertEqual(bay['other_copies'], [])

    def test_a_read_by_name_cannot_tell_which_of_two_same_named_copies_it_was_so_both_stay_other_copies(self) -> None:
        self.resolve.project_unique_id = None
        self.scan(self.bay_a, copy('u1'), copy('u2', folder='Archive'))
        self.observe()
        bay = self.read()[self.bay_a]
        self.assertEqual([c['project_uuid'] for c in bay['other_copies']], ['u1', 'u2'])

    def test_a_bay_with_only_a_scan_has_no_observation_and_its_copies_are_other_copies(self) -> None:
        self.scan(self.bay_b, copy('u1'))
        bay = self.read()[self.bay_b]
        self.assertEqual((bay['status'], bay['coverage'], bay['copies']), ('no_observation', None, []))
        self.assertEqual([c['status'] for c in bay['other_copies']], ['not_inspected: other_copies'])


class DistinctResultTests(BayStampCase):
    def statuses(self) -> tuple[str, str | None]:
        bay = self.read()[self.bay_a]
        return bay['status'], bay['coverage']['status'] if bay['coverage'] else None

    def test_each_not_inspected_reason_is_its_own_status(self) -> None:
        # Resolve closed after the agent saw it ready: the adapter's test call passed, the job's own connection finds nothing
        for expected, running, project_open in (('not_inspected: resolve_not_running', False, True), ('not_inspected: no_project_open', True, False)):
            self.resolve.running, self.resolve.project_open = running, project_open
            self.now += 60
            self.run_job_without_readiness()
            self.assertEqual(self.statuses(), (expected, expected))

    def run_job_without_readiness(self) -> None:
        """The job runs although Resolve closed since the readiness test (the race the report still has to name)."""
        from t6.apps.agent.adapter import Readiness
        with self.registry._transaction() as db:
            self.jobs().enqueue_observe(db, host=HOST, key=f'late-{self.now}')
        adapter = ResolveAdapter(self.resolve.scriptapp, inspect=lambda: Readiness(True, None, '20', ['Ep1']), serial=lambda: SERIAL,
                                 now=lambda: dt.datetime.fromtimestamp(self.now, dt.timezone.utc))
        agent = Agent(Bridge(self.registry, HOST, self.bays), [adapter], AgentHome(self.tmp / 'agent'), runner=run_inline, version='0.0.0')
        self.assertEqual(agent.run_once(), 'done')

    def test_scripting_unavailable_and_failed_are_their_own_statuses(self) -> None:
        from t6.apps.agent.adapter import Readiness

        def broken() -> Any:
            raise RuntimeError('DaVinciResolveScript cannot be imported')
        for connect, expected in ((broken, 'not_inspected: scripting_unavailable'),):
            with self.registry._transaction() as db:
                self.jobs().enqueue_observe(db, host=HOST, key='unavailable')
            adapter = ResolveAdapter(connect, inspect=lambda: Readiness(True, None, '20', ['Ep1']), serial=lambda: SERIAL,
                                     now=lambda: dt.datetime.fromtimestamp(self.now, dt.timezone.utc))
            Agent(Bridge(self.registry, HOST, self.bays), [adapter], AgentHome(self.tmp / 'agent'), runner=run_inline, version='0.0.0').run_once()
            self.assertEqual(self.statuses(), (expected, expected))

    def test_scripting_not_ready_is_failed_and_never_no_stamp(self) -> None:
        from t6.apps.agent.adapter import Readiness
        self.stamp('SH010', STAMP_A)

        class Woken:
            """Resolve just woken from sleep: the project is there, but a marker read answers None."""

            def __init__(self, target: Any) -> None:
                self.target = target

            def __getattr__(self, name: str) -> Any:
                value = getattr(self.target, name)
                if name == 'GetMarkers':
                    return lambda: None
                return (lambda *a: r if isinstance(r := value(*a), (str, int, float, bool, dict, list, type(None))) else Woken(r)) if callable(value) else value
        with self.registry._transaction() as db:
            self.jobs().enqueue_observe(db, host=HOST, key='woken')
        adapter = ResolveAdapter(lambda: Woken(self.resolve.connect()), inspect=lambda: Readiness(True, None, '20', ['Ep1']), serial=lambda: SERIAL,
                                 now=lambda: dt.datetime.fromtimestamp(self.now, dt.timezone.utc))
        Agent(Bridge(self.registry, HOST, self.bays), [adapter], AgentHome(self.tmp / 'agent'), runner=run_inline, version='0.0.0').run_once()
        bay = self.read()[self.bay_a]
        self.assertEqual((bay['status'], bay['coverage']['result'], bay['coverage']['reason'], bay['copies']), ('failed: scripting_not_ready', 'failed', 'scripting_not_ready', []))

    def test_a_failed_try_after_a_good_read_is_what_the_bay_says_now_and_the_old_read_stays(self) -> None:
        self.stamp('SH010', STAMP_A)
        self.observe()
        self.now += 60
        self.resolve.project_open = False
        self.run_job_without_readiness()
        bay = self.read()[self.bay_a]
        self.assertEqual(bay['status'], 'not_inspected: no_project_open')
        self.assertEqual([t['stamp'] for t in bay['copies'][0]['timelines']], [None, STAMP_A])

    def test_a_read_older_than_three_days_is_stale_and_keeps_its_timelines(self) -> None:
        self.stamp('SH010', STAMP_A)
        self.observe()
        self.now += 3 * 86400
        self.assertEqual(self.read()[self.bay_a]['status'], 'observed')
        self.now += 1
        bay = self.read()[self.bay_a]
        self.assertEqual((bay['status'], bay['copies'][0]['status'], bay['coverage']['status']), ('stale', 'stale', 'stale'))
        self.assertEqual([t['result'] for t in bay['copies'][0]['timelines']], ['no_stamp', 'stamped'])

    def test_the_statuses_are_all_different_from_each_other_and_from_no_stamp(self) -> None:
        statuses = {'observed', 'stale', 'no_observation', 'not_inspected: resolve_not_running', 'not_inspected: no_project_open',
                    'not_inspected: scripting_unavailable', 'not_inspected: other_copies', 'failed: scripting_not_ready'}
        self.assertEqual(len(statuses), 8)
        self.assertNotIn('no_stamp', statuses)


class Beating(Bridge):
    """The Bridge whose heartbeats reach the server side, as `/v1/agent/heartbeat` records them."""

    def __init__(self, registry: MemoryRegistry, host: str, bays: dict[str, str]) -> None:
        super().__init__(registry, host, bays)
        self.registry = registry

    def agent_heartbeat(self, report: dict[str, Any]) -> None:
        AgentHeartbeats(self.registry).record(self.actor, report)


class HeartbeatReasonTests(BayStampCase):
    """A Mac whose Resolve adapter is not ready never runs `resolve.observe`; its observed heartbeat names why, tied to the Bay by serial (#381)."""

    def heartbeat(self, *, process: bool = True, serial: str | None = SERIAL) -> None:
        """One round of the real agent loop: the adapter's readiness, with `process` as the Resolve process check, sent as the heartbeat."""
        adapter = ResolveAdapter(self.resolve.scriptapp, running=lambda: process, serial=lambda: SERIAL)
        agent = Agent(Beating(self.registry, HOST, self.bays), [adapter], AgentHome(self.tmp / 'beat'), runner=run_inline, version='0.0.0',
                      serial=None if serial is None else (lambda: serial))
        agent.run_once()

    def status(self) -> str:
        return str(self.read()[self.bay_a]['status'])

    def test_resolve_not_running_comes_from_the_heartbeat(self) -> None:
        self.resolve.running = False
        self.heartbeat(process=False)
        self.assertEqual(self.status(), 'not_inspected: resolve_not_running')
        self.assertEqual(self.read()[self.bay_b]['status'], 'no_observation')

    def test_scripting_unavailable_comes_from_the_heartbeat(self) -> None:
        self.resolve.running = False  # the process runs, but scriptapp answers None: scripting is off or not Local
        self.heartbeat(process=True)
        self.assertEqual(self.status(), 'not_inspected: scripting_unavailable')

    def test_no_project_open_comes_from_the_heartbeat(self) -> None:
        self.resolve.project_open = False
        self.heartbeat()
        self.assertEqual(self.status(), 'not_inspected: no_project_open')

    def test_a_fresh_observation_wins_over_a_not_ready_heartbeat(self) -> None:
        self.stamp('SH010', STAMP_A)
        self.observe()
        self.now += 60
        self.resolve.running = False
        self.heartbeat(process=False)
        bay = self.read()[self.bay_a]
        self.assertEqual((bay['status'], [t['stamp'] for t in bay['copies'][0]['timelines']]), ('observed', [None, STAMP_A]))

    def test_a_not_ready_heartbeat_replaces_stale(self) -> None:
        self.observe()
        self.now += 3 * 86400 + 1
        self.assertEqual(self.status(), 'stale')
        self.resolve.project_open = False
        self.heartbeat()
        bay = self.read()[self.bay_a]
        self.assertEqual((bay['status'], bay['copies'][0]['status']), ('not_inspected: no_project_open', 'stale'))

    def test_an_unobserved_heartbeat_does_not_count(self) -> None:
        self.resolve.running = False
        self.heartbeat(process=False)
        self.now += 91
        self.assertEqual(self.status(), 'no_observation')

    def test_a_heartbeat_without_a_serial_is_accepted_and_ties_to_no_bay(self) -> None:
        self.resolve.running = False
        self.heartbeat(process=False, serial=None)
        self.assertEqual(AgentHeartbeats(self.registry).get(HOST)['adapters'][0]['reason_code'], 'resolve_not_running')  # type: ignore[index]
        self.assertEqual(self.status(), 'no_observation')

    def test_a_serial_that_maps_to_no_bay_changes_nothing(self) -> None:
        self.resolve.running = False
        self.heartbeat(process=False, serial='UNKNOWN')
        self.assertEqual([bay['status'] for bay in self.read().values()], ['no_observation', 'no_observation'])

    def test_a_paused_agent_has_no_reason_code_and_leaves_the_bay_as_it_is(self) -> None:
        AgentHome(self.tmp / 'beat').set_pause('p_editor')
        self.heartbeat()
        self.assertIsNone(AgentHeartbeats(self.registry).get(HOST)['adapters'][0]['reason_code'])  # type: ignore[index]
        self.assertEqual(self.status(), 'no_observation')

    def test_the_codes_are_the_observe_paths_reasons(self) -> None:
        from t6.apps.agent.observe import NOT_INSPECTED
        from t6.integrations.resolve.agent_jobs import NOT_INSPECTED_REASONS
        self.assertEqual(set(NOT_INSPECTED), set(NOT_INSPECTED_REASONS))


class AgentRouteTests(BayStampCase):
    def test_a_serial_that_maps_to_no_bay_ends_the_job_refused_and_stores_nothing(self) -> None:
        self.stamp('SH010', STAMP_A)
        self.observe(serial='UNKNOWN')
        with self.registry._transaction() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM bay_stamp_observations').fetchone()[0], 0)
            self.assertEqual(db.execute('SELECT count(*) FROM bay_stamp_coverage').fetchone()[0], 0)
        job = self.jobs().queue.find(OBSERVE, states=['dead'])[0]
        self.assertEqual(json.loads(json.dumps(job.result))['value']['rule'], 'no_bay')

    def test_without_a_bay_lookup_nothing_is_stored(self) -> None:
        with self.registry._transaction() as db:
            job = self.jobs().enqueue_observe(db, host=HOST, key='k')
        jobs = ResolveAgentJobs(self.registry)
        claim = jobs.claim(agent_identity(HOST), [OBSERVE])
        assert claim is not None
        jobs.report(job, claim.token, {'serial': SERIAL, 'observed_at': NOW.isoformat(), 'result': 'not_inspected', 'reason': 'no_project_open',
                                       'resolve_version': None, 'project': None, 'timelines': []}, agent_identity(HOST))
        with self.registry._transaction() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM bay_stamp_coverage').fetchone()[0], 0)

    def test_a_malformed_report_is_refused_and_the_job_stays_claimed(self) -> None:
        with self.registry._transaction() as db:
            job = self.jobs().enqueue_observe(db, host=HOST, key='k')
        jobs = ResolveAgentJobs(self.registry, lambda serial: (self.bay_a, ''))
        claim = jobs.claim(agent_identity(HOST), [OBSERVE])
        assert claim is not None
        good: dict[str, Any] = {'serial': SERIAL, 'observed_at': NOW.isoformat(), 'result': 'observed', 'reason': None, 'resolve_version': '20',
                                'project': {'name': 'Ep1', 'unique_id': 'u', 'matched_by': 'unique_id'},
                                'timelines': [{'name': 'T', 'unique_id': 't', 'stamp': STAMP_A, 'result': 'stamped'}]}
        bads = [{**good, 'result': 'clean'}, {**good, 'timelines': [{'name': 'T', 'unique_id': 't', 'stamp': None, 'result': 'stamped'}]},
                {**good, 'timelines': [{'name': 'T', 'unique_id': 't', 'stamp': STAMP_A, 'result': 'no_stamp'}]},
                {**good, 'timelines': [{'name': 'T', 'unique_id': 't'}]}, {**good, 'project': None}, {**good, 'observed_at': '2026-12-03T09:30:00'},
                {**good, 'serial': ''}, {**good, 'project': {'name': 'Ep1', 'unique_id': None, 'matched_by': 'unique_id'}},
                {**good, 'result': 'not_inspected', 'reason': 'unreachable', 'project': None, 'timelines': []},
                {**good, 'result': 'not_inspected', 'reason': 'no_project_open'}, {**good, 'result': 'failed', 'reason': None, 'project': None, 'timelines': []}]
        for bad in bads:
            with self.subTest(bad=bad), self.assertRaises(Invalid):
                jobs.report(job, claim.token, bad, agent_identity(HOST))
        jobs.report(job, claim.token, good, agent_identity(HOST))
        with self.assertRaises(ClaimLost):
            jobs.report(job, claim.token, good, agent_identity(HOST))

    def test_a_claim_whose_kinds_leave_out_observe_never_returns_one(self) -> None:
        with self.registry._transaction() as db:
            job = self.jobs().enqueue_observe(db, host=HOST, key='k')
        jobs = self.jobs()
        for kinds in ([], ['resolve.plan'], ['resolve.plan', 'resolve.apply'], ['premiere.probe']):
            with self.subTest(kinds=kinds):
                self.assertIsNone(jobs.claim(agent_identity(HOST), kinds))
        self.assertEqual(self.jobs().job(job).state, 'queued')  # type: ignore[union-attr]
        claim = jobs.claim(agent_identity(HOST), [OBSERVE])
        assert claim is not None
        self.assertEqual((claim.job_id, claim.kind), (job, OBSERVE))


class QueueTests(BayStampCase):
    def queued(self) -> list[tuple[str, str]]:
        with self.registry._transaction() as db:
            return db.execute("SELECT queue, state FROM internal_jobs WHERE kind = 'resolve.observe' ORDER BY id").fetchall()

    def test_refresh_queues_a_read_only_observation_on_each_mac_with_the_project_open(self) -> None:
        self.beat('edit-b', REF)
        self.beat('edit-c', 'Local/Show/Other')
        outcome = self.stamps.refresh(self.project, None, 'k1')
        assert isinstance(outcome, Done)
        self.assertEqual([q['host'] for q in outcome.result['queued']], ['edit-a', 'edit-b'])
        self.assertEqual(self.queued(), [('agent-edit-a', 'queued'), ('agent-edit-b', 'queued')])
        again = self.stamps.refresh(self.project, None, 'k1')
        assert isinstance(again, Done)
        self.assertEqual(again.result, outcome.result)
        other = self.stamps.refresh(self.project, None, 'k2')  # a job already waiting on the Mac is reused
        assert isinstance(other, Done)
        self.assertEqual(other.result, outcome.result)
        self.assertEqual(len(self.queued()), 2)

    def test_refresh_without_the_project_open_anywhere_is_refused(self) -> None:
        self.beat(HOST, 'Local/Show/Other')
        refused = self.stamps.refresh(self.project, None, None)
        assert isinstance(refused, Refused)
        self.assertEqual(refused.rule, 'not_open')
        self.assertEqual(self.queued(), [])
        unlinked = self.stamps.refresh('t6p_' + 'f' * 32, None, None)
        assert isinstance(unlinked, Refused)
        self.assertEqual(unlinked.rule, 'project')

    def test_the_schedule_queues_hosts_with_an_open_project_and_an_adapter_that_runs_the_kind(self) -> None:
        self.beat('edit-b')
        AgentHeartbeats(self.registry).record(agent_identity('edit-c'), {**BEAT, 'projects': {'resolve': [], 'premiere': []}})  # nothing open
        AgentHeartbeats(self.registry).record(agent_identity('edit-d'), {**HEARTBEAT, 'projects': {'resolve': [REF], 'premiere': []}})  # an older agent
        self.now += 1000  # edit-a and edit-b beat 1000 s ago: unobserved
        self.beat('edit-e')
        queued = self.jobs().enqueue_observations('slot-1')
        repeated = self.jobs().enqueue_observations('slot-1')
        self.assertEqual(self.queued(), [('agent-edit-e', 'queued')])
        self.assertEqual(queued, repeated)

    def test_the_schedule_never_queues_a_write_kind(self) -> None:
        self.jobs().enqueue_observations('slot-1')
        with self.registry._transaction() as db:
            kinds = {row[0] for row in db.execute('SELECT DISTINCT kind FROM internal_jobs').fetchall()}
        self.assertEqual(kinds, {OBSERVE})


class CatalogueTests(unittest.TestCase):
    def test_the_verbs_are_in_the_catalogue(self) -> None:
        entries = {(e['noun'], e['verb']): e for e in catalogue()}
        self.assertTrue(entries[('bay', 'stamps')]['read_only'])
        self.assertFalse(entries[('bay', 'stamps refresh')]['read_only'])
        self.assertEqual(entries[('bay', 'stamps')]['input_schema']['required'], ['project'])

    def test_the_cli_takes_bay_stamps_and_bay_stamps_refresh(self) -> None:
        from t6.apps.cli import _build_parser
        root = _build_parser()
        read = root.parse_args(['bay', 'stamps', 't6p_x'])
        refresh = root.parse_args(['bay', 'stamps', 'refresh', 't6p_x', '--idempotency-key', 'k'])
        self.assertEqual((read.target, refresh.target, refresh.idempotency_key), (['t6p_x'], ['refresh', 't6p_x'], 'k'))
        self.assertEqual([v.verb for v in VERBS if v.noun == 'bay' and v.verb.startswith('stamps')], ['stamps', 'stamps refresh'])


class ThroughTheServerTests(unittest.TestCase):
    """The verbs and the agent routes over HTTP, with the Bays rows in the fake Notion (the serial maps to its Bay as for a bay scan report)."""

    def setUp(self) -> None:
        import os
        from unittest.mock import patch

        from http_helper import start_test_server
        from t6.bays.bay import BayStore
        from t6.client import Client
        from t6.integrations.notion.generated import BaysRow
        from t6.integrations.notion.testing import FakeNotion, rich_text, title
        from t6.persons.person import People
        from t6.preview import PreviewTokens
        from t6.projects.registry.sqlite import SqliteProjectRegistry
        from t6.apps.server.http import make_server
        from t6.apps.server.queue import JobQueue
        from t6.apps.server.verbs import VerbAPI
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.now = NOW.timestamp()
        notion = FakeNotion()
        notion.add_snapshot_data_source('bays', 'bays')
        pages = {name: notion.add_page('bays', {'Name': title(name), 'Serial Number': rich_text(serial)}) for name, serial in (('Bay A', SERIAL), ('Bay B', 'SERIAL-B'))}
        self.registry = SqliteProjectRegistry(tmp.name + '/registry', clock=lambda: self.now)
        store = BayStore(self.registry)
        rows = [BaysRow.from_page(page) for page in pages.values()]
        entries = store.migrate(rows, actor='setup', apply=True, digest=store.migrate(rows, actor='setup')['digest'])['entries']
        self.bay = {entry['page_id']: entry['t6_id'] for entry in entries}[str(pages['Bay A']['id']).replace('-', '')]
        self.registry._new_id = lambda: str(T6Id.mint(EntityKind.PROJECT))
        registered = self.registry.register(actor='setup', idempotency_key='setup', notion_page_id='project')
        assert isinstance(registered, Registered)
        self.project = registered.project.id
        with self.registry._transaction() as db:
            db.execute("INSERT INTO media_locations VALUES ('t6m_r', ?, ?, 'resolve-project', ?, 'resolve-project', 1, NULL)", (self.project, self.project, REF))
        grants = {'munki': frozenset({'operator'}), 'reports': frozenset({'unmasked'})}
        secrets = {'agent-secret': agent_identity(HOST), 'staff-secret': 'munki', 'reports-secret': 'reports', 'scanner-secret': 'bay-scanner'}
        api = VerbAPI(People(self.registry, PreviewTokens('key'), grants), JobQueue(tmp.name + '/queue'), secrets, lambda _: notion.client(), data_sources={'bays': 'bays'})
        env = patch.dict(os.environ, {'T6_NOTION_TOKEN': 'fake', 'T6_PREVIEW_SIGNING_KEY': 'key'})
        env.start()
        self.addCleanup(env.stop)
        server = make_server(('127.0.0.1', 0), api)
        thread = start_test_server(server)
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        url = f'http://127.0.0.1:{server.server_port}'
        self.agent, self.staff, self.reports, self.scanner = (Client(url, secret) for secret in ('agent-secret', 'staff-secret', 'reports-secret', 'scanner-secret'))

    def test_refresh_then_the_agent_reads_then_bay_stamps_shows_it(self) -> None:
        from t6.verbs import BayStampsInput, BayStampsRefreshInput
        self.agent.agent_heartbeat({**BEAT, 'projects': {'resolve': [REF], 'premiere': []}})
        queued = self.staff.bay_stamps_refresh(BayStampsRefreshInput(project=self.project, idempotency_key='k'))
        assert isinstance(queued, Done), queued
        [job] = queued.result['queued']
        self.assertEqual(job['host'], HOST)
        self.assertIsNone(self.agent.agent_claim(['resolve.plan', 'resolve.apply']))  # the claim's kinds leave out resolve.observe
        resolve = FakeResolve(project_name='Ep1', main_timeline='Ep1 v1')
        resolve._make_timeline('SH010', '01:00:00:00').markers[0] = {'color': 'Blue', 'name': 'T6', 'note': '', 'duration': 1, 'customData': STAMP_A}
        with tempfile.TemporaryDirectory() as tmp:
            adapter = ResolveAdapter(resolve.scriptapp, now=lambda: NOW, serial=lambda: SERIAL.lower())
            agent = Agent(self.agent, [adapter], AgentHome(Path(tmp)), runner=run_inline, version='0.0.0')
            self.assertEqual(agent.run_once(), 'done')
        shown = self.reports.bay_stamps(BayStampsInput(project=self.project))
        assert isinstance(shown, Done), shown
        bays = {bay['bay_id']: bay for bay in shown.result['bays']}
        self.assertEqual(bays[self.bay]['status'], 'observed')
        self.assertEqual([(t['name'], t['stamp']) for t in bays[self.bay]['copies'][0]['timelines']], [('Ep1 v1', None), ('SH010', STAMP_A)])
        others = [bay for bay_id, bay in bays.items() if bay_id != self.bay]
        self.assertEqual([bay['status'] for bay in others], ['no_observation'])
        self.assertIsInstance(self.staff.bay_stamps(BayStampsInput(project=self.project)), Done)

    def test_timeline_conflicts_reads_the_stamps_over_the_api_and_says_the_project_server_id_is_unknown_without_an_inventory(self) -> None:
        from t6.verbs import TimelineConflictsInput
        shown = self.reports.timeline_conflicts(TimelineConflictsInput(project=self.project))
        assert isinstance(shown, Done), shown
        self.assertEqual((shown.result['duplicates'], shown.result['unstamped'], shown.result['coverage']['complete']), ([], [], False))
        self.assertEqual(shown.result['canonical']['reason'], 'server_project_id_unknown')
        self.assertIsInstance(self.scanner.timeline_conflicts(TimelineConflictsInput(project=self.project)), Refused)

    def test_a_not_ready_heartbeat_with_a_serial_shows_its_reason_on_the_bay(self) -> None:
        from t6.verbs import BayStampsInput
        adapter = {**BEAT['adapters'][0], 'ready': False, 'reason': 'Resolve has no open project', 'reason_code': 'no_project_open'}
        self.agent.agent_heartbeat({**BEAT, 'serial': SERIAL.lower(), 'adapters': [adapter], 'projects': {'resolve': [], 'premiere': []}})
        shown = self.reports.bay_stamps(BayStampsInput(project=self.project))
        assert isinstance(shown, Done), shown
        self.assertEqual({bay['bay_id']: bay['status'] for bay in shown.result['bays']}[self.bay], 'not_inspected: no_project_open')

    def test_a_service_that_may_only_post_bay_scans_cannot_queue_or_read_stamps(self) -> None:
        from t6.verbs import BayStampsInput, BayStampsRefreshInput
        self.assertIsInstance(self.scanner.bay_stamps(BayStampsInput(project=self.project)), Refused)
        self.assertIsInstance(self.scanner.bay_stamps_refresh(BayStampsRefreshInput(project=self.project)), Refused)


class ScheduleLoopTests(BayStampCase):
    def test_the_loop_queues_the_read_kind_at_each_boundary_and_never_at_start(self) -> None:
        from t6.apps.server.observe_schedule import observe_every, run_forever

        class Stop(Exception):
            pass
        sleeps: list[float] = []
        clock = {'now': 1000.0}

        def sleep(seconds: float) -> None:
            sleeps.append(seconds)
            clock['now'] += seconds
            if len(sleeps) == 2:
                raise Stop()
        self.assertEqual(self.queued(), 0)
        with self.assertRaises(Stop):
            run_forever(self.registry, 600.0, clock=lambda: clock['now'], sleep=sleep)
        self.assertEqual(sleeps, [200.0, 600.0])  # to 1200, then to 1800: nothing was queued before the first boundary
        self.assertEqual(self.queued(), 1)  # the first slot queued HOST; the second stopped before it ran
        self.assertEqual((observe_every({}), observe_every({'T6_BAY_STAMP_OBSERVE_SECONDS': '0'}), observe_every({'T6_BAY_STAMP_OBSERVE_SECONDS': '60'})),
                         (21600.0, None, 60.0))

    def queued(self) -> int:
        with self.registry._transaction() as db:
            return int(db.execute("SELECT count(*) FROM internal_jobs WHERE kind = 'resolve.observe'").fetchone()[0])


class DocsTests(unittest.TestCase):
    ROOT = Path(__file__).resolve().parents[1]

    def test_the_design_is_accepted_and_names_the_agent_and_the_adr_has_the_amendment(self) -> None:
        design = (self.ROOT / 'docs' / 'bay-stamp-observation.md').read_text()
        self.assertIn('Status: **accepted**', design)
        self.assertNotIn('proposed', design.lower())
        delivery = design[design.index('## Delivery'):design.index('## Bay prerequisites')]
        self.assertIn('T6 agent', delivery)
        self.assertIn('resolve.observe', delivery)
        self.assertNotIn('Ansible playbook in t6-munki-repo runs it', design)
        adr = (self.ROOT / 'docs' / 'adr' / '0008-bay-scanner-boundary.md').read_text()
        self.assertIn('## Amendment 2026-12-03', adr)
        self.assertIn('resolve.observe', adr)
