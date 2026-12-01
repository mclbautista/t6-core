"""The Resolve agent protocol through the t6 API: identities, claim, lease, plan and apply jobs, against a fake agent and the in-memory t6 database (#786, spec #771)."""
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from t6.person import People, agent_host
from t6.preview import PreviewTokens
from t6.resolve.agent_jobs import ResolveAgentJobs, Refusal, fingerprint
from t6.server.app import Request, Response
from t6.server.queue import JobQueue
from t6.server.verbs import VerbAPI, request_line
from test_person import MemoryRegistry

T0 = 1_800_000_000.0
PROJECT = 'Feature_Cut'
SECRETS = {'mini-secret': 'resolve-agent:mini', 'studio-secret': 'resolve-agent:studio', 'worker-secret': 'worker'}


class Flow:
    """The API and an in-memory registry with a `vfx_prep` Package, wired in process."""

    def __init__(self, test: unittest.TestCase) -> None:
        self.now = T0
        self.registry = MemoryRegistry()
        test.addCleanup(self.registry.db.close)
        self.registry._clock = lambda: self.now
        directory = tempfile.TemporaryDirectory()
        test.addCleanup(directory.cleanup)
        self.registry.db.execute("INSERT INTO projects VALUES ('proj', 1, 'SHOW', 'SHOW', 'in', 0)")
        self.registry.db.execute("INSERT INTO deliverables VALUES ('cut', 'proj', 'FTR', NULL, NULL, NULL)")
        self.registry.db.execute("INSERT INTO packages VALUES ('pkg', 'cut', 'vfx_prep', 'owner', 'x', 'owner', NULL, '{}', '[]', 'prepared', NULL, 1)")
        self.registry.db.execute("INSERT INTO packages VALUES ('del', 'cut', 'delivery', 'owner', 'x', 'owner', NULL, '{}', '[]', 'prepared', NULL, 1)")
        self.api = VerbAPI(People(self.registry, PreviewTokens('signing')), JobQueue(Path(directory.name) / 'queue'), SECRETS, lambda _: None)
        self.jobs = ResolveAgentJobs(self.registry)

    def post(self, action: str, data: dict[str, Any], secret: str = 'mini-secret') -> tuple[int, Any]:
        response = self.api(Request('POST', '/v1/agent/' + action, {'Authorization': 'Bearer ' + secret}, json.dumps(data).encode()))
        return response.status, response.body

    def plan(self, host: str = 'mini', key: str = 'p1', project: str = PROJECT, package: str = 'pkg') -> tuple[int, bool]:
        with self.registry._transaction() as db:
            return self.jobs.enqueue_plan(db, package=package, host=host, resolve_project=project, read={'what': 'markers'}, key=key)

    def apply(self, plan_job: int, key: str = 'a1') -> tuple[int, bool]:
        with self.registry._transaction() as db:
            return self.jobs.enqueue_apply(db, plan_job=plan_job, operations=[{'op': 'marker.add', 'frame': 86400}], key=key)

    def state(self, job_id: int) -> str:
        return str(self.jobs.queue.get(job_id).state)  # type: ignore[union-attr]

    def result(self, job_id: int) -> Any:
        with self.registry._transaction() as db:
            return self.jobs.result(db, job_id)


class FakeAgent:
    """What an agent does with one job, as the protocol asks: read, report, re-read, `begin`, back up, write, report."""

    def __init__(self, flow: Flow, secret: str, resolve: dict[str, Any], version: str = '19.1.2') -> None:
        self.flow, self.secret, self.resolve, self.version = flow, secret, resolve, version
        self.writes: list[dict[str, Any]] = []

    def claim(self) -> dict[str, Any] | None:
        status, body = self.flow.post('claim', {}, self.secret)
        assert status == 200
        return body['job']  # type: ignore[no-any-return]

    def run_plan(self, job: dict[str, Any]) -> None:
        status, body = self.flow.post('report', {'job_id': job['job_id'], 'token': job['token'], 'data': {'resolve_version': self.version, 'state': self.resolve}}, self.secret)
        assert (status, body) == (200, {'accepted': True}), (status, body)

    def run_apply(self, job: dict[str, Any]) -> tuple[int, Any]:
        ids = {'job_id': job['job_id'], 'token': job['token']}
        status, body = self.flow.post('begin', {**ids, 'data': {'resolve_version': self.version, 'state': self.resolve}}, self.secret)
        if body != {'accepted': True}:
            return status, body
        self.writes.extend(job['payload']['operations'])
        return self.flow.post('report', {**ids, 'data': {'resolve_version': self.version, 'restore_point': 'turnover/backup-1.drp', 'result': {'applied': 1}}}, self.secret)


