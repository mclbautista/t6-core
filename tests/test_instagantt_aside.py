from __future__ import annotations

import json
import subprocess
import unittest
from unittest import mock
from typing import Any

from t6.instagantt import aside
from t6.instagantt.aside import AsideBrowser
from t6.instagantt.browser import BrowserUnavailable

PID = "gS7oSXLixstHMZZNmHTv"


class Runner:
    """Stands in for `aside repl`: returns one scripted stdout per call."""

    def __init__(self, *outputs: str) -> None:
        self.outputs = list(outputs)
        self.codes: list[str] = []

    def __call__(self, code: str) -> str:
        self.codes.append(code)
        return self.outputs.pop(0)


def result(payload: dict[str, Any]) -> str:
    return "Aside CLI update available\n" + "RESULT " + json.dumps(payload) + "\n\x1b[33mAside CLI 9.9 is available\x1b[0m\n"


class AsideBrowserTests(unittest.TestCase):
    def test_page_state_is_parsed_from_the_result_line(self) -> None:
        run = Runner(
            result(
                {
                    "authenticated": True, "account": "qa@example.test", "workbook": "W", "project_id": PID,
                    "view": "gantt", "editor_open": False, "rows_expected": 69,
                }
            )
        )
        state = AsideBrowser(PID, rows_expected=69, run=run).page_state()
        self.assertEqual((state.account, state.project_id, state.rows_expected), ("qa@example.test", PID, 69))
        self.assertIn(PID, run.codes[0])

    def test_rows_and_scroll(self) -> None:
        row = {
            "task_id": "abc", "title": "T", "start_text": "27/Oct/26", "due_text": "", "row_number": 2,
            "parent_id": None, "predecessor_rows": [1],
        }
        run = Runner(result({"rows": [row]}), result({"moved": False}), result({}))
        browser = AsideBrowser(PID, run=run)
        rows = browser.read_rows()
        self.assertEqual((rows[0].task_id, rows[0].predecessor_rows, rows[0].due_text), ("abc", (1,), ""))
        self.assertFalse(browser.scroll_next())
        browser.scroll_to_top()

    def test_at_end_is_a_read(self) -> None:
        run = Runner(result({"at_end": True}), result({"at_end": False}))
        browser = AsideBrowser(PID, run=run)
        self.assertTrue(browser.at_end())
        self.assertFalse(browser.at_end())

    def test_no_tab_is_unavailable(self) -> None:
        with self.assertRaises(BrowserUnavailable):
            AsideBrowser(PID, run=Runner(result({"error": "no_instagantt_tab"}))).page_state()

    def test_missing_or_garbled_result_is_unavailable(self) -> None:
        for out in ("", "RESULT {not json", "RESULT [1]"):
            with self.assertRaises(BrowserUnavailable, msg=out):
                AsideBrowser(PID, run=Runner(out)).scroll_to_top()

    def test_page_step_is_read_only(self) -> None:
        code = aside._repl_code("rows", PID, None)
        for forbidden in (".click(", ".type(", ".fill(", "keyboard", "mouse", "cookie", "localStorage", "fetch(", "openTab", "goto(", "Authorization"):
            self.assertNotIn(forbidden, code)

    def test_run_aside_reports_a_disconnected_profile(self) -> None:
        done = subprocess.CompletedProcess(["aside"], 1, "", 'Aside Browser profile for account u0 is not connected to the daemon.')
        with mock.patch("subprocess.run", return_value=done):
            with self.assertRaises(BrowserUnavailable) as ctx:
                aside.run_aside("console.log(1)")
        self.assertIn("not connected", str(ctx.exception))

    def test_not_connected_in_stdout_of_a_good_run_is_not_a_failure(self) -> None:
        done = subprocess.CompletedProcess(["aside"], 0, 'RESULT {"title": "profile not connected page"}\n', "")
        with mock.patch("subprocess.run", return_value=done):
            self.assertIn("RESULT", aside.run_aside("x"))

    def test_run_aside_timeout_is_unavailable(self) -> None:
        with mock.patch("subprocess.run", side_effect=subprocess.TimeoutExpired("aside", 130)):
            with self.assertRaises(BrowserUnavailable):
                aside.run_aside("x")


if __name__ == "__main__":
    unittest.main()
