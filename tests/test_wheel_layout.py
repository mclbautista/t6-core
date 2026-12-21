"""The wheel layout file and `layout.get` (spec #889, #893)."""
from __future__ import annotations

import json
import socket
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any

from t6.apps.agent.fake_resolve import FakeResolve
from t6.apps.wheel.layout import layout_answer
from t6.apps.wheel.server import Helper

SHIPPED = Path(__file__).parent.parent / "src" / "t6" / "apps" / "wheel" / "wheel.yaml"
GOOD = "hotkey: option+shift+w\nwheel:\n  - label: Up\n    action: undo.last\n"


def slices(count: int) -> str:
    return "hotkey: option+shift+w\nwheel:\n" + "".join(f"  - label: S{n}\n    action: undo.last\n" for n in range(count))


class LayoutTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="t6l"))
        self.personal, self.default = self.tmp / "personal.yaml", self.tmp / "default.yaml"

    def get(self) -> dict[str, Any]:
        return layout_answer([self.personal, self.default])

    def test_the_shipped_default_passes_validation(self) -> None:
        answer = layout_answer([SHIPPED])
        self.assertTrue(answer["ok"], answer)
        layout = answer["layout"]
        self.assertEqual(layout["hotkey"], "option+shift+w")
        self.assertEqual([(s["label"], s["action"], s.get("mode")) for s in layout["wheel"]],
                         [("Normal", "composite.set", "normal"), ("Difference", "composite.set", "difference"),
                          ("Undo last", "undo.last", None)])

    def test_the_personal_file_wins_over_the_default(self) -> None:
        self.default.write_text(GOOD)
        self.personal.write_text(GOOD.replace("Up", "Mine"))
        answer = self.get()
        self.assertEqual((answer["file"], answer["layout"]["wheel"][0]["label"]), (str(self.personal), "Mine"))
        self.personal.unlink()
        self.assertEqual(self.get()["file"], str(self.default))

    def test_neither_file_is_an_error(self) -> None:
        answer = self.get()
        self.assertEqual((answer["ok"], answer["error"]), (False, "layout_missing"))
        self.assertIn(str(self.personal), answer["message"])

    def test_an_edit_shows_on_the_next_read(self) -> None:
        self.default.write_text(GOOD)
        self.assertEqual(self.get()["layout"]["wheel"][0]["label"], "Up")
        self.default.write_text(GOOD.replace("Up", "Down"))
        self.assertEqual(self.get()["layout"]["wheel"][0]["label"], "Down")

    def test_a_ring_of_eight_is_accepted_and_nine_is_rejected_with_file_and_line(self) -> None:
        self.default.write_text(slices(8))
        self.assertTrue(self.get()["ok"])
        self.default.write_text(slices(9))
        answer = self.get()
        self.assertEqual((answer["ok"], answer["error"]), (False, "layout_invalid"))
        self.assertIn(f"{self.default}:3:", answer["message"])
        self.assertIn("9 slices", answer["message"])

    def test_a_nine_slice_sub_wheel_is_rejected_at_its_line(self) -> None:
        inner = "".join(f"      - label: S{n}\n        action: undo.last\n" for n in range(9))
        self.default.write_text("hotkey: x\nwheel:\n  - label: More\n    wheel:\n" + inner)
        self.assertIn(f"{self.default}:5:", self.get()["message"])

    def test_an_unknown_action_is_rejected_with_file_and_line(self) -> None:
        self.default.write_text(GOOD + "  - label: Bad\n    action: rm.all\n")
        answer = self.get()
        self.assertEqual(answer["error"], "layout_invalid")
        self.assertIn(f"{self.default}:6:", answer["message"])
        self.assertIn("rm.all", answer["message"])

    def test_a_sub_wheel_is_parsed(self) -> None:
        self.default.write_text("hotkey: x\nwheel:\n  - label: More\n    wheel:\n      - label: Deep\n        action: composite.set\n        mode: normal\n")
        self.assertEqual(self.get()["layout"]["wheel"][0]["wheel"], [{"label": "Deep", "action": "composite.set", "mode": "normal"}])

    def test_bad_layouts_are_rejected_with_file_and_line(self) -> None:
        cases = {
            "empty": "",
            "yaml syntax": "hotkey: [\nwheel:",
            "no hotkey": "wheel:\n  - label: A\n    action: undo.last\n",
            "no wheel": "hotkey: x\n",
            "empty ring": "hotkey: x\nwheel: []\n",
            "no label": "hotkey: x\nwheel:\n  - action: undo.last\n",
            "action and wheel": "hotkey: x\nwheel:\n  - label: A\n    action: undo.last\n    wheel:\n      - label: B\n        action: undo.last\n",
            "neither": "hotkey: x\nwheel:\n  - label: A\n",
            "missing argument": "hotkey: x\nwheel:\n  - label: A\n    action: composite.set\n",
            "bad argument": "hotkey: x\nwheel:\n  - label: A\n    action: composite.set\n    mode: multiply\n",
            "extra argument": "hotkey: x\nwheel:\n  - label: A\n    action: undo.last\n    mode: normal\n",
            "unknown key": GOOD + "colour: red\n",
        }
        for name, text in cases.items():
            with self.subTest(name):
                self.default.write_text(text)
                answer = self.get()
                self.assertEqual(answer["error"], "layout_invalid")
                self.assertRegex(answer["message"], rf"^{self.default}(:\d+|: the file is empty)")


class SocketLayoutTests(unittest.TestCase):
    def test_layout_get_over_the_socket_reads_afresh_each_time(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="t6w"))
        layout = tmp / "wheel.yaml"
        host = FakeResolve()
        helper = Helper(tmp / "wheel", tmp / "log" / "wheel.log", host.scriptapp, lambda: True, 0.05, layout_files=[layout])
        threading.Thread(target=helper.serve_forever, daemon=True).start()
        self.addCleanup(helper.server_close)
        self.addCleanup(helper.shutdown)

        def ask() -> dict[str, Any]:
            with socket.socket(socket.AF_UNIX) as client:
                client.settimeout(5)
                client.connect(str(helper.path))
                client.sendall(b'{"action": "layout.get"}\n')
                return json.loads(client.makefile("rb").readline())  # type: ignore[no-any-return]

        self.assertEqual(ask()["error"], "layout_missing")
        layout.write_text(GOOD)
        self.assertEqual(ask()["layout"]["wheel"][0]["label"], "Up")
        layout.write_text(slices(9))
        self.assertEqual(ask()["error"], "layout_invalid")
        self.assertEqual(len((tmp / "log" / "wheel.log").read_text().splitlines()), 3)


if __name__ == "__main__":
    unittest.main()
