"""The Resolve agent API (#786, spec #771): per-host identities, claim for host, one write lease per Resolve project, plan and apply jobs
with a state fingerprint, and reports with host, Resolve version and restore point. A fake agent drives it through `t6.client.Client`
against the in-memory registry."""
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any, cast

from t6.client import APIError, Client
from t6.persons.person import People
from t6.preview import PreviewTokens
from t6.apps.ops.queue_dismiss import JobDismissals
from t6.integrations.resolve.agent_heartbeats import UNOBSERVED_SECONDS, AgentHeartbeats
from t6.integrations.resolve.agent_jobs import FingerprintMismatch, Invalid, ProjectBusy, ProjectOpenElsewhere, ResolveAgentJobs, agent_host, agent_identity, fingerprint
from t6.apps.server.app import Request, Response
from t6.apps.server.queue import JobQueue
from t6.apps.server.verbs import VerbAPI
from test_person import MemoryRegistry

REF = 'Local/Show/Ep1'
STATE = {'timelines': [{'name': 'Ep1', 'start': '01:00:00:00', 'markers': [{'frame': 0, 'name': 'A'}]}]}
RESTORE = {'drp': '/Turnover/backtrack/Ep1.drp', 'drt': '/Turnover/backtrack/Ep1.drt', 'otio': '/Turnover/backtrack/Ep1.otio'}
OPS = [{'op': 'rename_timeline', 'from': 'Ep1', 'to': 'Ep1_v2'}]


def outcome(record: Any) -> Any:
    """What a finished job answered: its stored outcome."""
    return cast(Any, record.result)['value']


class InProcessClient(Client):
    """The typed client with its HTTP call replaced by the API object, in the same process."""

    def __init__(self, api: VerbAPI, secret: str) -> None:
        super().__init__('http://api.test', secret)
        self.api = api

    def _request(self, path: str, inputs: Any = None, *, idempotency_key: str | None = None) -> Any:
        response = self.api(Request('POST', path, {'Authorization': 'Bearer ' + self.secret}, json.dumps(inputs or {}).encode()))
        if response.status != 200:
            raise APIError(f'API returned HTTP {response.status}: {json.dumps(response.body)}', response.status)
        return dict(response.body or {})


class FakeAgent:
    """What the executor does, with a fake Resolve whose state is `state`."""

    def __init__(self, api: VerbAPI, secret: str, state: dict[str, Any], version: str = '20.2') -> None:
        self.client, self.state, self.version = InProcessClient(api, secret), state, version
        self.written: list[Any] = []

    def run_once(self) -> bool:
        job = self.client.agent_claim()
        if job is None:
            return False
        payload = job['payload']
        if job['kind'] == 'resolve.plan':
            self.client.agent_report(job['job_id'], job['token'], {'resolve_version': self.version, 'state': self.state})
        elif job['kind'] == 'resolve.apply':
            try:
                self.client.agent_check(job['job_id'], job['token'], self.state)
            except APIError as error:
                if error.status == 409:
                    return True  # the API ended the job; nothing was written
                raise
            self.written.extend(payload['operations'])
            self.client.agent_report(job['job_id'], job['token'], {'resolve_version': self.version, 'restore_point': RESTORE, 'validation': {'ok': True}})
        else:
            self.client.agent_report(job['job_id'], job['token'], {'premiere_version': '25.1', 'structure': {'sequences': 2}, 'xml': payload['turnover'] + '/probe.xml'})
        return True


