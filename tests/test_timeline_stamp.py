"""`timeline link` and `timeline restamp` stamp through the agent (#863, spec #856 D12): after the Confirm, a `resolve.plan` on the Mac with
the project open, then a `resolve.apply` with the plan's fingerprint and one `timeline.stamp` operation. The real agent loop and Resolve
adapter run here against the fake Resolve and the in-memory t6 database."""
from __future__ import annotations

import datetime as dt
import tempfile
import unittest
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from t6.apps.agent.agent import Agent, run_inline
from t6.apps.agent.fake_resolve import FakeResolve
from t6.apps.agent.home import AgentHome
from t6.apps.agent.operations import validate
from t6.apps.agent.resolve_adapter import ResolveAdapter
from t6.apps.agent.session import Refused as AgentRefused
from t6.client import APIError
from t6.ids import EntityKind, T6Id
from t6.preview import PreviewTokens
from t6.projects.registry import Registered
from t6.integrations.resolve.agent_heartbeats import AgentHeartbeats
from t6.integrations.resolve.agent_jobs import APPLY, PLAN, ClaimLost, FingerprintMismatch, ResolveAgentJobs, agent_identity
from t6.bays.timeline import TimelineStore
from t6.verbs import Done, NeedsPerson, Preview
from test_person import MemoryRegistry
from test_resolve_agent import HEARTBEAT

HOST = 'edit-a'
REF = 'Local/Show/Ep1'
STAMP = 't6t_' + 'a' * 32


def NOW() -> dt.datetime:
    return dt.datetime(2026, 12, 3, 9, 30, tzinfo=dt.timezone.utc)


class Bridge:
    """The agent's API calls, answered in process by the server side (`ResolveAgentJobs`) as the `/v1/agent/*` routes answer them."""

    def __init__(self, registry: MemoryRegistry, host: str) -> None:
        self.jobs, self.actor = ResolveAgentJobs(registry), agent_identity(host)

    @staticmethod
    def _call(action: Callable[[], None]) -> None:
        try:
            action()
        except FingerprintMismatch as error:
            raise APIError('{"error": "fingerprint_mismatch", "reason": "%s"}' % error, 409) from error
        except ClaimLost as error:
            raise APIError('claim lost', 409) from error

    def agent_claim(self, kinds: Sequence[str] | None = None) -> dict[str, Any] | None:
        claim = self.jobs.claim(self.actor, None if kinds is None else list(kinds))
        return None if claim is None else {'job_id': claim.job_id, 'kind': claim.kind, 'payload': dict(claim.payload), 'dedupe_key': claim.dedupe_key,
                                           'token': claim.token, 'attempt': claim.attempt}

    def agent_heartbeat(self, report: dict[str, Any]) -> None:
        pass  # the test records the heartbeat the host pick reads

    def agent_extend(self, job_id: int, token: str) -> None:
        self._call(lambda: self.jobs.extend(job_id, token, self.actor))

    def agent_check(self, job_id: int, token: str, state: dict[str, Any]) -> None:
        self._call(lambda: self.jobs.check(job_id, token, state, self.actor))

    def agent_report(self, job_id: int, token: str, data: dict[str, Any]) -> None:
        self._call(lambda: self.jobs.report(job_id, token, data, self.actor))

    def agent_fail(self, job_id: int, token: str, reason: str, data: dict[str, Any] | None = None) -> None:
        self._call(lambda: self.jobs.fail(job_id, token, reason, self.actor, data))


