"""The Resolve adapter's plan and apply jobs against the fake Resolve and the in-memory agent API (moved from resolve-automation's
test_executor.py, #860). Jobs run in this process here (`run_inline`); tests/test_agent.py covers the child process."""
from __future__ import annotations

import datetime as dt
import inspect
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from agent_api_fake import FakeAPI
from t6.apps.agent import operations
from t6.apps.agent.agent import Agent, run_inline
from t6.apps.agent.fake_resolve import FakeResolve, FakeResolveError, MediaPool, Project, Timeline
from t6.apps.agent.home import AgentHome
from t6.apps.agent.operations import apply_one, validate, verify
from t6.apps.agent.resolve_adapter import ResolveAdapter
from t6.apps.agent.session import Refused, Session
from t6.apps.agent.state import read_state
from t6.client import Client
from t6.integrations.resolve.agent_jobs import fingerprint


def NOW() -> dt.datetime:
    return dt.datetime(2026, 12, 1, 9, 30, tzinfo=dt.timezone.utc)


NESTED: dict[str, Any] = {"op": "timeline.create_nested", "name": "SH010_PL01", "start_timecode": "01:00:10:00",
                          "clips": [{"source": "A001.mxf", "start_frame": 10, "end_frame": 61}], "place": {"track": 1, "record_frame": 86400 + 24},
                          "resolution": {"width": 5792, "height": 3056}}
MARKER: dict[str, Any] = {"op": "marker.add", "timeline": "MAIN", "frame": 24, "color": "Blue", "name": "SH010", "note": "VFX", "duration": 1,
                          "custom_data": '{"t6": "t6f_x"}'}
STAMP = "t6t_abc123"
TAG = '{"t6": "t6f_x"}'
PLACE = {"track": 1, "record_frame": 86400 + 24}
STAMPED: dict[str, Any] = {"op": "marker.add", "timeline": "SH010_PL01", "frame": 0, "color": "Blue", "name": "stamp", "note": "", "duration": 1,
                           "custom_data": STAMP}


def rename(old: Any, new: Any) -> dict[str, Any]:
    return {"op": "timeline.rename", "timeline": old, "name": new}


def marker_delete(timeline: str = "MAIN", frame: Any = 24, custom_data: str = TAG) -> dict[str, Any]:
    return {"op": "marker.delete", "timeline": timeline, "frame": frame, "custom_data": custom_data}


def tl_delete(timeline: str = "SH010_PL01", stamp: str = STAMP, place: Any = None) -> dict[str, Any]:
    return {"op": "timeline.delete", "timeline": timeline, "stamp": stamp, "place": place}


def imp(names: tuple[str, ...] = ("A", "B"), main: str = "A", file: str = "/x/backup.drt", expect: Any = None) -> dict[str, Any]:
    expect = expect if expect is not None else [{"name": n, "start_timecode": "01:00:00:00", "markers": [0, 24]} for n in names]
    return {"op": "timeline.import", "file": file, "names": list(names), "main": main, "expect": expect}


class ResolveJobCase(unittest.TestCase):
    def setUp(self) -> None:
        self.host = FakeResolve(project_name="WED", main_timeline="MAIN", main_start_tc="01:00:00:00")
        self.host.add_source_clip("A001.mxf", frames=500)
        self.api = FakeAPI()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.tmp = Path(directory.name)
        self.home = AgentHome(self.tmp / "agent")

    def run_once(self) -> str | None:
        agent = Agent(self.api, [ResolveAdapter(self.host.scriptapp, now=NOW)], self.home, runner=run_inline, version="0.0.0")
        return agent.run_once()

    def project(self) -> Any:
        return self.host.connect().GetProjectManager().GetCurrentProject()

    def current_name(self) -> str | None:
        return self.host.current_name()

    def planned_state(self) -> dict[str, Any]:
        with Session(self.host.connect()) as s:
            return read_state(s)

    def timeline_of(self, name: str) -> dict[str, Any]:
        return next(t for t in self.planned_state()["timelines"] if t["name"] == name)

    def main_markers(self) -> dict[str, Any]:
        markers: dict[str, Any] = self.planned_state()["timelines"][0]["markers"]
        return markers

    def queue_apply(self, ops: list[dict[str, Any]], state: dict[str, Any] | None = None) -> int:
        return self.api.queue("resolve.apply", {"host": "edit-a", "resolve_project": "WED", "plan_job": 1,
                                                "fingerprint": fingerprint(state or self.planned_state()), "operations": ops, "turnover": str(self.tmp)})

    def apply(self, ops: list[dict[str, Any]]) -> str | None:
        self.queue_apply(ops)
        return self.run_once()

    def failure(self, job: int) -> str:
        return str(self.api.failures[job][0])


