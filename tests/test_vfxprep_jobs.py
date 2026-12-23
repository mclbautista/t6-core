"""`t6 vfxprep plan` queues the read a write needs, and `t6 vfxprep job` says how a plan or apply job ended (t6-core#936)."""
from __future__ import annotations

import io
import json
import os
import unittest
from contextlib import redirect_stdout
from typing import Any
from unittest.mock import patch

import test_vfxprep_host_pick as host_pick
import test_vfxprep_writes as base
from cli_api_fake import client_patch
from test_vfxprep_plans import state
from t6.apps.cli import main
from t6.apps.mcp import MCPServer
from t6.client import Client
from t6.integrations.resolve.agent_hosts import pick_host
from t6.integrations.resolve.agent_jobs import LEASE_EXPIRED, LEASE_SECONDS, STATE_CHANGED, FingerprintMismatch, ResolveAgentJobs, _done, agent_identity
from t6.verbs import VERBS, Done, NeedsPerson, Preview, Refused
from t6.deliverables.vfxprep.verbs import VfxPrepJobInput, VfxPrepMarkInput, VfxPrepPlanInput

AGENT = agent_identity(base.HOST)
POINT = {'drp': '/Turnover/Ep1/p.drp', 'drt': '/Turnover/Ep1/t.drt', 'otio': '/Turnover/Ep1/t.otio'}


def call(registry: Any, actor: str, verb: str, inputs: Any) -> Any:
    """One registered verb, as `actor`, through the typed client."""
    env = {'T6_PREVIEW_SIGNING_KEY': 'signing', 'T6_PERSON_ID': actor}
    with patch.dict(os.environ, env, clear=True), patch('t6.apps.cli._open_registry', return_value=registry), client_patch(lambda _t: None):
        return getattr(Client(), 'vfxprep_' + verb)(inputs)