class Flow:
    def __init__(self, test: unittest.TestCase) -> None:
        self.registry = MemoryRegistry()
        test.addCleanup(self.registry.db.close)
        directory = tempfile.TemporaryDirectory()
        test.addCleanup(directory.cleanup)
        self.api = VerbAPI(People(self.registry, PreviewTokens('signing')), JobQueue(Path(directory.name) / 'queue'),
                           {'secret-a': agent_identity('edit-a'), 'secret-b': agent_identity('edit-b'), 'mcp-secret': 'mcp'}, lambda _: None)
        self.jobs = ResolveAgentJobs(self.registry)
        self.a, self.b = FakeAgent(self.api, 'secret-a', STATE), FakeAgent(self.api, 'secret-b', STATE)

    def enqueue(self, method: str, **args: Any) -> int:
        with self.registry._transaction() as db:
            return int(getattr(self.jobs, method)(db, **args))

    def plan(self, host: str = 'edit-a', agent: FakeAgent | None = None, key: str = 'plan-1') -> tuple[int, str]:
        job = self.enqueue('enqueue_plan', host=host, resolve_project=REF, key=key)
        self.assertRan(agent or self.a)
        return job, fingerprint(STATE)

    def record(self, job_id: int) -> Any:
        found = self.jobs.job(job_id)
        assert found
        return found

    def assertRan(self, agent: FakeAgent) -> None:
        assert agent.run_once()

    def apply(self, plan: int, host: str = 'edit-a', key: str = 'apply-1', fp: str | None = None) -> int:
        return self.enqueue('enqueue_apply', host=host, resolve_project=REF, plan_job=plan, fingerprint=fp or fingerprint(STATE),
                            operations=OPS, turnover='/Turnover', key=key)

    def post(self, path: str, data: dict[str, Any], secret: str) -> int:
        return self.respond(path, data, secret).status

    def respond(self, path: str, data: dict[str, Any], secret: str) -> Response:
        return self.api(Request('POST', path, {'Authorization': 'Bearer ' + secret}, json.dumps(data).encode()))

    def set_clock(self, now: float) -> None:
        self.registry._clock = lambda: now
        self.jobs.queue._clock = self.registry._clock


class AgentIdentityTests(unittest.TestCase):
    def test_identity_names_one_host(self) -> None:
        self.assertEqual(agent_identity('edit-a'), 'agent:edit-a')
        self.assertEqual(agent_host('agent:edit-a'), 'edit-a')
        for bad in ('resolve', 'agent:', 'agent:Edit A', 'agent:a/b', 't6p_x'):
            self.assertIsNone(agent_host(bad))
        with self.assertRaises(ValueError):
            agent_identity('Edit A')

    def test_a_secret_for_a_bad_identity_is_refused_at_start(self) -> None:
        registry = MemoryRegistry()
        self.addCleanup(registry.db.close)
        with tempfile.TemporaryDirectory() as directory, self.assertRaises(ValueError):
            VerbAPI(People(registry, PreviewTokens('signing')), JobQueue(Path(directory) / 'queue'), {'s': 'agent:Bad Host'}, lambda _: None)

    def test_only_an_agent_identity_reaches_agent_routes_and_an_agent_reaches_nothing_else(self) -> None:
        flow = Flow(self)
        self.assertEqual(flow.post('/v1/agent/claim', {}, 'secret-a'), 200)
        self.assertEqual(flow.post('/v1/agent/claim', {}, 'mcp-secret'), 403)
        for path in ('/v1/resolve/claim', '/v1/resolve/agent/claim', '/v1/project/list', '/v1/transcribe/claim', '/tap'):
            self.assertEqual(flow.post(path, {}, 'secret-a'), 403, path)
        self.assertEqual(flow.post('/v1/agent/claim', {}, 'wrong'), 401)
        self.assertEqual(flow.post('/v1/agent/nope', {}, 'secret-a'), 404)

    def test_a_call_to_the_retired_resolve_routes_leaves_the_agent_queue_alone(self) -> None:
        """Ported from `test_the_stamp_worker_cannot_use_the_agent_queue_either_way` (#861): the `resolve` identity is gone, so
        what is left to prove is that a call to the retired `/v1/resolve/claim` route takes no job off an agent queue."""
        flow = Flow(self)
        flow.enqueue('enqueue_plan', host='edit-a', resolve_project=REF, key='k')
        self.assertEqual(flow.post('/v1/resolve/claim', {}, 'mcp-secret'), 404)
        self.assertEqual(flow.post('/v1/resolve/claim', {}, 'secret-a'), 403)
        self.assertIsNotNone(flow.jobs.queue.claim('agent-edit-a', 60))


