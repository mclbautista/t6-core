"""The `resolve.observe` job against the fake Resolve (#381): it reads the stamps of the one open project, and only reads."""
from __future__ import annotations

import datetime as dt
import unittest
from typing import Any

from agent_api_fake import FakeAPI
from t6.apps.agent.agent import Agent, run_inline
from t6.apps.agent.fake_resolve import FakeResolve
from t6.apps.agent.adapter import Readiness
from t6.apps.agent.home import AgentHome
from t6.apps.agent.resolve_adapter import ResolveAdapter

READS = {"GetVersionString", "GetProjectManager", "GetCurrentProject", "GetName", "GetUniqueId", "GetTimelineCount", "GetTimelineByIndex",
         "GetMarkers", "GetMarkerCustomData"}
FORBIDDEN = ("Add", "Update", "Delete", "Set", "Save", "Load", "Import", "Export", "Archive", "Render", "Open", "Create", "Close", "Append")
SERIAL = "SERIAL-A"


def NOW() -> dt.datetime:
    return dt.datetime(2026, 12, 3, 9, 30, tzinfo=dt.timezone.utc)


class Guarded:
    """A scripting object that answers only the read calls: any other call (a write, load, switch, save, import, export, archive or render)
    raises, and every call is recorded. `none_for` makes the named calls answer None, as a Resolve just woken from sleep does."""

    def __init__(self, target: Any, calls: list[str], none_for: frozenset[str], hide: frozenset[str] = frozenset(),
                 answers: dict[str, Any] | None = None) -> None:
        self._target, self._calls, self._none, self._hide, self._answers = target, calls, none_for, hide, answers or {}

    def __getattr__(self, name: str) -> Any:
        if name in self._hide and type(self._target).__name__ == "Project":  # a project call this Resolve version does not have
            raise AttributeError(name)
        if name.startswith(FORBIDDEN) or name not in READS:
            self._calls.append("FORBIDDEN " + name)
            raise AssertionError(f"resolve.observe called {name}")
        attribute = getattr(self._target, name)

        def call(*args: Any) -> Any:
            self._calls.append(name)
            if name in self._none:
                return None
            if name in self._answers:
                return self._answers[name]
            return self._wrap(attribute(*args))
        return call

    def _wrap(self, value: Any) -> Any:
        return value if isinstance(value, (str, int, float, bool, dict, type(None))) else Guarded(value, self._calls, self._none, self._hide, self._answers)