class PlanAndJobTests(unittest.TestCase):
    def setUp(self) -> None:
        fixture = base.WritesTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.registry, self.jobs, self.checklist = fixture.registry, fixture.jobs, fixture.checklist
        with self.registry._transaction() as db:
            db.execute("INSERT INTO persons VALUES ('other', 'staff', '[]', '[]', NULL, 0, 1)")

    def grant(self, person: str = 'editor') -> None:
        with self.registry._transaction() as db:
            db.execute("INSERT INTO vfxprep_grants VALUES (?, ?, 'owner', 0, 9e12, NULL, 0)", (person, base.PACKAGE))

    def plan(self, actor: str = 'editor', **extra: Any) -> Any:
        values = {'package': base.PACKAGE, 'resolve_project': base.REF, 'host': base.HOST, **extra}
        return call(self.registry, actor, 'plan', VfxPrepPlanInput(**values))

    def job(self, actor: str, job: int) -> Any:
        return call(self.registry, actor, 'job', VfxPrepJobInput(job=job))

    def jobs_of(self, kind: str) -> int:
        with self.registry._transaction() as db:
            return int(db.execute('SELECT COUNT(*) FROM internal_jobs WHERE kind = ?', (kind,)).fetchone()[0])

    def agent_claims(self) -> Any:
        claim = self.jobs.claim(AGENT)
        assert claim is not None
        return claim

    def agent_reads(self) -> None:
        claim = self.agent_claims()
        self.jobs.report(claim.job_id, claim.token, {'resolve_version': '20.2', 'state': state()}, AGENT)

    def mark(self, plan_job: int, key: str = 'k-mark') -> int:
        """`mark` previewed and confirmed by the grantee; the queued apply job."""
        inputs = VfxPrepMarkInput(package=base.PACKAGE, host=base.HOST, resolve_project=base.REF, plan_job=plan_job,
                                  turnover='/Turnover/Ep1', idempotency_key=key)
        preview = call(self.registry, 'editor', 'mark', inputs)
        assert isinstance(preview, Preview), preview
        done = call(self.registry, 'editor', 'mark', inputs.model_copy(update={'confirm': preview.token}))
        assert isinstance(done, Done), done
        return int(done.result['apply_job'])

    def test_a_grantee_queues_a_plan_waits_for_it_marks_and_reads_both_jobs(self) -> None:
        self.grant()
        planned = self.plan()
        assert isinstance(planned, Done), planned
        number = planned.result['plan_job']
        self.assertEqual(planned.result, {'plan_job': number, 'host': base.HOST, 'resolve_project': base.REF})
        self.assertEqual(self.jobs_of('resolve.apply'), 0)
        self.assertEqual(self.job('editor', number).result, {'job': number, 'kind': 'plan', 'state': 'queued', 'reason': None, 'changed': None})
        claim = self.agent_claims()
        self.assertEqual(self.job('editor', number).result['state'], 'running')
        self.jobs.report(claim.job_id, claim.token, {'resolve_version': '20.2', 'state': state()}, AGENT)
        self.assertEqual(self.job('editor', number).result['state'], 'done')
        apply = self.mark(number)
        self.assertEqual(self.job('editor', apply).result, {'job': apply, 'kind': 'apply', 'state': 'queued', 'reason': None, 'changed': None})
        claim = self.agent_claims()
        self.jobs.check(apply, claim.token, state(), AGENT)
        self.jobs.report(apply, claim.token, {'resolve_version': '20.2', 'restore_point': POINT, 'validation': {'ok': True}}, AGENT)
        self.assertEqual(self.job('editor', apply).result, {'job': apply, 'kind': 'apply', 'state': 'done', 'reason': None, 'changed': 1})

    def test_without_the_grant_plan_refuses_as_mark_does_and_queues_nothing(self) -> None:
        marked = call(self.registry, 'editor', 'mark', VfxPrepMarkInput(package=base.PACKAGE, resolve_project=base.REF, plan_job=1, turnover='/T'))
        without_host: tuple[dict[str, Any], ...] = ({}, {'host': None})
        for extra in without_host:
            with self.subTest(extra=extra):
                refused = self.plan(**extra)
                self.assertIsInstance(refused, Refused)
                self.assertEqual(refused, marked)
        self.assertEqual(self.jobs_of('resolve.plan'), 0)

    def test_the_same_key_queues_one_plan_job_and_another_request_cannot_take_it(self) -> None:
        self.grant()
        first = self.plan(idempotency_key='k')
        again = self.plan(idempotency_key='k')
        self.assertEqual(again, first)
        self.assertEqual(self.jobs_of('resolve.plan'), 1)
        other = self.plan(idempotency_key='k', resolve_project='Local/Show/Ep2')
        self.assertEqual(other.rule, 'idempotency_key')
        self.assertEqual(self.plan(idempotency_key=' ').rule, 'idempotency_key')
        self.assertEqual(self.jobs_of('resolve.plan'), 1)

    def test_keys_that_differ_only_in_outer_whitespace_queue_their_own_jobs(self) -> None:
        self.grant()
        first = self.plan(idempotency_key='k').result['plan_job']
        second = self.plan('owner', idempotency_key='k ', resolve_project='Local/Show/Ep2')
        self.assertNotEqual(second.result['plan_job'], first)
        self.assertEqual(self.jobs_of('resolve.plan'), 2)
        stored = self.jobs.job(second.result['plan_job'])
        assert stored is not None
        self.assertEqual(stored.payload['resolve_project'], 'Local/Show/Ep2')

    def test_apply_keys_that_differ_only_in_outer_whitespace_queue_their_own_jobs(self) -> None:
        self.grant()
        number = self.plan().result['plan_job']
        self.agent_reads()
        first = self.mark(number, 'k')
        claim = self.agent_claims()
        self.jobs.check(first, claim.token, state(), AGENT)
        self.jobs.report(first, claim.token, {'resolve_version': '20.2', 'restore_point': POINT, 'validation': {'ok': True}}, AGENT)
        again = self.plan().result['plan_job']
        self.agent_reads()
        self.assertNotEqual(self.mark(again, 'k '), first)
        self.assertEqual(self.jobs_of('resolve.apply'), 2)

    def test_a_new_apply_never_takes_a_job_queued_under_a_key_of_the_previous_release(self) -> None:
        self.grant()
        number = self.plan().result['plan_job']
        self.agent_reads()
        planned = self.jobs.job(number)
        fingerprint = (_done(planned) or {})['fingerprint']
        for index, (legacy, key) in enumerate((('"k"', 'k'), ('j ', 'j'), ('vfxprep:v', 'v'))):
            with self.subTest(legacy=legacy, key=key):
                with self.registry._transaction() as db:  # as the previous release queued it: the request key as it is, stripped
                    old = self.jobs.enqueue_apply(db, host=base.HOST, resolve_project=base.REF, plan_job=number,
                                                  fingerprint=fingerprint, operations=[{'op': 'old', 'n': index}],
                                                  turnover='/Turnover/Ep1', key=legacy, verb='vfxprep_mark', package=base.PACKAGE)
                claim = self.agent_claims()
                self.jobs.fail(old, claim.token, 'Resolve is not running', AGENT)
                new = self.mark(number, key)
                self.assertNotEqual(new, old)
                claim = self.agent_claims()
                self.jobs.fail(new, claim.token, 'Resolve is not running', AGENT)

    def test_open_mise_items_stop_the_plan(self) -> None:
        with self.registry._transaction() as db:
            db.execute('UPDATE packages SET checklist = ?', (json.dumps([{**self.checklist[0], 'checked_at': None}]),))
        self.assertEqual(self.plan('owner').rule, 'mise_open')
        self.assertEqual(self.jobs_of('resolve.plan'), 0)

    def test_bad_inputs_are_refused(self) -> None:
        for extra in ({'resolve_project': ' '}, {'host': ' '}, {'host': 'Edit A'}):
            with self.subTest(extra=extra):
                self.assertEqual(self.plan('owner', **extra).rule, 'input')
        self.assertEqual(self.jobs_of('resolve.plan'), 0)

    def test_a_refusal_at_the_fingerprint_check_is_refused_with_its_reason(self) -> None:
        self.grant()
        number = self.plan().result['plan_job']
        self.agent_reads()
        apply = self.mark(number)
        claim = self.agent_claims()
        with self.assertRaises(FingerprintMismatch):
            self.jobs.check(apply, claim.token, {**state(), 'project': 'changed'}, AGENT)
        self.assertEqual(self.job('editor', apply).result, {'job': apply, 'kind': 'apply', 'state': 'refused', 'reason': STATE_CHANGED, 'changed': None})

    def test_a_job_the_agent_could_not_do_is_failed_with_the_agents_reason_also_once_dismissed(self) -> None:
        self.grant()
        number = self.plan().result['plan_job']
        claim = self.agent_claims()
        self.jobs.fail(number, claim.token, 'Resolve is not running', AGENT)
        expected = {'job': number, 'kind': 'plan', 'state': 'failed', 'reason': 'Resolve is not running', 'changed': None}
        self.assertEqual(self.job('editor', number).result, expected)
        self.assertTrue(self.jobs.queue.dismiss(number))
        self.assertEqual(self.job('editor', number).result, expected)

    def test_an_apply_that_fails_validation_after_writing_is_failed(self) -> None:
        self.grant()
        number = self.plan().result['plan_job']
        self.agent_reads()
        apply = self.mark(number)
        claim = self.agent_claims()
        self.jobs.check(apply, claim.token, state(), AGENT)
        self.jobs.report(apply, claim.token, {'resolve_version': '20.2', 'restore_point': POINT, 'validation': {'ok': False}}, AGENT)
        self.assertEqual(self.job('editor', apply).result,
                         {'job': apply, 'kind': 'apply', 'state': 'failed', 'reason': 'Validation failed after the apply', 'changed': None})

    def test_an_apply_whose_project_another_mac_holds_at_the_claim_is_refused(self) -> None:
        self.grant()
        number = self.plan().result['plan_job']
        self.agent_reads()
        apply = self.mark(number)
        with patch.object(ResolveAgentJobs, 'lease_holder', return_value='edit-b'):
            self.assertIsNone(self.jobs.claim(AGENT))
        answer = self.job('editor', apply).result
        self.assertEqual((answer['state'], answer['reason']), ('refused', 'The Resolve project is open for writing on edit-b'))

    def test_an_expired_lease_is_failed_before_and_after_the_job_is_buried(self) -> None:
        self.grant()
        number = self.plan().result['plan_job']
        self.agent_claims()
        later = self.registry._clock() + LEASE_SECONDS + 1
        self.registry._clock = lambda: later
        expected = {'job': number, 'kind': 'plan', 'state': 'failed', 'reason': LEASE_EXPIRED, 'changed': None}
        self.assertEqual(self.job('editor', number).result, expected)
        stored = self.jobs.job(number)
        assert stored is not None
        self.assertEqual(stored.state, 'claimed')  # the read wrote nothing
        self.assertIsNone(self.jobs.claim(AGENT))  # the next claim buries it
        self.assertEqual(self.job('editor', number).result, expected)

    def test_only_the_starter_and_the_owner_read_a_job_and_others_cannot_tell_it_exists(self) -> None:
        self.grant()
        number = self.plan().result['plan_job']
        self.agent_reads()
        apply = self.mark(number)
        missing = self.job('other', 999)
        self.assertIsInstance(missing, Refused)
        for job in (number, apply):
            with self.subTest(job=job):
                self.assertEqual(self.job('other', job), missing)
                self.assertIsInstance(self.job('owner', job), Done)
                self.assertIsInstance(self.job('editor', job), Done)

    def test_a_job_that_is_not_a_vfxprep_job_does_not_exist_for_the_job_verb(self) -> None:
        with self.registry._transaction() as db:
            stamp = self.jobs.enqueue_stamp(db, host=base.HOST, resolve_project=base.REF, stamp='t6t_' + '2' * 32, timeline='Ep1', key='s')
            probe = self.jobs.enqueue_probe(db, host=base.HOST, turnover='/T', key='p')
        missing = self.job('owner', 999)
        for job in (stamp, probe):
            with self.subTest(job=job):
                self.assertEqual(self.job('owner', job), missing)

    def test_the_cli_runs_both_verbs(self) -> None:
        env = {'T6_PREVIEW_SIGNING_KEY': 'signing', 'T6_PERSON_ID': 'owner'}
        with patch.dict(os.environ, env, clear=True), patch('t6.apps.cli._open_registry', return_value=self.registry), client_patch(lambda _t: None):
            out = io.StringIO()
            with redirect_stdout(out):
                main(['vfxprep', 'plan', '--package', base.PACKAGE, '--resolve-project', base.REF, '--host', base.HOST])
            number = json.loads(out.getvalue())['result']['plan_job']
            out = io.StringIO()
            with redirect_stdout(out):
                main(['vfxprep', 'job', '--job', str(number)])
        self.assertEqual(json.loads(out.getvalue())['result']['state'], 'queued')

    def test_both_verbs_are_catalogued_for_staff_and_neither_is_an_mcp_tool(self) -> None:
        listed = {entry.verb: entry for entry in VERBS if entry.noun == 'vfxprep'}
        self.assertEqual({listed['plan'].role, listed['job'].role}, {'staff'})
        self.assertFalse({'vfxprep__plan', 'vfxprep__job'} & {tool['name'] for tool in MCPServer(None).tools()})