class PlanAndApplyTests(ResolveJobCase):
    def test_plan_reports_state_and_version(self) -> None:
        self.api.queue("resolve.plan", {"host": "edit-a", "resolve_project": "WED"})
        self.assertEqual(self.run_once(), "done")
        report = self.api.reports[1]
        self.assertEqual(report["resolve_version"], "19.1.0.0013")
        self.assertEqual((report["state"]["main"], report["state"]["project"]), ("MAIN", "WED"))
        self.assertEqual(fingerprint(report["state"]), fingerprint(self.planned_state()))  # stable, so an unchanged project matches
        self.assertEqual(self.current_name(), "MAIN")

    def test_nothing_queued(self) -> None:
        self.assertIsNone(self.run_once())

    def test_apply_writes_backs_up_validates_and_restores_main(self) -> None:
        self.queue_apply([MARKER, NESTED])
        self.assertEqual(self.run_once(), "done")
        report = self.api.reports[1]
        self.assertIs(report["validation"]["ok"], True)
        for name in ("drp", "drt", "otio"):
            path = report["restore_point"][name]
            self.assertGreater(os.path.getsize(path), 0)
            self.assertIn("/backups/20261201T093000Z_apply/", path)
        self.assertEqual([c[0] for c in self.api.calls if c[0] in ("check", "report")], ["check", "report"])  # checked before it was reported
        main = self.timeline_of("MAIN")
        self.assertEqual(main["markers"]["24"]["name"], "SH010")
        self.assertEqual((main["tracks"]["1"][0]["name"], main["tracks"]["1"][0]["left_offset"]), ("SH010_PL01", 0))
        self.assertEqual(self.current_name(), "MAIN")

    def test_apply_refused_when_state_changed(self) -> None:
        state = self.planned_state()
        self.queue_apply([MARKER], state)
        self.project().GetCurrentTimeline().AddMarker(5, "Red", "someone", "else", 1, "")  # the project changed after the plan
        self.assertEqual(self.run_once(), "refused")
        self.assertEqual(self.api.ended[1], "refused")
        self.assertNotIn(("fail", 1), self.api.calls)
        self.assertFalse((self.tmp / "backups").exists())
        self.assertEqual(self.main_markers().keys(), {"5"})  # nothing written
        self.assertEqual(self.current_name(), "MAIN")

    def test_apply_with_unknown_operation_writes_nothing(self) -> None:
        self.queue_apply([MARKER, {"op": "timeline.explode", "name": "MAIN"}])
        self.assertEqual(self.run_once(), "failed")
        self.assertIn("Unknown operation", self.failure(1))
        self.assertFalse((self.tmp / "backups").exists())
        self.assertEqual(self.main_markers(), {})
        self.assertEqual(self.current_name(), "MAIN")

    def test_apply_fails_when_backup_fails_and_writes_nothing(self) -> None:
        self.queue_apply([MARKER])
        self.host.exports_fail = True
        self.assertEqual(self.run_once(), "failed")
        self.assertIn("nothing was written", self.failure(1))
        self.assertEqual(self.main_markers(), {})
        self.assertEqual(self.current_name(), "MAIN")

    def test_failing_operation_ends_job_with_restore_point_and_main_current(self) -> None:
        bad = {**NESTED, "name": "SH020_PL01", "clips": [{"source": "A001.mxf", "start_frame": 10, "end_frame": 9999}]}  # outside the clip: fake raises mid-flow
        self.queue_apply([MARKER, bad])
        self.assertEqual(self.run_once(), "failed")
        reason, data = self.api.failures[1]
        self.assertEqual(set(data["restore_point"]), {"drp", "drt", "otio"})
        self.assertEqual(data["resolve_version"], "19.1.0.0013")
        self.assertEqual(self.current_name(), "MAIN")  # the nested timeline was current when it failed

    def test_marker_on_a_used_frame_is_not_overwritten(self) -> None:
        self.project().GetCurrentTimeline().AddMarker(24, "Red", "user", "mine", 1, "")
        self.queue_apply([MARKER])
        self.assertEqual(self.run_once(), "failed")
        self.assertEqual(self.main_markers()["24"]["name"], "user")

    def test_validation_failure_is_reported_not_failed(self) -> None:
        self.queue_apply([NESTED])
        with mock.patch.object(operations, "SPARE", 0):  # the planner and the validator disagree about the spare frame: the placement length is wrong
            self.assertEqual(self.run_once(), "invalid")
        self.assertIs(self.api.reports[1]["validation"]["ok"], False)
        self.assertEqual(self.current_name(), "MAIN")

    def test_lost_claim_stops_before_writing(self) -> None:
        self.queue_apply([MARKER])
        self.api.claim_lost = True
        self.assertEqual(self.run_once(), "lost")
        self.assertEqual(self.main_markers(), {})
        self.assertEqual(self.current_name(), "MAIN")

    def test_wrong_project_is_refused(self) -> None:
        self.api.queue("resolve.plan", {"host": "edit-a", "resolve_project": "OTHER"})
        self.assertEqual(self.run_once(), "failed")
        self.assertIn("not 'OTHER'", self.failure(1))

    def test_a_kind_no_adapter_runs_is_never_claimed(self) -> None:
        self.api.queue("premiere.probe", {"host": "edit-a", "turnover": str(self.tmp)})
        self.assertIsNone(self.run_once())
        self.assertEqual(self.api.calls, [("claim", ["resolve.plan", "resolve.apply", "resolve.markers", "resolve.observe"])])
        self.assertNotIn(1, self.api.ended)

    def test_main_restored_even_if_started_elsewhere_in_read(self) -> None:
        self.project().GetMediaPool().CreateEmptyTimeline("OTHER")  # leaves OTHER current
        self.host.project.current = self.host.project.timelines[0]
        self.api.queue("resolve.plan", {"host": "edit-a", "resolve_project": "WED"})
        self.run_once()
        self.assertEqual(self.current_name(), "MAIN")

    def test_fake_api_matches_t6_client(self) -> None:
        """Contract with the t6 client: the methods the agent calls exist with the same shape."""
        for name in ("agent_claim", "agent_heartbeat", "agent_extend", "agent_check", "agent_report", "agent_fail"):
            self.assertEqual(list(inspect.signature(getattr(Client, name)).parameters), list(inspect.signature(getattr(FakeAPI, name)).parameters), name)