class ClaimForHostTests(unittest.TestCase):
    def setUp(self) -> None:
        self.flow = Flow(self)

    def test_an_agent_claims_only_its_own_hosts_jobs(self) -> None:
        job = self.flow.enqueue('enqueue_plan', host='edit-a', resolve_project=REF, key='p')
        self.assertIsNone(self.flow.b.client.agent_claim())
        claimed = self.flow.a.client.agent_claim()
        assert claimed
        self.assertEqual((claimed['job_id'], claimed['kind'], claimed['payload']), (job, 'resolve.plan', {'host': 'edit-a', 'resolve_project': REF}))
        self.assertIsNone(self.flow.a.client.agent_claim())

    def test_another_hosts_job_cannot_be_extended_or_reported(self) -> None:
        self.flow.enqueue('enqueue_plan', host='edit-a', resolve_project=REF, key='p')
        job = self.flow.a.client.agent_claim()
        assert job
        with self.assertRaises(APIError) as caught:
            self.flow.b.client.agent_report(job['job_id'], job['token'], {'resolve_version': '20', 'state': {}})
        self.assertEqual(caught.exception.status, 404)

    def test_the_same_key_is_the_same_job_and_a_new_key_is_a_new_job(self) -> None:
        first = self.flow.enqueue('enqueue_plan', host='edit-a', resolve_project=REF, key='p')
        self.assertEqual(self.flow.enqueue('enqueue_plan', host='edit-a', resolve_project=REF, key='p'), first)
        self.assertNotEqual(self.flow.enqueue('enqueue_plan', host='edit-a', resolve_project=REF, key='p2'), first)

    def test_a_job_for_a_bad_host_name_is_not_queued(self) -> None:
        with self.assertRaises(ValueError):
            self.flow.enqueue('enqueue_plan', host='Edit A', resolve_project=REF, key='p')

    def test_an_expired_lease_buries_the_job_and_it_is_not_run_again(self) -> None:
        job = self.flow.enqueue('enqueue_plan', host='edit-a', resolve_project=REF, key='p')
        claimed = self.flow.a.client.agent_claim()
        assert claimed
        clock = [self.flow.registry._clock()]
        self.flow.registry._clock = lambda: clock[0] + 10_000
        self.flow.jobs.queue._clock = self.flow.registry._clock
        self.assertIsNone(self.flow.a.client.agent_claim())
        self.assertEqual(self.flow.record(job).state, 'dead')
        with self.assertRaises(APIError) as caught:
            self.flow.a.client.agent_report(job, claimed['token'], {'resolve_version': '20', 'state': {}})
        self.assertEqual(caught.exception.status, 409)


class PlanApplyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.flow = Flow(self)

    def test_plan_report_records_host_version_state_and_fingerprint(self) -> None:
        job, fp = self.flow.plan()
        record = self.flow.jobs.job(job)
        assert record
        self.assertEqual(record.state, 'done')
        self.assertEqual(outcome(record)['result'],
                         {'job_id': job, 'host': 'edit-a', 'resolve_version': '20.2', 'state': STATE, 'fingerprint': fp})

    def test_fingerprint_ignores_key_order_and_sees_a_change(self) -> None:
        self.assertEqual(fingerprint({'a': 1, 'b': [1, 2]}), fingerprint({'b': [1, 2], 'a': 1}))
        self.assertNotEqual(fingerprint({'a': 1}), fingerprint({'a': 2}))

    def test_apply_with_a_matching_state_writes_and_records_host_version_and_restore_point(self) -> None:
        plan, _ = self.flow.plan()
        job = self.flow.apply(plan)
        self.assertEqual(self.flow.record(job).payload['operations'], OPS)
        self.flow.assertRan(self.flow.a)
        self.assertEqual(self.flow.a.written, OPS)
        record = self.flow.jobs.job(job)
        assert record
        self.assertEqual(record.state, 'done')
        self.assertEqual(outcome(record)['result'],
                         {'job_id': job, 'host': 'edit-a', 'resolve_version': '20.2', 'restore_point': RESTORE, 'validation': {'ok': True}})

    def test_an_apply_whose_fingerprint_is_not_the_plans_is_not_queued(self) -> None:
        plan, _ = self.flow.plan()
        with self.assertRaises(FingerprintMismatch):
            self.flow.apply(plan, fp=fingerprint({'timelines': []}))

    def test_an_apply_needs_a_finished_plan_of_the_same_project_and_host(self) -> None:
        pending = self.flow.enqueue('enqueue_plan', host='edit-a', resolve_project=REF, key='unfinished')
        with self.assertRaises(Invalid):
            self.flow.apply(pending)
        plan, _ = self.flow.plan(key='p2')
        with self.assertRaises(Invalid):
            self.flow.apply(plan, host='edit-b')
        with self.assertRaises(Invalid):
            self.flow.enqueue('enqueue_apply', host='edit-a', resolve_project='Local/Other', plan_job=plan, fingerprint=fingerprint(STATE),
                              operations=OPS, turnover='/Turnover', key='x')
        with self.assertRaises(Invalid):
            self.flow.enqueue('enqueue_apply', host='edit-a', resolve_project=REF, plan_job=plan, fingerprint=fingerprint(STATE),
                              operations=[], turnover='/Turnover', key='y')

    def test_an_apply_whose_reread_state_differs_is_refused_for_good_and_nothing_is_written(self) -> None:
        plan, _ = self.flow.plan()
        job = self.flow.apply(plan)
        self.flow.a.state = {'timelines': [{'name': 'Ep1 (renamed by hand)', 'start': '01:00:00:00', 'markers': []}]}
        self.flow.assertRan(self.flow.a)
        self.assertEqual(self.flow.a.written, [])
        record = self.flow.jobs.job(job)
        assert record
        self.assertEqual(record.state, 'dead')
        self.assertEqual(outcome(record)['rule'], 'fingerprint')
        self.assertFalse(self.flow.a.run_once())  # never run again
        failed = JobDismissals(self.flow.registry, PreviewTokens('signing')).failed()
        self.assertEqual([(f['job'], f['kind'], f['failure']['rule']) for f in failed], [(job, 'resolve.apply', 'fingerprint')])

    def test_a_retry_is_a_new_job_that_the_plan_can_serve_again(self) -> None:
        plan, _ = self.flow.plan()
        first = self.flow.apply(plan)
        self.flow.a.state = {'timelines': []}
        self.flow.assertRan(self.flow.a)
        self.flow.a.state = STATE
        self.assertEqual(self.flow.apply(plan, key='apply-1'), first)  # same key: same (final) job
        self.assertFalse(self.flow.a.run_once())
        second = self.flow.apply(plan, key='apply-2')
        self.assertNotEqual(second, first)
        self.flow.assertRan(self.flow.a)
        self.assertEqual(self.flow.record(second).state, 'done')

    def test_a_report_without_a_passed_check_is_refused(self) -> None:
        plan, _ = self.flow.plan()
        self.flow.apply(plan)
        job = self.flow.a.client.agent_claim()
        assert job
        with self.assertRaises(APIError) as caught:
            self.flow.a.client.agent_report(job['job_id'], job['token'], {'resolve_version': '20', 'restore_point': RESTORE, 'validation': {'ok': True}})
        self.assertEqual(caught.exception.status, 400)

    def test_an_apply_report_needs_the_version_and_the_whole_restore_point(self) -> None:
        plan, _ = self.flow.plan()
        self.flow.apply(plan)
        job = self.flow.a.client.agent_claim()
        assert job
        self.flow.a.client.agent_check(job['job_id'], job['token'], STATE)
        good = {'resolve_version': '20', 'restore_point': RESTORE, 'validation': {'ok': True}}
        for bad in ({**good, 'resolve_version': ''}, {**good, 'restore_point': {'drp': 'x', 'drt': 'y'}}, {**good, 'restore_point': {**RESTORE, 'otio': ''}},
                    {**good, 'validation': {}}, {'resolve_version': '20'}):
            with self.assertRaises(APIError) as caught:
                self.flow.a.client.agent_report(job['job_id'], job['token'], bad)
            self.assertEqual(caught.exception.status, 400)
        self.flow.a.client.agent_report(job['job_id'], job['token'], good)

    def test_a_failed_validation_ends_the_job_dead_and_keeps_the_restore_point(self) -> None:
        plan, _ = self.flow.plan()
        apply = self.flow.apply(plan)
        job = self.flow.a.client.agent_claim()
        assert job
        self.flow.a.client.agent_check(job['job_id'], job['token'], STATE)
        self.flow.a.client.agent_report(job['job_id'], job['token'], {'resolve_version': '20', 'restore_point': RESTORE, 'validation': {'ok': False, 'why': 'markers differ'}})
        record = self.flow.jobs.job(apply)
        assert record
        self.assertEqual(record.state, 'dead')
        self.assertEqual(outcome(record)['result']['restore_point'], RESTORE)

    def test_an_agent_failure_is_final_and_keeps_what_it_recorded(self) -> None:
        plan, _ = self.flow.plan()
        apply = self.flow.apply(plan)
        job = self.flow.a.client.agent_claim()
        assert job
        self.flow.a.client.agent_fail(job['job_id'], job['token'], 'Resolve is not running', {'resolve_version': '20', 'restore_point': RESTORE, 'junk': 1})
        record = self.flow.jobs.job(apply)
        assert record
        self.assertEqual((record.state, outcome(record)['reason'], outcome(record)['recorded']),
                         ('dead', 'Resolve is not running', {'resolve_version': '20', 'restore_point': RESTORE}))
        with self.assertRaises(APIError) as caught:
            self.flow.a.client.agent_fail(job['job_id'], job['token'], 'again')
        self.assertEqual(caught.exception.status, 409)
        with self.assertRaises(APIError):
            self.flow.a.client.agent_fail(0, 'x', ' ')

    def test_a_premiere_probe_reports_structure_and_xml(self) -> None:
        job = self.flow.enqueue('enqueue_probe', host='edit-b', turnover='/Turnover', key='probe-1')
        self.flow.assertRan(self.flow.b)
        record = self.flow.jobs.job(job)
        assert record
        self.assertEqual(outcome(record)['result'],
                         {'job_id': job, 'host': 'edit-b', 'premiere_version': '25.1', 'structure': {'sequences': 2}, 'xml': '/Turnover/probe.xml'})


class WriteLeaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.flow = Flow(self)
        self.plan_a, _ = self.flow.plan('edit-a', self.flow.a)
        self.plan_b, _ = self.flow.plan('edit-b', self.flow.b, key='plan-b')

    def test_two_hosts_cannot_hold_a_write_on_the_same_project(self) -> None:
        self.flow.apply(self.plan_a)
        with self.assertRaises(ProjectOpenElsewhere) as caught:
            self.flow.apply(self.plan_b, host='edit-b', key='apply-b')
        self.assertEqual((caught.exception.holder, caught.exception.resolve_project), ('edit-a', REF))

    def test_the_lease_holds_while_claimed_and_goes_when_the_job_ends(self) -> None:
        self.flow.apply(self.plan_a)
        job = self.flow.a.client.agent_claim()
        assert job
        with self.assertRaises(ProjectOpenElsewhere):
            self.flow.apply(self.plan_b, host='edit-b', key='apply-b')
        self.flow.a.client.agent_fail(job['job_id'], job['token'], 'stopped')
        self.assertTrue(self.flow.apply(self.plan_b, host='edit-b', key='apply-b'))

    def test_the_same_host_cannot_queue_a_second_write_on_a_project_it_holds(self) -> None:
        first = self.flow.apply(self.plan_a)
        with self.assertRaises(ProjectBusy) as caught:
            self.flow.apply(self.plan_a, key='apply-2')
        self.assertEqual((caught.exception.holder, caught.exception.rule), ('edit-a', 'project_busy'))
        self.assertEqual(self.flow.apply(self.plan_a), first)  # the same key is still the same job

    def test_the_same_host_may_queue_again_once_the_first_write_ended(self) -> None:
        self.flow.apply(self.plan_a)
        job = self.flow.a.client.agent_claim()
        assert job
        self.flow.a.client.agent_fail(job['job_id'], job['token'], 'stopped')
        self.assertTrue(self.flow.apply(self.plan_a, key='apply-2'))

    def test_another_project_is_not_held(self) -> None:
        self.flow.apply(self.plan_a)
        job = self.flow.enqueue('enqueue_plan', host='edit-b', resolve_project='Local/Other', key='other')
        self.flow.assertRan(self.flow.b)
        plan = self.flow.jobs.job(job)
        assert plan
        self.assertTrue(self.flow.enqueue('enqueue_apply', host='edit-b', resolve_project='Local/Other', plan_job=job, fingerprint=fingerprint(STATE),
                                          operations=OPS, turnover='/Turnover', key='apply-other'))

    def test_a_plan_is_read_only_and_needs_no_lease(self) -> None:
        self.flow.apply(self.plan_a)
        self.flow.plan('edit-b', self.flow.b, key='plan-b2')

    def test_a_queued_apply_that_nobody_claimed_stops_holding_the_lease(self) -> None:
        self.flow.apply(self.plan_a)
        now = self.flow.registry._clock()
        self.flow.registry._clock = lambda: now + 1000
        self.assertTrue(self.flow.apply(self.plan_b, host='edit-b', key='apply-b'))

    def test_a_late_claim_of_a_stale_apply_is_refused_when_another_host_holds_the_project(self) -> None:
        stale = self.flow.apply(self.plan_a)
        now = self.flow.registry._clock()
        self.flow.registry._clock = lambda: now + 1000
        self.flow.jobs.queue._clock = self.flow.registry._clock
        self.flow.apply(self.plan_b, host='edit-b', key='apply-b')
        self.assertIsNone(self.flow.a.client.agent_claim())
        record = self.flow.jobs.job(stale)
        assert record
        self.assertEqual((record.state, outcome(record)['rule']), ('dead', 'project_open_elsewhere'))


