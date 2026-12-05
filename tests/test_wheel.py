"""The wheel helper (spec #889, #891): every test runs against the fake Resolve; none needs Resolve installed."""
from __future__ import annotations

import json
import socket
import stat
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any

from t6.agent.fake_resolve import FakeResolve
from t6.wheel.commands import COMPOSITE_MODES, run_command
from t6.wheel.server import Helper

NORMAL, DIFFERENCE = COMPOSITE_MODES["normal"], COMPOSITE_MODES["difference"]


class Fixture(unittest.TestCase):
    def setUp(self) -> None:
        self.host = FakeResolve()
        self.host.version = "21.1.1.0005"
        self.host.add_source_clip("A001.mxf", frames=500)
        self.pool: Any = self.host.connect().GetProjectManager().GetCurrentProject().GetMediaPool()  # type: ignore[union-attr]
        self.clip = next(c for c in self.pool.GetRootFolder().GetClipList() if c.GetName() == "A001.mxf")
        self.addCleanup(setattr, self.host, "unblocked", True)

    def place(self, track: int, count: int = 1) -> list[Any]:
        return [self.pool.AppendToTimeline([{"mediaPoolItem": self.clip, "trackIndex": track, "startFrame": 0, "endFrame": 50}])[0]
                for _ in range(count)]

    def modes(self, *items: Any) -> list[int]:
        return [i._d.composite for i in items]

    def run_command(self, mode: str = "difference", **kwargs: Any) -> dict[str, Any]:
        return run_command({"action": "composite.set", "mode": mode}, self.host.scriptapp, lambda: self.host.process_running, **kwargs)


class TargetClipTests(Fixture):
    def test_selected_video_clips_are_set_and_other_items_are_skipped_and_counted(self) -> None:
        a, b = self.place(1, 2)
        c = self.place(2)[0]
        audio = self.host.add_audio_item(0, 50)
        self.host.select(a, b, audio)
        answer = self.run_command()
        self.assertEqual((answer["ok"], answer["applied"], answer["skipped"], answer["error"]), (True, 2, 1, None))
        self.assertEqual(self.modes(a, b, c), [DIFFERENCE, DIFFERENCE, NORMAL])

    def test_nothing_selected_sets_the_top_video_clip_under_the_playhead(self) -> None:
        low, = self.place(1)
        top, = self.place(2)
        self.host.set_playhead(10)
        answer = self.run_command()
        self.assertEqual((answer["applied"], answer["skipped"]), (1, 0))
        self.assertEqual(self.modes(low, top), [NORMAL, DIFFERENCE])

    def test_audio_only_selection_falls_back_to_the_playhead_clip(self) -> None:
        clip, = self.place(1)
        self.host.select(self.host.add_audio_item(0, 50))
        answer = self.run_command()
        self.assertEqual((answer["applied"], answer["skipped"]), (1, 1))
        self.assertEqual(self.modes(clip), [DIFFERENCE])

    def test_normal_restores_normal(self) -> None:
        clip, = self.place(1)
        self.run_command("difference")
        self.run_command("normal")
        self.assertEqual(self.modes(clip), [NORMAL])

    def test_each_command_closes_to_one_connection(self) -> None:
        self.place(1)
        before = self.host._connections
        self.run_command()
        self.assertEqual(self.host._connections - before, 1)