class NestedTimelineTests(ResolveJobCase):
    def test_nested_timeline_gets_the_source_resolution(self) -> None:
        self.queue_apply([NESTED])
        self.assertEqual(self.run_once(), "done")
        self.assertIs(self.api.reports[1]["validation"]["ok"], True)
        self.assertEqual(self.timeline_of("SH010_PL01")["resolution"], "5792x3056")
        self.assertEqual(self.timeline_of("MAIN")["resolution"], "1920x1080")

    def test_nested_resolution_is_required_and_checked(self) -> None:
        for bad in ({k: v for k, v in NESTED.items() if k != "resolution"}, {**NESTED, "resolution": {"width": 0, "height": 3056}},
                    {**NESTED, "resolution": {"width": 5792}}, {**NESTED, "resolution": "5792x3056"}, {**NESTED, "resolution": {"width": True, "height": 3056}}):
            self.api.jobs.clear()
            self.api.ended.clear()
            self.queue_apply([bad])
            self.assertEqual(self.run_once(), "failed")
            self.assertIn("resolution", self.failure(len(self.api.jobs)))
        self.assertEqual([t["name"] for t in self.planned_state()["timelines"]], ["MAIN"])

    def test_verify_flags_a_wrong_nested_resolution(self) -> None:
        with Session(self.host.connect()) as s:
            apply_one(s, NESTED)
            state = read_state(s)
        self.assertIs(verify(state, [NESTED], True)["ok"], True)
        next(t for t in state["timelines"] if t["name"] == "SH010_PL01")["resolution"] = "1920x1080"
        self.assertIs(verify(state, [NESTED], True)["ok"], False)