class StampThroughAgentTests(unittest.TestCase):
    def setUp(self) -> None:
        self.registry = MemoryRegistry()
        self.addCleanup(self.registry.db.close)
        self.registry._new_id = lambda: str(T6Id.mint(EntityKind.PROJECT))
        project = self.registry.register(actor='setup', idempotency_key='setup', notion_page_id='project')
        assert isinstance(project, Registered)
        self.project = project.project.id
        with self.registry._transaction() as db:
            db.execute("INSERT INTO media_locations VALUES ('t6m_r', ?, ?, 'resolve-project', ?, 'resolve-project', 1, NULL)", (self.project, self.project, REF))
        self.store = TimelineStore(self.registry, PreviewTokens('signing'))
        self.resolve = FakeResolve(project_name='Ep1', main_timeline='Ep1 v1')
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.tmp = Path(directory.name)
        self.beat(HOST, REF)

    def beat(self, host: str, *resolve_projects: str) -> None:
        AgentHeartbeats(self.registry).record(agent_identity(host), {**HEARTBEAT, 'projects': {'resolve': list(resolve_projects), 'premiere': []}})

    def run_agent(self) -> list[str | None]:
        """The agent on HOST runs every job queued for it (a plan queues its apply)."""
        agent = Agent(Bridge(self.registry, HOST), [ResolveAdapter(self.resolve.scriptapp, now=NOW, restore_root=self.tmp / 'restore')],
                      AgentHome(self.tmp / 'agent'), runner=run_inline, version='0.0.0')
        outcomes: list[str | None] = []
        while (outcome := agent.run_once()) is not None:
            outcomes.append(outcome)
        return outcomes

    def confirm(self, write: Callable[..., Any], values: dict[str, Any], key: str) -> Done:
        preview = write(values, actor='alice', idempotency_key=key)
        assert isinstance(preview, Preview), preview
        done = write(values, actor='alice', idempotency_key=key, confirm=preview.token)
        assert isinstance(done, Done), done
        return done

    def timeline(self, stamp: str) -> tuple[str, str | None, str | None]:
        row: tuple[str, str | None, str | None] = self.registry.db.execute('SELECT stamp_state, stamp_reason, resolve_uuid FROM timelines WHERE id=?', (stamp,)).fetchone()
        return row

    def result(self, job: Any) -> Any:
        """What a finished job reported."""
        return job.result['value']['result']

    def first_frame(self, name: str) -> dict[str, Any] | None:
        return next(t for t in self.resolve.project.timelines if t.name == name).markers.get(0)

    def jobs(self, kind: str) -> list[Any]:
        return ResolveAgentJobs(self.registry).queue.find(kind)

    def test_a_confirmed_link_writes_and_reads_back_the_stamp_on_the_mac_with_the_project_open(self) -> None:
        done = self.confirm(self.store.write, {'project': self.project, 'timeline': 'Ep1 v1', 'stamp': STAMP}, 'one')
        self.assertEqual((done.result['stamp_state'], done.result['host']), ('pending', HOST))
        self.assertEqual(self.run_agent(), ['done', 'done'])
        self.assertEqual(self.first_frame('Ep1 v1'), {'color': 'Blue', 'name': 'T6', 'note': 'T6 Timeline stamp', 'duration': 1, 'customData': STAMP})
        self.assertEqual(self.resolve.saves, 1)
        self.assertEqual(self.timeline(STAMP), ('stamped', None, 'fake-uuid-1'))
        [plan], [apply] = self.jobs(PLAN), self.jobs(APPLY)
        self.assertEqual(plan.job_id, done.result['stamp_job'])
        self.assertEqual(apply.payload['operations'], [{'op': 'timeline.stamp', 'timeline': 'Ep1 v1', 'stamp': STAMP, 'replaces': None, 'canonical': None}])
        self.assertEqual(apply.payload['fingerprint'], self.result(plan)['fingerprint'])

    def test_a_stamp_queued_on_the_agent_when_the_worker_retires_fails_then_lands_when_the_agent_stamps(self) -> None:
        """#861 D26: the retirement migration leaves no Timeline `pending`. A stamp already queued on the agent (#863) fails with the reason
        like the rest, and the agent's own outcome still settles it: stamped when it writes, failed with its reason when it cannot."""
        from t6.projects.registry.sqlite import RESOLVE_WORKER_RETIRED, _retire_resolve_worker
        self.confirm(self.store.write, {'project': self.project, 'timeline': 'Ep1 v1', 'stamp': STAMP}, 'one')
        with self.registry._transaction() as db:
            _retire_resolve_worker(db)
        self.assertEqual(self.timeline(STAMP), ('failed', RESOLVE_WORKER_RETIRED, None))
        self.assertEqual(self.run_agent(), ['done', 'done'])
        self.assertEqual(self.timeline(STAMP), ('stamped', None, 'fake-uuid-1'))

    def test_a_stamp_queued_on_the_agent_when_the_worker_retires_takes_the_agents_failure_reason(self) -> None:
        from t6.projects.registry.sqlite import _retire_resolve_worker
        self.resolve.read_only = True
        self.confirm(self.store.write, {'project': self.project, 'timeline': 'Ep1 v1', 'stamp': STAMP}, 'one')
        with self.registry._transaction() as db:
            _retire_resolve_worker(db)
        self.assertEqual(self.run_agent(), ['done', 'failed'])
        self.assertEqual(self.timeline(STAMP)[:2], ('failed', 'Resolve has the project open read-only; nothing was written'))

    def test_a_restore_point_exists_before_the_stamp_is_written(self) -> None:
        self.confirm(self.store.write, {'project': self.project, 'timeline': 'Ep1 v1', 'stamp': STAMP}, 'one')
        self.run_agent()
        restore = self.result(self.jobs(APPLY)[0])['restore_point']
        self.assertEqual(set(restore), {'drp', 'drt', 'otio'})
        self.assertTrue(all(Path(path).is_file() and str(path).startswith(str(self.tmp / 'restore')) for path in restore.values()))

    def test_no_restore_point_no_stamp(self) -> None:
        self.resolve.exports_fail = True
        self.confirm(self.store.write, {'project': self.project, 'timeline': 'Ep1 v1', 'stamp': STAMP}, 'one')
        self.assertEqual(self.run_agent(), ['done', 'failed'])
        self.assertIsNone(self.first_frame('Ep1 v1'))
        state, reason, _ = self.timeline(STAMP)
        self.assertEqual(state, 'failed')
        self.assertIn('Backtrack point failed', reason or '')

    def test_a_first_frame_marker_without_a_stamp_is_never_changed(self) -> None:
        self.resolve.project.timelines[0].markers[0] = {'color': 'Red', 'name': 'editor note', 'note': 'keep', 'duration': 1, 'customData': ''}
        self.confirm(self.store.write, {'project': self.project, 'timeline': 'Ep1 v1'}, 'gen')
        self.assertEqual(self.run_agent(), ['done', 'failed'])
        self.assertEqual(self.first_frame('Ep1 v1'), {'color': 'Red', 'name': 'editor note', 'note': 'keep', 'duration': 1, 'customData': ''})
        self.assertEqual(self.resolve.saves, 0)
        stamp = self.registry.db.execute('SELECT id FROM timelines').fetchone()[0]
        self.assertEqual(self.timeline(stamp)[:2], ('failed', 'The first frame has a marker without a stamp; T6 does not change it'))

    def test_a_read_only_session_is_a_failed_job_and_nothing_is_written(self) -> None:
        self.resolve.read_only = True
        self.confirm(self.store.write, {'project': self.project, 'timeline': 'Ep1 v1', 'stamp': STAMP}, 'one')
        self.assertEqual(self.run_agent(), ['done', 'failed'])
        self.assertIsNone(self.first_frame('Ep1 v1'))
        self.assertEqual(self.timeline(STAMP)[:2], ('failed', 'Resolve has the project open read-only; nothing was written'))

    def test_a_stamp_seen_only_in_get_markers_is_still_the_stamp(self) -> None:
        """In a read-only session GetMarkerCustomData answers None while GetMarkers holds the stamp: None is never "no stamp"."""
        from t6.apps.agent.operations import first_frame_stamp
        from t6.apps.agent.session import Session
        self.resolve.project.timelines[0].markers[0] = {'color': 'Blue', 'name': 'T6', 'note': '', 'duration': 1, 'customData': STAMP}
        self.resolve.read_only = True
        session = Session(self.resolve.connect())
        self.assertEqual(first_frame_stamp(session.find_timeline('Ep1 v1')), (True, STAMP))

    def test_another_open_project_fails_the_job_and_nothing_is_written(self) -> None:
        self.resolve.project.name = 'Ep2'
        self.confirm(self.store.write, {'project': self.project, 'timeline': 'Ep1 v1', 'stamp': STAMP}, 'one')
        self.assertEqual(self.run_agent(), ['failed'])
        self.assertIsNone(self.first_frame('Ep1 v1'))
        self.assertEqual(self.timeline(STAMP)[:2], ('failed', "The open Resolve project is 'Ep2', not 'Local/Show/Ep1'"))
        self.assertEqual(self.jobs(APPLY), [])

    def test_the_same_stamp_already_on_the_timeline_is_left_as_it_is(self) -> None:
        self.resolve.project.timelines[0].markers[0] = {'color': 'Blue', 'name': 'T6', 'note': 'T6 Timeline stamp', 'duration': 1, 'customData': STAMP}
        self.confirm(self.store.write, {'project': self.project, 'timeline': 'Ep1 v1', 'stamp': STAMP}, 'one')
        self.assertEqual(self.run_agent(), ['done', 'done'])
        self.assertEqual((self.timeline(STAMP), self.resolve.saves), (('stamped', None, 'fake-uuid-1'), 0))

    def test_restamp_gives_the_duplicate_a_new_stamp_and_the_canonical_keeps_its_own(self) -> None:
        self.confirm(self.store.write, {'project': self.project, 'timeline': 'Ep1 v1', 'stamp': STAMP}, 'one')
        self.run_agent()
        copy = self.resolve._make_timeline('Ep1 v1 copy', '01:00:00:00')
        copy.markers[0] = {'color': 'Blue', 'name': 'T6', 'note': 'T6 Timeline stamp', 'duration': 1, 'customData': STAMP}  # duplicated in Resolve
        done = self.confirm(self.store.restamp, {'project': self.project, 'timeline': 'Ep1 v1 copy', 'stamp': STAMP}, 're')
        new = done.result['stamp']
        self.assertEqual(self.run_agent(), ['done', 'done'])
        self.assertEqual((self.first_frame('Ep1 v1 copy') or {})['customData'], new)
        self.assertEqual((self.first_frame('Ep1 v1') or {})['customData'], STAMP)
        self.assertEqual(self.timeline(new), ('stamped', None, copy.uuid))
        self.assertEqual(self.timeline(STAMP), ('stamped', None, 'fake-uuid-1'))

    def test_restamp_never_touches_the_canonical_timeline(self) -> None:
        self.confirm(self.store.write, {'project': self.project, 'timeline': 'Ep1 v1', 'stamp': STAMP}, 'one')
        self.run_agent()
        copy = self.resolve._make_timeline('Ep1 v1 copy', '01:00:00:00')
        copy.markers[0] = {'color': 'Blue', 'name': 'T6', 'note': 'T6 Timeline stamp', 'duration': 1, 'customData': STAMP}
        self.resolve.project.timelines[0].name, copy.name = 'Ep1 v1 copy', 'Ep1 v1 copy 2'  # the canonical is renamed to the copy's old name
        done = self.confirm(self.store.restamp, {'project': self.project, 'timeline': 'Ep1 v1 copy', 'stamp': STAMP}, 're')
        self.assertEqual(self.run_agent(), ['done', 'failed'])
        self.assertEqual((self.first_frame('Ep1 v1 copy') or {})['customData'], STAMP)
        self.assertEqual(self.timeline(done.result['stamp'])[:2], ('failed', 'That is the canonical Timeline; T6 does not re-stamp it'))

    def marker(self, stamp: str) -> dict[str, Any]:
        return {'color': 'Blue', 'name': 'T6', 'note': 'T6 Timeline stamp', 'duration': 1, 'customData': stamp}

    def markers(self) -> dict[str, dict[int, dict[str, Any]]]:
        return {t.name: {f: dict(m) for f, m in t.markers.items()} for t in self.resolve.project.timelines}

    def assert_refused(self, stamp: str, reason: str, before: dict[str, dict[int, dict[str, Any]]]) -> None:
        """The plan ran, the apply failed with `reason`, no marker changed and the project was not saved."""
        self.assertEqual(self.run_agent(), ['done', 'failed'])
        self.assertEqual(self.timeline(stamp)[:2], ('failed', reason))
        self.assertEqual(self.markers(), before)
        self.assertEqual(self.resolve.saves, 0)

    def test_a_timeline_carrying_a_different_stamp_is_refused_and_nothing_is_written(self) -> None:
        other = 't6t_' + 'b' * 32
        self.resolve.project.timelines[0].markers[0] = self.marker(other)
        before = self.markers()
        self.confirm(self.store.write, {'project': self.project, 'timeline': 'Ep1 v1', 'stamp': STAMP}, 'one')
        self.assert_refused(STAMP, 'The timeline carries a different stamp', before)

    def test_a_stamp_already_on_another_timeline_is_refused_and_nothing_is_written(self) -> None:
        self.resolve._make_timeline('Ep1 v2', '01:00:00:00').markers[0] = self.marker(STAMP)
        before = self.markers()
        self.confirm(self.store.write, {'project': self.project, 'timeline': 'Ep1 v1', 'stamp': STAMP}, 'one')
        self.assert_refused(STAMP, 'The stamp is already on another timeline of the Resolve project', before)

    def test_two_timelines_of_one_name_is_refused_and_nothing_is_written(self) -> None:
        self.resolve._make_timeline('Ep1 v1', '02:00:00:00')
        before = self.markers()
        self.confirm(self.store.write, {'project': self.project, 'timeline': 'Ep1 v1', 'stamp': STAMP}, 'one')
        self.assert_refused(STAMP, 'More than one timeline of that name; give its Resolve ID', before)

    def test_no_timeline_of_that_name_or_resolve_id_is_refused_and_nothing_is_written(self) -> None:
        before = self.markers()
        self.confirm(self.store.write, {'project': self.project, 'timeline': 'Ep1 v9', 'stamp': STAMP}, 'one')
        self.assert_refused(STAMP, 'No timeline of that name or Resolve ID in the Resolve project', before)

    def test_restamp_of_a_timeline_that_is_not_a_duplicate_is_refused_and_nothing_is_written(self) -> None:
        self.confirm(self.store.write, {'project': self.project, 'timeline': 'Ep1 v1', 'stamp': STAMP}, 'one')
        self.run_agent()
        copy = self.resolve._make_timeline('Ep1 v1 copy', '01:00:00:00')
        copy.markers[0] = self.marker(STAMP)
        del self.resolve.project.timelines[0].markers[0]  # the canonical no longer carries the stamp: the copy is not a duplicate
        saves, before = self.resolve.saves, self.markers()
        done = self.confirm(self.store.restamp, {'project': self.project, 'timeline': 'Ep1 v1 copy', 'stamp': STAMP}, 're')
        self.assertEqual(self.run_agent(), ['done', 'failed'])
        self.assertEqual(self.timeline(done.result['stamp'])[:2], ('failed', 'Only a duplicate is re-stamped; no other timeline carries that stamp'))
        self.assertEqual((self.markers(), self.resolve.saves), (before, saves))

    def test_a_read_back_mismatch_fails_the_job_and_the_project_is_not_saved(self) -> None:
        self.resolve.drop_marker_data = True  # Resolve answers True to the write but the marker keeps no customData
        self.confirm(self.store.write, {'project': self.project, 'timeline': 'Ep1 v1', 'stamp': STAMP}, 'one')
        self.assertEqual(self.run_agent(), ['done', 'failed'])
        self.assertEqual(self.timeline(STAMP)[:2], ('failed', "Read-back mismatch: the first-frame marker holds '' (GetMarkers) and '' (GetMarkerCustomData)"))
        self.assertEqual(self.resolve.saves, 0)

    def test_no_mac_with_the_project_open_needs_a_person(self) -> None:
        self.beat(HOST, 'Local/Other/Ep9')
        answer = self.store.write({'project': self.project, 'timeline': 'Ep1 v1', 'stamp': STAMP}, actor='alice', idempotency_key='one')
        assert isinstance(answer, NeedsPerson), answer
        self.assertEqual(answer.choices, [{'host': HOST, 'label': HOST}])
        self.assertEqual(self.registry.db.execute('SELECT COUNT(*) FROM timelines').fetchone()[0], 0)
        bad = self.store.write({'project': self.project, 'timeline': 'Ep1 v1', 'stamp': STAMP, 'host': 'Not A Host'}, actor='alice', idempotency_key='bad')
        self.assertEqual((bad.outcome, getattr(bad, 'rule', None)), ('refused', 'input'))
        # The person picks the Mac: the host is part of what is confirmed.
        done = self.confirm(self.store.write, {'project': self.project, 'timeline': 'Ep1 v1', 'stamp': STAMP, 'host': HOST}, 'two')
        self.assertEqual(done.result['host'], HOST)
        self.assertEqual(self.jobs(PLAN)[0].queue, 'agent-' + HOST)
        self.assertEqual(self.jobs(APPLY), [])


class StampOperationTests(unittest.TestCase):
    def test_validate_refuses_a_stamp_operation_that_does_not_fit(self) -> None:
        good = {'op': 'timeline.stamp', 'timeline': 'Ep1 v1', 'stamp': STAMP, 'replaces': None, 'canonical': None}
        self.assertEqual(validate([good]), [good])
        for bad in ({**good, 'stamp': 'nope'}, {**good, 'timeline': ' '}, {**good, 'replaces': 'nope'}, {**good, 'canonical': 3},
                    {k: v for k, v in good.items() if k != 'replaces'}):
            with self.assertRaises(AgentRefused, msg=bad):
                validate([bad])


if __name__ == '__main__':
    unittest.main()