class PlanHostPickTests(unittest.TestCase):
    """`vfxprep plan` without `host` picks the Mac as the writes do."""

    def setUp(self) -> None:
        fixture = host_pick.HostPickTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.registry, self.beat = fixture.registry, fixture.beat

    def plan(self, actor: str = 'owner', **extra: Any) -> Any:
        return call(self.registry, actor, 'plan', VfxPrepPlanInput(package=base.PACKAGE, resolve_project=base.REF, **extra))

    def test_a_grant_revoked_while_the_mac_is_picked_queues_nothing(self) -> None:
        with self.registry._transaction() as db:
            db.execute("INSERT INTO vfxprep_grants VALUES ('editor', ?, 'owner', 0, 9e12, NULL, 0)", (base.PACKAGE,))
        self.beat(base.HOST, base.REF)

        def pick_then_revoke(*args: Any) -> Any:
            picked = pick_host(*args)
            with self.registry._transaction() as db:
                db.execute('UPDATE vfxprep_grants SET revoked_at = 1')
            return picked

        with patch('t6.deliverables.vfxprep.writes.pick_host', pick_then_revoke):
            refused = self.plan('editor')
        assert isinstance(refused, Refused), refused
        self.assertEqual(refused.rule, 'no_grant')
        with self.registry._transaction() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM internal_jobs WHERE kind = 'resolve.plan'").fetchone()[0], 0)

    def test_the_mac_with_the_project_open_gets_the_job_and_a_retry_keeps_it(self) -> None:
        self.beat(base.HOST, base.REF)
        first = self.plan(idempotency_key='k')
        assert isinstance(first, Done), first
        self.assertEqual(first.result['host'], base.HOST)
        self.beat(host_pick.OTHER, base.REF)  # two Macs now: a retry still answers with the first job
        self.assertEqual(self.plan(idempotency_key='k'), first)

    def test_two_macs_need_a_person(self) -> None:
        self.beat(base.HOST, base.REF)
        self.beat(host_pick.OTHER, base.REF)
        answer = self.plan()
        assert isinstance(answer, NeedsPerson), answer
        self.assertEqual([choice['host'] for choice in answer.choices or []], [base.HOST, host_pick.OTHER])


if __name__ == '__main__':
    unittest.main()