class RenameTests(ResolveJobCase):
    def test_rename_changes_the_name_and_the_main_placement_follows(self) -> None:
        self.queue_apply([NESTED, rename("SH010_PL01", "SH010_PL02")])
        self.assertEqual(self.run_once(), "done")
        self.assertIs(self.api.reports[1]["validation"]["ok"], True)
        self.assertEqual([t["name"] for t in self.planned_state()["timelines"]], ["MAIN", "SH010_PL02"])
        self.assertEqual(self.timeline_of("MAIN")["tracks"]["1"][0]["name"], "SH010_PL02")
        self.assertEqual(self.current_name(), "MAIN")

    def test_two_phase_swap(self) -> None:
        other = {**NESTED, "name": "SH020_PL01", "place": {"track": 1, "record_frame": 86400 + 200}}
        self.queue_apply([NESTED, other])
        self.assertEqual(self.run_once(), "done")
        self.queue_apply([rename("SH010_PL01", "TMP_1"), rename("SH020_PL01", "TMP_2"), rename("TMP_1", "SH020_PL01"), rename("TMP_2", "SH010_PL01")])
        self.assertEqual(self.run_once(), "done")
        self.assertIs(self.api.reports[2]["validation"]["ok"], True)
        main = self.timeline_of("MAIN")["tracks"]["1"]
        self.assertEqual([(i["start"], i["name"]) for i in main], [(86400 + 24, "SH020_PL01"), (86400 + 200, "SH010_PL01")])
        self.assertEqual(self.current_name(), "MAIN")

    def test_rename_onto_a_taken_name_fails_without_renaming(self) -> None:
        other = {**NESTED, "name": "SH020_PL01", "place": {"track": 1, "record_frame": 86400 + 200}}
        self.queue_apply([NESTED, other])
        self.run_once()
        self.queue_apply([rename("SH010_PL01", "SH020_PL01")])
        self.assertEqual(self.run_once(), "failed")
        self.assertEqual(sorted(t["name"] for t in self.planned_state()["timelines"]), ["MAIN", "SH010_PL01", "SH020_PL01"])
        self.assertEqual(self.current_name(), "MAIN")

    def test_rename_of_a_missing_timeline_fails_the_job(self) -> None:
        self.queue_apply([rename("NOPE", "X")])
        self.assertEqual(self.run_once(), "failed")
        self.assertEqual(self.current_name(), "MAIN")

    def test_rename_main_keeps_main_current(self) -> None:
        self.queue_apply([rename("MAIN", "MAIN_2")])
        self.assertEqual(self.run_once(), "done")
        self.assertEqual(self.current_name(), "MAIN_2")
        self.assertIs(self.api.reports[1]["validation"]["ok"], True)

    def test_rename_after_another_timeline_became_current_uses_fresh_handles(self) -> None:
        # create_nested leaves other timelines current in the middle; the rename must still hit the right timeline and leave main current
        ops = [NESTED, rename("SH010_PL01", "TMP"), {**NESTED, "name": "SH020_PL01", "place": {"track": 1, "record_frame": 86400 + 200}}, rename("TMP", "SH010_PL09")]
        self.queue_apply(ops)
        self.assertEqual(self.run_once(), "done")
        self.assertEqual(sorted(t["name"] for t in self.planned_state()["timelines"]), ["MAIN", "SH010_PL09", "SH020_PL01"])
        self.assertEqual(self.current_name(), "MAIN")

    def test_rename_validation_refuses_bad_shapes(self) -> None:
        for bad in ({"op": "timeline.rename", "timeline": "A"}, {"op": "timeline.rename", "name": "B"}, rename("A", " "), rename("A", "A"), rename("A", 5)):
            with self.assertRaises(Refused):
                validate([bad])
        self.assertTrue(validate([rename("A", "B")]))

    def test_verify_flags_a_rename_that_did_not_happen(self) -> None:
        self.assertIs(verify(self.planned_state(), [rename("MAIN", "OTHER")], True)["ok"], False)


