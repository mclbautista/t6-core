"""`resolve.markers` on the T6 agent (#870, spec #856): the read behind `/tl` and `/tlsync`, run by the Resolve adapter against the fake Resolve.

It reads only the project already open in Resolve, finds the timeline by its stamp (read both ways, #579 rule 4) and writes nothing.
The server side (`/v1/agent/claim` by ready kinds, the report's shape) runs here too, against the in-memory t6 database."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from agent_api_fake import FakeAPI
from t6.agent.agent import Agent, run_inline
from t6.agent.fake_resolve import FakeResolve, ProjectManager, Timeline
from t6.agent.home import DEFAULT_LIMITS, AgentHome
from t6.agent.resolve_adapter import ResolveAdapter
from t6.resolve.agent_jobs import MARKERS, PLAN, Invalid, ResolveAgentJobs, agent_identity
from t6.resolve.timelines import ScriptingTimelines
from t6.resolve.worker import markers_handler
from t6.worker.client import WorkerJob
from test_person import MemoryRegistry

STAMP = 't6t_' + 'a' * 32
OTHER = 't6t_' + 'b' * 32
REF = 'Local Database/Shows/show'
FORBIDDEN = {ProjectManager: ('LoadProject', 'SetCurrentDatabase', 'SaveProject', 'CloseProject'),
             Timeline: ('AddMarker', 'UpdateMarkerCustomData', 'DeleteMarkerAtFrame', 'DeleteMarkerByCustomData', 'SetName')}


def stamp_marker(stamp: str) -> dict[str, Any]:
    return {'color': 'Blue', 'name': 'T6', 'note': 'T6 Timeline stamp', 'duration': 1, 'customData': stamp}


class MarkersCase(unittest.TestCase):
    def setUp(self) -> None:
        self.resolve = FakeResolve(project_name='show', fps=24.0, main_timeline='MAIN')
        self.timeline('Ep1 v3', STAMP, {48: ('Cyan', 'Fix flicker', ''), 96: ('Red', 'Wrong plate', 'check the plate'), 120: ('Cyan', '', 'Roto edge')})
        self.timeline('Ep2', OTHER, {24: ('Green', 'Other', '')})
        self.api = FakeAPI()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = AgentHome(Path(directory.name) / 'agent')

    def timeline(self, name: str, stamp: str | None, markers: dict[int, tuple[str, str, str]], start: str = '01:00:00:00') -> Any:
        made = self.resolve._make_timeline(name, start)
        if stamp is not None:
            made.markers[0] = stamp_marker(stamp)
        for frame, (color, label, note) in markers.items():
            made.markers[frame] = {'color': color, 'name': label, 'note': note, 'duration': 2 if frame == 96 else 1, 'customData': ''}
        return made

    def queue(self, stamp: str = STAMP, resolve_project: str = REF) -> int:
        return self.api.queue(MARKERS, {'host': 'edit-a', 'project': 't6p_x', 'resolve_project': resolve_project, 'stamp': stamp, 'read': 'lt1'})

    def run_once(self) -> str | None:
        return Agent(self.api, [ResolveAdapter(self.resolve.scriptapp)], self.home, runner=run_inline, version='0.0.0').run_once()

    def legacy(self, stamp: str = STAMP) -> Any:
        """What the legacy worker's `markers_handler` returned for the same timeline, its `ScriptingTimelines` reading this fake Resolve
        (a project manager that can load only the open project stands in for the project server)."""
        resolve = self.resolve

        class Manager:
            def __init__(self) -> None:
                self.real = resolve.connect().GetProjectManager()

            def __getattr__(self, name: str) -> Any:
                return getattr(self.real, name)

            def GetDatabaseList(self) -> list[dict[str, str]]:
                return [{'DbType': 'Disk', 'DbName': 'Local Database'}]

            def GotoRootFolder(self) -> bool:
                return True

            def OpenFolder(self, name: str) -> bool:
                return name == 'Shows'

            def GetProjectListInCurrentFolder(self) -> list[str]:
                return ['show']

            def LoadProject(self, name: str) -> Any:
                return self.real.GetCurrentProject()

        class App:
            def GetProjectManager(self) -> Manager:
                return Manager()

        job = WorkerJob(1, 'resolve', 'resolve.markers', 'k', {'project': 't6p_x', 'resolve_project': REF, 'stamp': stamp, 'read': 'lt1'}, 't', 1)
        return markers_handler(ScriptingTimelines(App))(job)


class MarkersJobTests(MarkersCase):
    def test_the_report_is_what_the_legacy_markers_handler_returned_without_the_stamp_marker(self) -> None:
        self.queue()
        self.assertEqual(self.run_once(), 'done')
        report = self.api.reports[1]
        self.assertEqual(report, self.legacy())
        self.assertEqual(report, {'uuid': 'fake-uuid-2', 'name': 'Ep1 v3', 'stamp': STAMP, 'markers': [
            {'frame': 48, 'color': 'Cyan', 'name': 'Fix flicker', 'note': '', 'duration': 1, 'timecode': '01:00:02:00'},
            {'frame': 96, 'color': 'Red', 'name': 'Wrong plate', 'note': 'check the plate', 'duration': 2, 'timecode': '01:00:04:00'},
            {'frame': 120, 'color': 'Cyan', 'name': '', 'note': 'Roto edge', 'duration': 1, 'timecode': '01:00:05:00'}]})

    def test_a_project_that_is_not_open_fails_with_project_not_open_and_nothing_is_loaded_saved_or_written(self) -> None:
        calls: list[str] = []
        for cls, names in FORBIDDEN.items():
            for name in names:
                patcher = mock.patch.object(cls, name, create=True, side_effect=lambda *a, _name=name, **k: calls.append(_name))
                patcher.start()
                self.addCleanup(patcher.stop)
        self.queue(resolve_project='Local Database/Shows/another show')
        self.queue()
        self.assertEqual((self.run_once(), self.run_once()), ('failed', 'done'))
        reason = self.api.failures[1][0]
        self.assertTrue(reason.startswith('project_not_open: '), reason)
        self.assertEqual(calls, [])
        self.assertEqual(self.resolve.saves, 0)

    def test_a_stamp_visible_only_through_get_markers_is_still_found(self) -> None:
        self.resolve.read_only = True  # GetMarkerCustomData answers None; GetMarkers still holds the stamp (#579)
        timeline: Any = self.resolve.connect().GetProjectManager().GetCurrentProject()
        timeline = timeline.GetTimelineByIndex(2)
        self.assertEqual((timeline.GetMarkerCustomData(0), timeline.GetMarkers()[0]['customData']), (None, STAMP))
        self.queue()
        self.assertEqual(self.run_once(), 'done')
        self.assertEqual((self.api.reports[1]['name'], [m['frame'] for m in self.api.reports[1]['markers']]), ('Ep1 v3', [48, 96, 120]))

    def test_the_timeline_is_found_by_its_stamp_never_by_name(self) -> None:
        self.resolve._timeline_named('Ep2').name = 'Ep1 v3 copy'
        self.queue(OTHER)
        self.assertEqual(self.run_once(), 'done')
        self.assertEqual((self.api.reports[1]['uuid'], self.api.reports[1]['stamp']), ('fake-uuid-3', OTHER))

    def test_no_timeline_or_two_timelines_with_the_stamp_fail_with_the_reason(self) -> None:
        self.queue('t6t_' + 'c' * 32)
        self.assertEqual(self.run_once(), 'failed')
        self.assertEqual(self.api.failures[1][0], 'No timeline of the Resolve project carries that stamp')
        self.timeline('Ep1 v3 dup', STAMP, {})
        self.queue()
        self.assertEqual(self.run_once(), 'failed')
        self.assertEqual(self.api.failures[2][0], 'More than one timeline carries that stamp (a duplicate)')

    def test_the_adapter_runs_markers_under_the_read_time_limit(self) -> None:
        self.assertIn(MARKERS, ResolveAdapter(self.resolve.scriptapp).kinds)
        self.assertEqual(DEFAULT_LIMITS[MARKERS], DEFAULT_LIMITS[PLAN])
        self.assertEqual(self.home.config().limits[MARKERS], 300)


class MarkersClaimTests(unittest.TestCase):
    def setUp(self) -> None:
        self.registry = MemoryRegistry()
        self.addCleanup(self.registry.db.close)
        self.jobs = ResolveAgentJobs(self.registry)
        with self.registry._transaction() as db:
            self.job = self.jobs.enqueue_markers(db, host='edit-a', project='t6p_x', resolve_project=REF, stamp=STAMP, read='lt1')

    def test_an_agent_that_does_not_list_resolve_markers_in_its_ready_kinds_never_claims_one(self) -> None:
        self.assertIsNone(self.jobs.claim(agent_identity('edit-a'), ['resolve.plan', 'resolve.apply', 'premiere.probe']))
        self.assertIsNone(self.jobs.claim(agent_identity('edit-a'), []))
        self.assertIsNone(self.jobs.claim(agent_identity('edit-b'), [MARKERS]))  # another Mac's queue
        claim = self.jobs.claim(agent_identity('edit-a'), [MARKERS])
        assert claim is not None
        self.assertEqual((claim.job_id, claim.kind, dict(claim.payload)),
                         (self.job, MARKERS, {'host': 'edit-a', 'project': 't6p_x', 'resolve_project': REF, 'stamp': STAMP, 'read': 'lt1'}))

    def test_a_report_must_have_the_markers_shape_and_the_jobs_stamp(self) -> None:
        claim = self.jobs.claim(agent_identity('edit-a'), [MARKERS])
        assert claim is not None
        marker = {'frame': 48, 'color': 'Cyan', 'name': 'Fix', 'note': '', 'duration': 1, 'timecode': '01:00:02:00'}
        for bad in ({'uuid': 'u', 'name': 'Ep1', 'stamp': OTHER, 'markers': []}, {'uuid': 'u', 'name': 'Ep1', 'stamp': STAMP},
                    {'uuid': 'u', 'name': 'Ep1', 'stamp': STAMP, 'markers': [{**marker, 'frame': '48'}]}):
            with self.assertRaises(Invalid):
                self.jobs.report(claim.job_id, claim.token, bad, agent_identity('edit-a'))
        self.jobs.report(claim.job_id, claim.token, {'uuid': 'u', 'name': 'Ep1', 'stamp': STAMP, 'markers': [marker]}, agent_identity('edit-a'))
        job = self.jobs.job(claim.job_id)
        assert job is not None
        result: Any = job.result
        self.assertEqual((job.state, result['value']['result']['markers']), ('done', [marker]))


if __name__ == '__main__':
    unittest.main()