HEARTBEAT: dict[str, Any] = {
    'agent_version': '0.1.0',
    'adapters': [{'name': 'resolve', 'kinds': ['resolve.plan', 'resolve.apply'], 'ready': True, 'reason': None, 'app_version': '20.2', 'mcp_up': True},
                 {'name': 'premiere', 'kinds': ['premiere.probe'], 'ready': False, 'reason': 'Premiere is not running', 'app_version': None, 'mcp_up': False}],
    'projects': {'resolve': ['Local/Show/Ep1'], 'premiere': []},
    'pause': None,
    'current_job': None,
}


class RouteTests(unittest.TestCase):
    """D17: the routes move to `/v1/agent/*`; the `/v1/resolve/agent/*` alias is gone with the legacy worker (#861)."""

    def setUp(self) -> None:
        self.flow = Flow(self)

    def test_the_client_uses_the_new_paths(self) -> None:
        paths: list[str] = []
        client = self.flow.a.client
        original = client._request

        def recording(path: str, inputs: Any = None, **kw: Any) -> Any:
            paths.append(path)
            return original(path, inputs, **kw)
        client._request = recording  # type: ignore[method-assign]
        client.agent_claim()
        client.agent_heartbeat(HEARTBEAT)
        self.assertEqual(paths, ['/v1/agent/claim', '/v1/agent/heartbeat'])

    def test_the_agent_paths_answer(self) -> None:
        for prefix in ('/v1/agent/',):
            with self.subTest(prefix=prefix):
                flow = Flow(self)
                job = flow.enqueue('enqueue_plan', host='edit-a', resolve_project=REF, key='p')
                self.assertEqual(flow.respond(prefix + 'claim', {}, 'secret-b').body, {'job': None})
                claimed = cast(Any, flow.respond(prefix + 'claim', {'kinds': ['resolve.plan']}, 'secret-a').body)['job']
                self.assertEqual((claimed['job_id'], claimed['kind']), (job, 'resolve.plan'))
                ticket = {'job_id': job, 'token': claimed['token']}
                self.assertEqual(flow.respond(prefix + 'extend', ticket, 'secret-a').body, {'accepted': True})
                self.assertEqual(flow.post(prefix + 'check', {**ticket, 'state': STATE}, 'secret-a'), 400)  # only an apply job is checked
                self.assertEqual(flow.respond(prefix + 'report', {**ticket, 'data': {'resolve_version': '20', 'state': STATE}}, 'secret-a').body, {'accepted': True})
                self.assertEqual(flow.post(prefix + 'fail', {**ticket, 'reason': 'late'}, 'secret-a'), 409)
                self.assertEqual(flow.respond(prefix + 'heartbeat', HEARTBEAT, 'secret-a').body, {'accepted': True})
                self.assertEqual(flow.post(prefix + 'claim', {'kinds': ['nope']}, 'secret-a'), 400)
                self.assertEqual(flow.post(prefix + 'nope', {}, 'secret-a'), 404)
                self.assertEqual(flow.post(prefix + 'claim', {}, 'mcp-secret'), 403)
                self.assertEqual(flow.post(prefix + 'heartbeat', HEARTBEAT, 'mcp-secret'), 403)
                self.assertEqual(flow.post(prefix + 'claim', {}, 'wrong'), 401)

    def test_an_agent_identity_gets_403_anywhere_else(self) -> None:
        for path in ('/v1/resolve/claim', '/v1/resolve/agent/claim', '/v1/project/list', '/v1/transcribe/claim', '/tap', '/v1/commands', '/v1/agentx/claim', '/v1/resolve/agentclaim'):
            self.assertEqual(self.flow.post(path, {}, 'secret-a'), 403, path)