class UndoOperationTests(ResolveJobCase):
    """marker.delete, timeline.delete, timeline.import (#790)."""

    def test_marker_delete_removes_only_the_marker_with_that_custom_data(self) -> None:
        self.assertEqual(self.apply([MARKER]), "done")
        self.assertEqual(self.apply([marker_delete()]), "done")
        self.assertIs(self.api.reports[2]["validation"]["ok"], True)
        self.assertEqual(self.timeline_of("MAIN")["markers"], {})
        self.assertEqual(self.current_name(), "MAIN")

    def test_marker_delete_refuses_a_user_marker_or_other_custom_data(self) -> None:
        self.project().GetCurrentTimeline().AddMarker(24, "Red", "user", "mine", 1, "")
        self.assertEqual(self.apply([marker_delete()]), "failed")
        self.assertEqual(self.timeline_of("MAIN")["markers"]["24"]["name"], "user")
        self.assertEqual(self.apply([marker_delete(frame=99)]), "failed")  # no marker there
        self.assertEqual(self.current_name(), "MAIN")

    def test_marker_delete_on_a_non_main_timeline_leaves_main_current(self) -> None:
        self.assertEqual(self.apply([NESTED, STAMPED]), "done")
        self.assertEqual(self.apply([marker_delete("SH010_PL01", 0, STAMP)]), "done")
        self.assertEqual(self.timeline_of("SH010_PL01")["markers"], {})
        self.assertEqual(self.current_name(), "MAIN")

    def test_timeline_delete_removes_the_placement_then_the_timeline(self) -> None:
        self.assertEqual(self.apply([NESTED, STAMPED]), "done")
        self.assertEqual(self.apply([tl_delete(place=PLACE)]), "done")
        self.assertIs(self.api.reports[2]["validation"]["ok"], True)
        state = self.planned_state()
        self.assertEqual([t["name"] for t in state["timelines"]], ["MAIN"])
        self.assertEqual(state["timelines"][0]["tracks"]["1"], [])
        self.assertNotIn("SH010_PL01", self.host.clip_names())
        self.assertEqual(self.current_name(), "MAIN")

    def test_timeline_delete_without_place_for_a_timeline_that_was_never_placed(self) -> None:
        self.project().GetMediaPool().CreateEmptyTimeline("LOOSE").AddMarker(0, "Blue", "s", "", 1, STAMP)
        self.host.project.current = self.host.project.timelines[0]
        self.assertEqual(self.apply([tl_delete("LOOSE", place=None)]), "done")
        self.assertEqual([t["name"] for t in self.planned_state()["timelines"]], ["MAIN"])
        self.assertEqual(self.current_name(), "MAIN")

    def test_timeline_delete_refuses_a_wrong_or_missing_stamp(self) -> None:
        self.assertEqual(self.apply([NESTED]), "done")  # no stamp marker at frame 0
        self.assertEqual(self.apply([tl_delete(place=PLACE)]), "failed")
        self.assertIn("SH010_PL01", [t["name"] for t in self.planned_state()["timelines"]])
        self.assertEqual(self.apply([STAMPED]), "done")
        self.assertEqual(self.apply([tl_delete(stamp="t6t_other", place=PLACE)]), "failed")
        state = self.planned_state()
        self.assertIn("SH010_PL01", [t["name"] for t in state["timelines"]])
        self.assertEqual(len(state["timelines"][0]["tracks"]["1"]), 1)
        self.assertEqual(self.current_name(), "MAIN")

    def test_timeline_delete_never_deletes_the_main_timeline(self) -> None:
        self.assertEqual(self.apply([{**MARKER, "frame": 0, "custom_data": STAMP}]), "done")
        self.assertEqual(self.apply([tl_delete("MAIN", place=None)]), "failed")
        self.assertEqual([t["name"] for t in self.planned_state()["timelines"]], ["MAIN"])

    def test_timeline_delete_refuses_when_the_place_holds_something_else(self) -> None:
        self.assertEqual(self.apply([NESTED, STAMPED]), "done")
        self.assertEqual(self.apply([tl_delete(place={"track": 1, "record_frame": 86400 + 99})]), "failed")
        self.assertIn("SH010_PL01", [t["name"] for t in self.planned_state()["timelines"]])
        self.assertEqual(len(self.timeline_of("MAIN")["tracks"]["1"]), 1)

    def test_undo_planner_shaped_job_leaves_the_original_state(self) -> None:
        before = self.planned_state()
        self.assertEqual(self.apply([MARKER, NESTED, STAMPED]), "done")
        self.assertEqual(self.apply([tl_delete(place=PLACE), marker_delete()]), "done")
        after = self.planned_state()
        self.assertEqual(after["timelines"][0]["markers"], before["timelines"][0]["markers"])
        self.assertEqual([t["name"] for t in after["timelines"]], ["MAIN"])

    def test_delete_and_import_validation_refuse_bad_shapes(self) -> None:
        bads = [
            {"op": "marker.delete", "timeline": "A", "frame": 1}, {**marker_delete(), "frame": True}, {**marker_delete(), "frame": -1},
            {**marker_delete(), "custom_data": ""}, {**marker_delete(), "timeline": ""},
            {"op": "timeline.delete", "timeline": "A", "stamp": STAMP}, tl_delete(stamp="user"), tl_delete(stamp=""), tl_delete(place={"track": 1}),
            tl_delete(place={"track": "1", "record_frame": 2}), tl_delete(place="here"), tl_delete(timeline=""),
            {**imp(), "file": ""}, {**imp(), "names": []}, {**imp(), "names": ["A", "A"]}, {**imp(), "main": ""},
            {**imp(), "expect": []}, {**imp(), "expect": [{"name": "A", "start_timecode": "01:00:00:00", "markers": []}]},
            {**imp(), "expect": [{"name": "A", "start_timecode": "x", "markers": ["0"]}, {"name": "B", "start_timecode": "01:00:00:00", "markers": []}]},
            {**imp(), "expect": [{"name": "A", "start_timecode": "01:00:00:00", "markers": []}, {"name": "C", "start_timecode": "01:00:00:00", "markers": []}]},
        ]
        for bad in bads:
            with self.subTest(bad=bad), self.assertRaises(Refused):
                validate([bad])
        self.assertTrue(validate([marker_delete(), tl_delete(), tl_delete(place={"track": 1, "record_frame": 5}), imp()]))

    def test_verify_flags_marker_and_timeline_deletes_that_did_not_happen(self) -> None:
        self.assertEqual(self.apply([MARKER, NESTED, STAMPED]), "done")
        state = self.planned_state()
        self.assertIs(verify(state, [marker_delete()], True)["ok"], False)
        self.assertIs(verify(state, [tl_delete(place=PLACE)], True)["ok"], False)
        self.assertIs(verify(state, [tl_delete(place=None)], True)["ok"], False)
        self.assertIs(verify(state, [marker_delete(frame=77)], True)["ok"], True)
        self.assertIs(verify(state, [tl_delete("GONE", place=None)], True)["ok"], True)  # nothing named GONE exists