class AgentProtocolTests(unittest.TestCase):
    def setUp(self) -> None:
        self.flow = Flow(self)
        self.mini = FakeAgent(self.flow, 'mini-secret', {'markers': [], 'tc': '01:00:00:00'})
        self.studio = FakeAgent(self.flow, 'studio-secret', {'markers': [], 'tc': '01:00:00:00'}, version='19.0.3')

    def planned(self, agent: FakeAgent, host: str, key: str = 'p1', project: str = PROJECT) -> int:
        plan_id, _ = self.flow.plan(host, key, project)
        job = agent.claim()
        assert job and job['job_id'] == plan_id and job['kind'] == 'resolve.plan'
        agent.run_plan(job)
        return plan_id

    def test_identity_names_its_host_and_only_agents_call_the_agent_routes(self) -> None:
        self.assertEqual((agent_host('resolve-agent:mini'), agent_host('resolve-agent:Bad_Host'), agent_host('worker'), agent_host('resolve-agent:')), ('mini', None, None, None))
        self.assertEqual(self.flow.post('claim', {}, 'worker-secret')[0], 403)
        self.assertEqual(self.flow.post('claim', {}, 'nobody')[0], 401)
        response = self.flow.api(Request('POST', '/v1/commands', {'Authorization': 'Bearer mini-secret'}, b'{}'))
        self.assertEqual(response.status, 403)  # an agent identity holds no verb permission
        with self.assertRaises(ValueError):
            VerbAPI(People(self.flow.registry, PreviewTokens('signing')), JobQueue(':memory:'), {'x': 'resolve-agent:Bad_Host'}, lambda _: None)
        self.assertIn(' verb=agent ', request_line('/v1/agent/claim', 'resolve-agent:mini', Response(200, {}), 0.0, {}))

    def test_an_agent_claims_only_its_own_hosts_jobs(self) -> None:
        studio_job, _ = self.flow.plan('studio')
        self.assertIsNone(self.mini.claim())
        job = self.studio.claim()
        assert job
        self.assertEqual((job['job_id'], job['payload']['host']), (studio_job, 'studio'))
        self.assertEqual(self.flow.post('report', {'job_id': studio_job, 'token': job['token'], 'data': {'resolve_version': '1', 'state': {}}}, 'mini-secret')[0], 404)

    def test_plan_then_apply_records_host_resolve_version_and_restore_point(self) -> None:
        plan_id = self.planned(self.mini, 'mini')
        plan = self.flow.result(plan_id)
        self.assertEqual((plan['outcome'], plan['result']['host'], plan['result']['resolve_version']), ('done', 'mini', '19.1.2'))
        self.assertEqual(plan['result']['fingerprint'], fingerprint(self.mini.resolve))
        apply_id, created = self.flow.apply(plan_id)
        self.assertTrue(created)
        job = self.mini.claim()
        assert job
        self.assertEqual((job['kind'], job['payload']['fingerprint']), ('resolve.apply', plan['result']['fingerprint']))
        self.assertEqual(self.mini.run_apply(job), (200, {'accepted': True}))
        done = self.flow.result(apply_id)['result']
        self.assertEqual((done['host'], done['resolve_version'], done['restore_point'], done['result']), ('mini', '19.1.2', 'turnover/backup-1.drp', {'applied': 1}))
        self.assertEqual(self.mini.writes, [{'op': 'marker.add', 'frame': 86400}])
        self.assertEqual(self.flow.registry.db.execute('SELECT COUNT(*) FROM resolve_agent_leases').fetchone(), (0,))

    def test_two_hosts_cannot_hold_a_write_on_the_same_resolve_project(self) -> None:
        mini_plan, studio_plan = self.planned(self.mini, 'mini'), self.planned(self.studio, 'studio', 'p2')
        mini_apply, _ = self.flow.apply(mini_plan)
        studio_apply, _ = self.flow.apply(studio_plan, 'a2')  # both queued before either is claimed
        mini_job = self.mini.claim()
        assert mini_job
        self.assertIsNone(self.studio.claim())  # the lease is mini's: studio's job ends, final
        self.assertEqual(self.flow.state(studio_apply), 'dead')
        refusal = self.flow.result(studio_apply)
        self.assertEqual((refusal['outcome'], refusal['rule'], refusal['host']), ('refused', 'project_open_elsewhere', 'studio'))
        self.assertEqual(self.flow.registry.db.execute('SELECT host, job_id FROM resolve_agent_leases').fetchall(), [('mini', mini_apply)])
        # a new call is refused up front while the lease holds, and goes through once the holder is done
        with self.assertRaises(Refusal) as caught:
            self.flow.plan('studio', 'p3')
        self.assertEqual(caught.exception.rule, 'project_open_elsewhere')
        self.assertEqual(self.mini.run_apply(mini_job), (200, {'accepted': True}))
        self.flow.plan('studio', 'p3')

    def test_a_lease_ends_when_the_holder_stops_and_a_second_write_on_the_same_host_is_refused_while_it_runs(self) -> None:
        plan_id = self.planned(self.mini, 'mini')
        first, _ = self.flow.apply(plan_id)
        second, _ = self.flow.apply(plan_id, 'a2')
        job = self.mini.claim()
        assert job and job['job_id'] == first
        self.assertIsNone(self.mini.claim())
        self.assertEqual((self.flow.state(second), self.flow.result(second)['rule']), ('dead', 'project_busy'))
        self.flow.now += 301  # the agent stopped: its lease runs out, the job is buried, the project is free again
        third, _ = self.flow.apply(plan_id, 'a3')
        job = self.mini.claim()  # the claim buries the first job, then takes the lease
        assert job
        self.assertEqual((job['job_id'], self.flow.state(first)), (third, 'dead'))
        self.assertEqual(self.flow.registry.db.execute('SELECT job_id FROM resolve_agent_leases').fetchone(), (third,))

    def test_an_apply_whose_fingerprint_does_not_match_the_reported_state_is_refused_and_writes_nothing(self) -> None:
        plan_id = self.planned(self.mini, 'mini')
        apply_id, _ = self.flow.apply(plan_id)
        job = self.mini.claim()
        assert job
        self.mini.resolve['markers'].append({'frame': 5})  # someone edited the project after the plan
        status, body = self.mini.run_apply(job)
        self.assertEqual((status, body['accepted'], body['rule']), (200, False, 'state_changed'))
        self.assertEqual(self.mini.writes, [])
        self.assertEqual((self.flow.state(apply_id), self.flow.result(apply_id)['rule']), ('dead', 'state_changed'))
        self.assertEqual(self.flow.registry.db.execute('SELECT COUNT(*) FROM resolve_agent_leases').fetchone(), (0,))

    def test_a_report_cannot_skip_the_fingerprint_check(self) -> None:
        plan_id = self.planned(self.mini, 'mini')
        self.flow.apply(plan_id)
        job = self.mini.claim()
        assert job
        data = {'resolve_version': '19.1.2', 'restore_point': 'x.drp'}
        self.assertEqual(self.flow.post('report', {'job_id': job['job_id'], 'token': job['token'], 'data': data})[0], 400)

    def test_failures_are_final_and_a_new_call_makes_a_new_job(self) -> None:
        plan_id = self.planned(self.mini, 'mini')
        apply_id, _ = self.flow.apply(plan_id)
        job = self.mini.claim()
        assert job
        status, _ = self.flow.post('fail', {'job_id': apply_id, 'token': job['token'], 'reason': 'Resolve crashed', 'data': {'restore_point': 'b.drp', 'resolve_version': '19.1.2'}})
        self.assertEqual(status, 200)
        self.assertEqual((self.flow.state(apply_id), self.flow.result(apply_id)['restore_point']), ('dead', 'b.drp'))
        self.assertIsNone(self.mini.claim())  # never run again
        self.assertEqual(self.flow.post('report', {'job_id': apply_id, 'token': job['token'], 'data': {}})[0], 409)
        self.assertEqual(self.flow.apply(plan_id), (apply_id, False))  # the same key is the same job, not a retry
        again, created = self.flow.apply(plan_id, 'a2')
        self.assertTrue(created)
        self.assertNotEqual(again, apply_id)
        self.assertEqual(self.flow.state(again), 'queued')

    def test_an_apply_needs_a_finished_plan_operations_and_a_vfx_prep_package(self) -> None:
        plan_id, _ = self.flow.plan('mini')
        with self.assertRaises(Refusal) as caught:
            self.flow.apply(plan_id)  # the plan job has not reported
        self.assertEqual(caught.exception.rule, 'plan')
        job = self.mini.claim()
        assert job
        self.mini.run_plan(job)
        with self.assertRaises(Refusal) as caught:
            with self.flow.registry._transaction() as db:
                self.flow.jobs.enqueue_apply(db, plan_job=plan_id, operations=[], key='x')
        self.assertEqual(caught.exception.rule, 'operations')
        with self.assertRaises(Refusal) as caught:
            self.flow.plan(package='del')
        self.assertEqual(caught.exception.rule, 'package')
        with self.assertRaises(Refusal) as caught:
            self.flow.plan(host='Bad_Host')
        self.assertEqual(caught.exception.rule, 'host')

    def test_extend_keeps_the_lease_and_a_stale_token_loses_the_claim(self) -> None:
        plan_id = self.planned(self.mini, 'mini')
        apply_id, _ = self.flow.apply(plan_id)
        job = self.mini.claim()
        assert job
        self.flow.now += 200
        self.assertEqual(self.flow.post('extend', {'job_id': apply_id, 'token': job['token']}), (200, {'accepted': True}))
        self.flow.now += 200  # past the first lease, inside the extended one
        with self.assertRaises(Refusal):
            self.flow.plan('studio', 'p9')
        self.assertEqual(self.flow.post('extend', {'job_id': apply_id, 'token': 'stale'})[0], 409)


if __name__ == '__main__':
    unittest.main()