class ClaimKindsTests(unittest.TestCase):
    """D5: a claim carries the agent's ready kinds."""

    def setUp(self) -> None:
        self.flow = Flow(self)

    def test_a_claim_for_resolve_plan_never_returns_a_premiere_probe(self) -> None:
        probe = self.flow.enqueue('enqueue_probe', host='edit-a', turnover='/Turnover', key='probe')
        plan = self.flow.enqueue('enqueue_plan', host='edit-a', resolve_project=REF, key='plan')
        claimed = self.flow.a.client.agent_claim(kinds=['resolve.plan'])
        assert claimed
        self.assertEqual((claimed['job_id'], claimed['kind']), (plan, 'resolve.plan'))
        self.assertIsNone(self.flow.a.client.agent_claim(kinds=['resolve.plan']))
        self.assertIsNone(self.flow.a.client.agent_claim(kinds=['resolve.plan', 'resolve.apply']))
        self.assertEqual(self.flow.record(probe).state, 'queued')
        claimed = self.flow.a.client.agent_claim(kinds=['premiere.probe'])
        assert claimed
        self.assertEqual(claimed['job_id'], probe)

    def test_no_ready_kinds_claims_nothing(self) -> None:
        job = self.flow.enqueue('enqueue_plan', host='edit-a', resolve_project=REF, key='plan')
        self.assertIsNone(self.flow.a.client.agent_claim(kinds=[]))
        self.assertEqual(self.flow.record(job).state, 'queued')

    def test_a_claim_without_kinds_asks_for_every_kind(self) -> None:
        job = self.flow.enqueue('enqueue_probe', host='edit-a', turnover='/Turnover', key='probe')
        claimed = self.flow.a.client.agent_claim()
        assert claimed
        self.assertEqual(claimed['job_id'], job)

    def test_an_unknown_kind_is_refused_and_nothing_is_claimed(self) -> None:
        job = self.flow.enqueue('enqueue_plan', host='edit-a', resolve_project=REF, key='plan')
        for bad in (['resolve.plan', 'resolve.render'], ['resolve.stamp'], 'resolve.plan', [1], {'resolve.plan': True}):
            with self.subTest(kinds=bad), self.assertRaises(APIError) as caught:
                self.flow.a.client._agent('claim', {'kinds': bad})
            self.assertEqual(caught.exception.status, 400)
        self.assertEqual(self.flow.record(job).state, 'queued')
        with self.assertRaises(Invalid):
            self.flow.jobs.claim(agent_identity('edit-a'), ['premiere.render'])