class ObserveCase(unittest.TestCase):
    def setUp(self) -> None:
        self.host = FakeResolve(project_name="WED", main_timeline="MAIN")
        self.api = FakeAPI()
        self.calls: list[str] = []
        self.none_for: frozenset[str] = frozenset()
        self.hide: frozenset[str] = frozenset()
        self.answers: dict[str, Any] = {}
        self.errors = 0

    def connect(self) -> Any:
        resolve = self.host.scriptapp()
        return None if resolve is None else Guarded(resolve, self.calls, self.none_for, self.hide, self.answers)

    def timeline(self, name: str, stamp: str | None = None, *, marker: str | None = None) -> None:
        """A timeline with a stamp on its first frame, or a first-frame marker holding `marker` instead."""
        created = self.host._make_timeline(name, "01:00:00:00")
        if stamp is not None or marker is not None:
            created.markers[0] = {"color": "Blue", "name": "T6", "note": "", "duration": 1, "customData": stamp or marker or ""}

    def observe(self, connect: Any = None, serial: Any = None, running: Any = None) -> dict[str, Any]:
        self.api.queue("resolve.observe", {"host": "edit-a"})
        adapter = ResolveAdapter(connect or self.connect, inspect=lambda: Readiness(True, None, "20", ["WED"]), now=NOW, serial=serial or (lambda: SERIAL),
                                 running=running)
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as tmp:
            agent = Agent(self.api, [adapter], AgentHome(Path(tmp)), runner=run_inline, version="0.0.0")
            outcome = agent.run_once()
        self.assertEqual(outcome, "done")
        return self.api.reports[len(self.api.jobs)]

    def test_stamped_unstamped_and_duplicate_timelines_are_reported_with_the_project(self) -> None:
        self.timeline("SH010", "t6t_aaa")
        self.timeline("SH020")
        self.timeline("SH030", "t6t_aaa")  # a duplicate stamp stays as read
        report = self.observe()
        self.assertEqual((report["result"], report["reason"], report["serial"], report["observed_at"]), ("observed", None, SERIAL, "2026-12-03T09:30:00+00:00"))
        self.assertEqual(report["project"], {"name": "WED", "unique_id": "fake-project-uuid", "matched_by": "unique_id"})
        self.assertEqual([(t["name"], t["stamp"], t["result"]) for t in report["timelines"]],
                         [("MAIN", None, "no_stamp"), ("SH010", "t6t_aaa", "stamped"), ("SH020", None, "no_stamp"), ("SH030", "t6t_aaa", "stamped")])
        self.assertTrue(all(t["unique_id"] for t in report["timelines"]))

    def test_a_renamed_timeline_keeps_its_stamp_and_its_unique_id(self) -> None:
        self.timeline("SH010", "t6t_aaa")
        before = {t["name"]: t for t in self.observe()["timelines"]}["SH010"]
        self.host._timeline_named("SH010").name = "SH010_renamed"
        after = {t["name"]: t for t in self.observe()["timelines"]}["SH010_renamed"]
        self.assertEqual((after["stamp"], after["unique_id"]), (before["stamp"], before["unique_id"]))

    def test_a_first_frame_marker_without_a_stamp_is_no_stamp(self) -> None:
        self.timeline("SH010", marker='{"t6": "t6f_x"}')
        self.assertEqual({t["name"]: t["result"] for t in self.observe()["timelines"]}["SH010"], "no_stamp")

    def test_a_project_without_a_unique_id_is_matched_by_name(self) -> None:
        self.host.project_unique_id = None
        self.assertEqual(self.observe()["project"], {"name": "WED", "unique_id": None, "matched_by": "name"})

    def test_a_resolve_version_without_get_unique_id_is_matched_by_name(self) -> None:
        self.hide = frozenset({"GetUniqueId"})
        self.assertEqual(self.observe()["project"], {"name": "WED", "unique_id": None, "matched_by": "name"})

    def test_not_inspected_has_one_reason_for_each_case(self) -> None:
        self.host.running = False
        report = self.observe()
        self.assertEqual((report["result"], report["reason"]), ("not_inspected", "resolve_not_running"))
        self.host.running, self.host.project_open = True, False
        report = self.observe()
        self.assertEqual((report["result"], report["reason"]), ("not_inspected", "no_project_open"))

        def unavailable() -> Any:
            raise RuntimeError("DaVinciResolveScript cannot be imported")
        self.host.project_open = True
        report = self.observe(connect=unavailable)
        self.assertEqual((report["result"], report["reason"], report["timelines"], report["project"]), ("not_inspected", "scripting_unavailable", [], None))

    def test_no_connection_is_resolve_not_running_only_when_the_process_is_not_running(self) -> None:
        self.host.running = False  # scriptapp answers None
        report = self.observe(running=lambda: True)  # but the Resolve process runs: scripting is off or not Local
        self.assertEqual((report["result"], report["reason"]), ("not_inspected", "scripting_unavailable"))
        answers = [True, False]  # the process ran at the readiness test and quit before the job connected
        report = self.observe(running=lambda: answers.pop(0))
        self.assertEqual((report["result"], report["reason"], answers), ("not_inspected", "resolve_not_running", []))

    def test_none_from_a_call_that_must_answer_is_failed_scripting_not_ready_never_no_stamp(self) -> None:
        self.timeline("SH010", "t6t_aaa")
        for call in ("GetMarkers", "GetProjectManager", "GetTimelineCount", "GetTimelineByIndex", "GetName", "GetVersionString"):
            with self.subTest(call=call):
                self.none_for = frozenset({call})
                report = self.observe()
                self.assertEqual((report["result"], report["reason"], report["timelines"]), ("failed", "scripting_not_ready", []))

    def test_a_marker_read_two_ways_that_disagrees_is_failed_not_guessed(self) -> None:
        self.timeline("SH010", "t6t_aaa")
        self.answers = {"GetMarkerCustomData": "t6t_other"}
        report = self.observe()
        self.assertEqual((report["result"], report["timelines"]), ("failed", []))
        self.assertIn("t6t_aaa", report["reason"])

    def test_it_makes_read_calls_only_and_changes_nothing(self) -> None:
        self.timeline("SH010", "t6t_aaa")
        self.timeline("SH020")
        before = ({n: dict(t.markers) for n in ("MAIN", "SH010", "SH020") for t in [self.host._timeline_named(n)]}, self.host.current_name(),
                  self.host.epoch, self.host.saves, self.host.clip_names())
        self.observe()
        after = ({n: dict(t.markers) for n in ("MAIN", "SH010", "SH020") for t in [self.host._timeline_named(n)]}, self.host.current_name(),
                 self.host.epoch, self.host.saves, self.host.clip_names())
        self.assertEqual(before, after)
        self.assertFalse([c for c in self.calls if c.startswith("FORBIDDEN")])
        self.assertTrue(set(self.calls) <= READS)

    def test_the_guard_fails_on_a_write_load_switch_save_import_export_archive_or_render(self) -> None:
        resolve = self.connect()
        manager = resolve.GetProjectManager()
        project = manager.GetCurrentProject()
        timeline = project.GetTimelineByIndex(1)
        for target, name in ((timeline, "AddMarker"), (timeline, "UpdateMarkerCustomData"), (timeline, "DeleteMarkerAtFrame"), (project, "SetCurrentTimeline"),
                             (manager, "LoadProject"), (manager, "SaveProject"), (manager, "ImportProject"), (manager, "ExportProject"),
                             (manager, "ArchiveProject"), (project, "StartRendering"), (project, "SaveAs")):
            with self.subTest(call=name), self.assertRaises(AssertionError):
                getattr(target, name)("x")

    def test_a_serial_that_cannot_be_read_fails_the_job(self) -> None:
        def broken() -> str:
            raise OSError("no ioreg")
        self.api.queue("resolve.observe", {"host": "edit-a"})
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as tmp:
            agent = Agent(self.api, [ResolveAdapter(self.connect, now=NOW, serial=broken)], AgentHome(Path(tmp)), runner=run_inline, version="0.0.0")
            self.assertEqual(agent.run_once(), "failed")
        self.assertIn("serial", self.api.failures[1][0])

    def test_the_adapter_runs_the_kind_only_when_ready(self) -> None:
        self.host.project_open = False
        self.api.queue("resolve.observe", {"host": "edit-a"})
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as tmp:
            agent = Agent(self.api, [ResolveAdapter(self.connect, now=NOW, serial=lambda: SERIAL)], AgentHome(Path(tmp)), runner=run_inline, version="0.0.0")
            self.assertIsNone(agent.run_once())
        self.assertEqual(self.api.reports, {})
        self.assertIn("resolve.observe", ResolveAdapter(self.connect).kinds)