def fake_import(timelines: list[tuple[str, str, list[int]]], current: bool = True) -> Any:
    """Resolve's ImportTimelineFromFile is not measured, so the fake refuses it; these tests give it a stand-in that imports what the
    test says the .drt holds."""
    def import_timeline_from_file(self: Any, path: str, options: Any = None) -> Any:
        if not os.path.isfile(path):
            return None
        out = None
        for name, tc, markers in timelines:
            tl = self._host._make_timeline(name, tc)
            for offset in markers:
                tl.markers[offset] = {"color": "Blue", "name": "m", "note": "", "duration": 1, "customData": ""}
            out = out or tl
        if current:
            self._host._set_current(out)
        return self._r._w(Timeline, out)
    return import_timeline_from_file


class ImportTests(ResolveJobCase):
    def setUp(self) -> None:
        super().setUp()
        self.drt = self.tmp / "restore.drt"
        self.drt.write_bytes(b"drt")

    def patch_import(self, timelines: list[tuple[str, str, list[int]]]) -> None:
        patcher = mock.patch.object(MediaPool, "ImportTimelineFromFile", fake_import(timelines))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_the_fake_refuses_import_because_it_is_not_measured(self) -> None:
        with self.assertRaisesRegex(FakeResolveError, "not measured"):
            self.project().GetMediaPool().ImportTimelineFromFile(str(self.drt))
        self.assertEqual(self.apply([rename("MAIN", "t6aside-1-MAIN"), imp(("MAIN",), "MAIN", str(self.drt))]), "failed")
        self.assertIn("not measured", self.failure(1))
        self.assertEqual(self.current_name(), "t6aside-1-MAIN")

    def test_restore_flow_renames_aside_imports_and_makes_main_again(self) -> None:
        self.patch_import([("MAIN", "01:00:00:00", [0, 24]), ("SH010_PL01", "01:00:10:00", [0, 24])])
        ops = [rename("MAIN", "t6aside-1-MAIN"), imp(("MAIN", "SH010_PL01"), "MAIN", str(self.drt),
               [{"name": "MAIN", "start_timecode": "01:00:00:00", "markers": [0, 24]}, {"name": "SH010_PL01", "start_timecode": "01:00:10:00", "markers": [0, 24]}])]
        self.assertEqual(self.apply(ops), "done")
        self.assertIs(self.api.reports[1]["validation"]["ok"], True)
        state = self.planned_state()
        self.assertEqual(state["main"], "MAIN")
        self.assertEqual(sorted(t["name"] for t in state["timelines"]), ["MAIN", "SH010_PL01", "t6aside-1-MAIN"])
        self.assertEqual(self.current_name(), "MAIN")

    def test_import_refuses_a_name_that_is_taken_and_imports_nothing(self) -> None:
        self.patch_import([("MAIN", "01:00:00:00", [])])
        self.assertEqual(self.apply([imp(("MAIN",), "MAIN", str(self.drt), [{"name": "MAIN", "start_timecode": "01:00:00:00", "markers": []}])]), "failed")
        self.assertIn("MAIN", self.failure(1))
        self.assertIn("taken", self.failure(1))
        self.assertEqual([t["name"] for t in self.planned_state()["timelines"]], ["MAIN"])
        self.assertEqual(self.current_name(), "MAIN")

    def test_import_refuses_when_an_imported_timeline_differs_from_expect(self) -> None:
        self.patch_import([("OLD", "01:00:05:00", [0, 24])])
        for wrong in ({"start_timecode": "01:00:00:00", "markers": [0, 24]}, {"start_timecode": "01:00:05:00", "markers": [0]}):
            self.assertEqual(self.apply([imp(("OLD",), "MAIN", str(self.drt), [{"name": "OLD", **wrong}])]), "failed")
            self.assertIn("differs", self.failure(max(self.api.failures)))
            self.assertEqual(self.current_name(), "MAIN")
            self.host.project.timelines[:] = [t for t in self.host.project.timelines if t.name == "MAIN"]

    def test_import_refuses_a_missing_file_and_a_missing_main(self) -> None:
        self.patch_import([("OLD", "01:00:05:00", [])])
        ok = [{"name": "OLD", "start_timecode": "01:00:05:00", "markers": []}]
        self.assertEqual(self.apply([imp(("OLD",), "MAIN", str(self.tmp / "nope.drt"), ok)]), "failed")
        self.assertEqual([t["name"] for t in self.planned_state()["timelines"]], ["MAIN"])
        self.assertEqual(self.apply([imp(("OLD",), "NOPE", str(self.drt), ok)]), "failed")
        self.assertEqual(self.current_name(), "MAIN")

    def test_import_that_creates_other_names_than_asked_fails(self) -> None:
        self.patch_import([("OLD", "01:00:05:00", []), ("EXTRA", "01:00:00:00", [])])
        ok = [{"name": "OLD", "start_timecode": "01:00:05:00", "markers": []}]
        self.assertEqual(self.apply([imp(("OLD",), "MAIN", str(self.drt), ok)]), "failed")
        self.assertEqual(self.current_name(), "MAIN")

    def test_verify_import(self) -> None:
        state = self.planned_state()
        main_only = imp(("MAIN",), "MAIN", expect=[{"name": "MAIN", "start_timecode": "01:00:00:00", "markers": []}])
        self.assertIs(verify(state, [main_only], True)["ok"], True)
        self.assertIs(verify(state, [main_only], False)["ok"], False)
        self.assertIs(verify(state, [imp(("MAIN",), "MAIN", expect=[{"name": "MAIN", "start_timecode": "02:00:00:00", "markers": []}])], True)["ok"], False)
        self.assertIs(verify(state, [imp(("MAIN",), "MAIN", expect=[{"name": "MAIN", "start_timecode": "01:00:00:00", "markers": [3]}])], True)["ok"], False)
        self.assertIs(verify(state, [imp(("GONE",), "GONE")], True)["ok"], False)