class HeartbeatTests(unittest.TestCase):
    """D6, D19: the latest heartbeat per host, `last_seen` from the server clock, unobserved after 90 s."""

    def setUp(self) -> None:
        self.flow = Flow(self)
        self.heartbeats = AgentHeartbeats(self.flow.registry)

    def test_a_heartbeat_is_stored_with_the_server_clock(self) -> None:
        self.flow.set_clock(1_000.0)
        self.flow.a.client.agent_heartbeat(HEARTBEAT)
        self.assertEqual(self.heartbeats.latest(), [{'host': 'edit-a', 'last_seen': 1_000.0, 'observed': True, **HEARTBEAT}])

    def test_a_heartbeat_replaces_the_hosts_previous_row(self) -> None:
        self.flow.set_clock(1_000.0)
        self.flow.a.client.agent_heartbeat(HEARTBEAT)
        self.flow.b.client.agent_heartbeat(HEARTBEAT)
        self.flow.set_clock(1_030.0)
        paused = {**HEARTBEAT, 'pause': {'who': 'p_editor', 'when': '2026-12-03T10:00:00+08:00'}, 'current_job': 7, 'projects': {'resolve': [], 'premiere': ['Ep2.prproj']}}
        self.flow.a.client.agent_heartbeat(paused)
        self.assertEqual(self.heartbeats.latest(), [{'host': 'edit-a', 'last_seen': 1_030.0, 'observed': True, **paused},
                                                    {'host': 'edit-b', 'last_seen': 1_000.0, 'observed': True, **HEARTBEAT}])
        self.assertEqual(self.flow.registry.db.execute('SELECT COUNT(*) FROM agent_heartbeats').fetchone()[0], 2)

    def test_a_host_with_no_heartbeat_for_90_s_reads_as_unobserved(self) -> None:
        self.assertEqual(UNOBSERVED_SECONDS, 90)
        self.flow.set_clock(1_000.0)
        self.flow.a.client.agent_heartbeat(HEARTBEAT)
        self.flow.set_clock(1_090.0)
        self.assertEqual([row['observed'] for row in self.heartbeats.latest()], [True])
        self.flow.set_clock(1_090.5)
        self.assertEqual([(row['host'], row['observed']) for row in self.heartbeats.latest()], [('edit-a', False)])
        self.assertIsNone(self.heartbeats.get('edit-b'))
        row = self.heartbeats.get('edit-a')
        assert row
        self.assertFalse(row['observed'])

    def test_a_bad_heartbeat_is_refused_and_the_previous_row_kept(self) -> None:
        self.flow.set_clock(1_000.0)
        self.flow.a.client.agent_heartbeat(HEARTBEAT)
        self.flow.set_clock(1_030.0)
        adapter = HEARTBEAT['adapters'][0]
        for bad in ({**HEARTBEAT, 'agent_version': ''}, {k: v for k, v in HEARTBEAT.items() if k != 'adapters'},
                    {**HEARTBEAT, 'adapters': [{**adapter, 'ready': 'yes'}]}, {**HEARTBEAT, 'adapters': [{**adapter, 'kinds': 'resolve.plan'}]},
                    {**HEARTBEAT, 'adapters': [{**adapter, 'mcp_up': None}]}, {**HEARTBEAT, 'adapters': [{k: v for k, v in adapter.items() if k != 'name'}]},
                    {**HEARTBEAT, 'projects': {'resolve': 'Ep1'}}, {**HEARTBEAT, 'pause': {'who': 'p_editor'}}, {**HEARTBEAT, 'pause': True},
                    {**HEARTBEAT, 'current_job': 'seven'}, {**HEARTBEAT, 'current_job': True}, {**HEARTBEAT, 'extra': 1}):
            with self.subTest(bad=bad), self.assertRaises(APIError) as caught:
                self.flow.a.client.agent_heartbeat(bad)
            self.assertEqual(caught.exception.status, 400)
        self.assertEqual(self.heartbeats.get('edit-a'), {'host': 'edit-a', 'last_seen': 1_000.0, 'observed': True, **HEARTBEAT})

    def test_a_heartbeat_may_carry_a_serial_and_reason_codes_and_one_without_them_is_still_read(self) -> None:
        self.flow.set_clock(1_000.0)
        self.flow.a.client.agent_heartbeat(HEARTBEAT)
        self.assertEqual(self.heartbeats.get('edit-a'), {'host': 'edit-a', 'last_seen': 1_000.0, 'observed': True, **HEARTBEAT})
        adapter = {**HEARTBEAT['adapters'][0], 'ready': False, 'reason': 'Resolve is not running', 'reason_code': 'resolve_not_running'}
        newer = {**HEARTBEAT, 'serial': 'SERIAL-A', 'adapters': [adapter, HEARTBEAT['adapters'][1]]}
        self.flow.a.client.agent_heartbeat(newer)
        self.assertEqual(self.heartbeats.get('edit-a'), {'host': 'edit-a', 'last_seen': 1_000.0, 'observed': True, **newer})
        for bad in ({**newer, 'serial': ''}, {**newer, 'serial': 7}, {**newer, 'adapters': [{**adapter, 'reason_code': 5}]},
                    {**newer, 'adapters': [{**adapter, 'reason_code': ''}]}):
            with self.subTest(bad=bad), self.assertRaises(APIError) as caught:
                self.flow.a.client.agent_heartbeat(bad)
            self.assertEqual(caught.exception.status, 400)

    def test_only_an_agent_identity_sends_a_heartbeat_and_only_for_its_own_host(self) -> None:
        self.assertEqual(self.flow.post('/v1/agent/heartbeat', {**HEARTBEAT, 'host': 'edit-b'}, 'secret-a'), 400)
        self.flow.a.client.agent_heartbeat(HEARTBEAT)
        self.assertEqual([row['host'] for row in self.heartbeats.latest()], ['edit-a'])


if __name__ == '__main__':
    unittest.main()