class ErrorCodeTests(Fixture):
    def test_resolve_not_running(self) -> None:
        self.host.running = False
        self.assertEqual(self.run_command()["error"], "resolve_not_running")

    def test_scripting_unavailable_when_the_process_runs_but_does_not_answer(self) -> None:
        self.host.scripting_off = True
        self.assertEqual(self.run_command()["error"], "scripting_unavailable")

    def test_scripting_unavailable_when_the_module_cannot_load(self) -> None:
        self.host.scripting_broken = True
        self.assertEqual(self.run_command()["error"], "scripting_unavailable")

    def test_resolve_too_old(self) -> None:
        self.host.version = "21.0.3.0001"
        self.place(1)
        self.assertEqual(self.run_command()["error"], "resolve_too_old")

    def test_no_timeline(self) -> None:
        self.host.project.current = None
        self.assertEqual(self.run_command()["error"], "no_timeline")

    def test_no_project_is_no_timeline(self) -> None:
        self.host.project_open = False
        self.assertEqual(self.run_command()["error"], "no_timeline")

    def test_no_clip(self) -> None:
        self.assertEqual(self.run_command()["error"], "no_clip")

    def test_busy_resolve_is_tried_once_more(self) -> None:
        clip, = self.place(1)
        self.host.busy_connections = 1
        answer = self.run_command(limit=0.05)
        self.assertEqual((answer["ok"], answer["applied"]), (True, 1))
        self.assertEqual(self.modes(clip), [DIFFERENCE])

    def test_busy_twice_is_resolve_busy(self) -> None:
        clip, = self.place(1)
        self.host.busy_connections = 2
        answer = self.run_command(limit=0.05)
        self.assertEqual(answer["error"], "resolve_busy")
        self.assertEqual(self.modes(clip), [NORMAL])

    def test_a_bad_request_is_refused(self) -> None:
        for request in ({"action": "nope"}, {"action": "composite.set", "mode": "multiply"}, ["x"], None):
            self.assertEqual(run_command(request, self.host.scriptapp, lambda: True)["error"], "bad_request")


class SocketTests(Fixture):
    def setUp(self) -> None:
        super().setUp()
        self.tmp = Path(tempfile.mkdtemp(prefix="t6w"))
        self.log = self.tmp / "logs" / "wheel.log"
        self.helper = Helper(self.tmp / "wheel", self.log, self.host.scriptapp, lambda: self.host.process_running, 0.05)
        threading.Thread(target=self.helper.serve_forever, daemon=True).start()
        self.addCleanup(self.stop)

    def stop(self) -> None:
        self.helper.shutdown()
        self.helper.server_close()

    def ask(self, line: bytes) -> dict[str, Any]:
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(5)
            client.connect(str(self.helper.path))
            client.sendall(line)
            return json.loads(client.makefile("rb").readline())  # type: ignore[no-any-return]

    def test_only_the_owner_can_connect(self) -> None:
        self.assertEqual(stat.S_IMODE(self.helper.path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.helper.path.parent.stat().st_mode), 0o700)

    def test_a_request_gets_one_answer_line(self) -> None:
        clip, = self.place(1)
        answer = self.ask(b'{"action": "composite.set", "mode": "difference"}\n')
        self.assertEqual((answer["ok"], answer["applied"], answer["error"]), (True, 1, None))
        self.assertEqual(self.modes(clip), [DIFFERENCE])

    def test_the_helper_keeps_serving_after_every_error(self) -> None:
        clip, = self.place(1)
        request = b'{"action": "composite.set", "mode": "difference"}\n'
        self.host.running = False
        self.assertEqual(self.ask(request)["error"], "resolve_not_running")
        self.assertEqual(self.ask(b"not json\n")["error"], "bad_request")
        self.host.running = True
        self.host.busy_connections = 2
        self.assertEqual(self.ask(request)["error"], "resolve_busy")
        self.assertEqual(self.ask(request)["applied"], 1)
        self.assertEqual(self.modes(clip), [DIFFERENCE])

    def test_one_log_line_per_command(self) -> None:
        self.place(1)
        self.ask(b'{"action": "composite.set", "mode": "difference"}\n')
        self.host.running = False
        self.ask(b'{"action": "composite.set", "mode": "normal"}\n')
        lines = self.log.read_text().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertIn("composite.set mode=difference applied=1 skipped=0 result=ok", lines[0])
        self.assertIn("composite.set mode=normal applied=0 skipped=0 result=resolve_not_running", lines[1])


if __name__ == "__main__":
    unittest.main()