class CallTimeLimitTests(ResolveJobCase):
    """#579 rule 2 (#863): every scripting call runs under a time limit; past it the job fails with `resolve_blocked` and is not retried."""

    def hang(self) -> tuple[Any, list[str]]:
        release = threading.Event()
        self.addCleanup(release.set)
        calls: list[str] = []

        def never_answers(*args: Any, **kwargs: Any) -> bool:
            calls.append("called")
            release.wait()
            return True
        return never_answers, calls

    def run_limited(self) -> tuple[str | None, float]:
        agent = Agent(self.api, [ResolveAdapter(self.host.scriptapp, now=NOW, call_limit=0.2)], self.home, runner=run_inline, version="0.0.0")
        started = time.monotonic()
        return agent.run_once(), time.monotonic() - started

    def test_a_write_call_that_never_answers_fails_the_apply_with_resolve_blocked_once(self) -> None:
        never_answers, calls = self.hang()
        self.queue_apply([MARKER])
        with mock.patch.object(Timeline, "AddMarker", never_answers):
            outcome, took = self.run_limited()
            self.assertEqual(outcome, "failed")
            self.assertLess(took, 10)  # the call's limit, not the job's 30 min
            reason, data = self.api.failures[1]
            self.assertTrue(reason.startswith("resolve_blocked: "), reason)
            self.assertIn("AddMarker", reason)
            self.assertIn("restore_point", data)  # written before the blocked call
            self.assertEqual(calls, ["called"])  # never retried
            self.assertIsNone(self.run_once())  # the job is not queued again

    def test_a_read_call_that_never_answers_fails_the_plan_with_resolve_blocked(self) -> None:
        never_answers, calls = self.hang()
        self.api.queue("resolve.plan", {"host": "edit-a", "resolve_project": "WED"})
        with mock.patch.object(Project, "GetTimelineCount", never_answers):
            outcome, took = self.run_limited()
        self.assertEqual(outcome, "failed")
        self.assertLess(took, 10)
        self.assertTrue(self.failure(1).startswith("resolve_blocked: "), self.failure(1))
        self.assertEqual((calls, self.api.reports.get(1)), (["called"], None))

    def test_a_blocked_restore_point_export_fails_with_resolve_blocked_and_writes_nothing(self) -> None:
        never_answers, calls = self.hang()
        self.queue_apply([MARKER])
        with mock.patch.object(Timeline, "Export", never_answers):
            self.assertEqual(self.run_limited()[0], "failed")
        self.assertTrue(self.failure(1).startswith("resolve_blocked: "), self.failure(1))
        self.assertEqual(self.main_markers(), {})

    def test_calls_that_answer_in_time_run_as_before(self) -> None:
        self.queue_apply([MARKER])
        self.assertEqual(self.run_limited()[0], "done")
        self.assertEqual(self.main_markers()["24"]["name"], "SH010")


if __name__ == "__main__":
    unittest.main()
