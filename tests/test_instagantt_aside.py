from __future__ import annotations

import json
import subprocess
import unittest
from unittest import mock
from typing import Any

from t6.integrations.instagantt import aside
from t6.integrations.instagantt.aside import AsideBrowser
from t6.integrations.instagantt.browser import BrowserUnavailable, WriteNotPossible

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
                    "authenticated": True, "workbook": "W", "project_id": PID,
                    "view": "gantt", "editor_open": False, "rows_expected": 69,
                }
            )
        )
        state = AsideBrowser(PID, run=run).page_state()
        self.assertEqual((state.workbook, state.project_id, state.rows_expected), ("W", PID, 69))
        self.assertIn(PID, run.codes[0])

    def test_the_driver_has_no_account(self) -> None:
        # live 2026-12-01: the page shows no account; identity is the Aside profile plus the workbook and project on the page
        with self.assertRaises(TypeError):
            AsideBrowser(PID, account="x")  # type: ignore[call-arg]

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
        code = aside._repl_code("rows", PID)
        for forbidden in (".click(", ".type(", ".fill(", "keyboard", "mouse", "cookie", "localStorage", "fetch(", "openTab", "goto(", "Authorization"):
            self.assertNotIn(forbidden, code)

    def test_the_profile_goes_on_every_aside_call(self) -> None:
        uuid = "8d4dbaee-e9c6-403d-b666-e2a807839bfd"
        self.assertEqual(aside.aside_argv("code", uuid), ["aside", "repl", "--profile", uuid, "code"])
        self.assertEqual(aside.aside_argv("code", None), ["aside", "repl", "code"])
        done = subprocess.CompletedProcess(["aside"], 0, 'RESULT {"moved": false}\n', "")
        with mock.patch("subprocess.run", return_value=done) as run:
            browser = AsideBrowser(PID, profile=uuid)
            browser.scroll_next()
            browser.reload()  # a different step type: write-side helper
            browser.sync_state()
        self.assertEqual(run.call_count, 3)
        for call in run.call_args_list:
            argv = call.args[0]
            self.assertEqual(argv[:4], ["aside", "repl", "--profile", uuid])
            self.assertEqual(len(argv), 5)  # the code is the one remaining argument

    def test_no_profile_means_the_default_aside_profile(self) -> None:
        done = subprocess.CompletedProcess(["aside"], 0, 'RESULT {"moved": true}\n', "")
        with mock.patch("subprocess.run", return_value=done) as run:
            AsideBrowser(PID).scroll_next()
        self.assertNotIn("--profile", run.call_args.args[0])

    def test_the_read_selectors_name_task_rows_only(self) -> None:
        # live 2026-12-01: `li[data-id]` alone is 150 elements (sidebar projects, 73 task-list rows, 73 chart bars)
        row = aside.SELECTORS["row"]
        self.assertTrue(row.startswith("ul.tasks-list > li[data-id]"))
        self.assertIn(":not(.priority_heading)", row)  # section rows
        self.assertIn(":not(.new-task-handler)", row)  # "Add task" rows
        self.assertEqual(aside.SELECTORS["title"], '[data-attribute="name"] .inner-text')
        self.assertEqual(aside.SELECTORS["predecessors"], '[data-attribute="dependent_of"]')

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


ROW = {"task_id": "abc", "title": "T", "start_text": "27/Oct/26", "due_text": "28/Oct/26", "row_number": 1, "parent_id": None, "predecessor_rows": []}


class AsidePlacementTests(unittest.TestCase):
    def test_only_the_end_of_the_project_is_supported_and_asking_touches_no_page(self) -> None:
        run = Runner()
        browser = AsideBrowser(PID, run=run)
        self.assertTrue(browser.supports_placement(None))
        self.assertFalse(browser.supports_placement("tsk-1"))
        self.assertEqual(run.codes, [])


class AsideWriteTests(unittest.TestCase):
    """The write steps, with `aside repl` stubbed. Nothing here touches a browser."""

    def test_choose_start_reveals_the_row_then_writes_by_task_id(self) -> None:
        run = Runner(result({}), result({"rows": [ROW]}), result({}))  # scroll to top, read the window, write
        aside_browser = AsideBrowser(PID, run=run)
        aside_browser.choose_start("abc", "2026-12-04")
        write = run.codes[-1]
        self.assertIn(aside._WRITE_STEP, write)
        self.assertIn('"taskId": "abc"', write)
        self.assertIn('"value": "2026-12-04"', write)
        self.assertNotIn("abc", aside._WRITE_STEP)

    def test_the_page_own_draft_due_is_not_a_teammate_edit(self) -> None:
        # live 2026-12-01 (diagnostic on a one-day task): with the Due picker open the Start cell still shows the SAVED
        # Start, and the editing Due cell shows the picker's selection, which the page set to our draft Start.
        saved = {**ROW, "start_text": "07/Dec/26", "due_text": "07/Dec/26"}
        due_picker = {"open": True, "task_id": "abc", "field": "due"}
        run = Runner(
            result({}), result({"rows": [saved]}), result({}),  # reveal, write
            result({**due_picker, "start_text": "07/Dec/26", "due_text": "08/12/2026"}),  # the page's own adjustment
            result({**due_picker, "start_text": "09/Dec/26", "due_text": "08/12/2026"}),  # a teammate moved the Start
            result({**due_picker, "start_text": "07/Dec/26", "due_text": "15/12/2026"}),  # a Due that is neither
        )
        browser = AsideBrowser(PID, run=run)
        browser.choose_start("abc", "2026-12-08")
        own = browser.picker_state()
        self.assertEqual((own.committed_start, own.committed_due), ("2026-12-07", "2026-12-07"))  # the saved pair
        self.assertEqual(browser.picker_state().committed_start, "2026-12-09")  # a changed Start is reported as it is
        self.assertEqual(browser.picker_state().committed_due, "2026-12-15")  # an unexplained Due is reported as it is

    def test_a_multi_day_task_keeps_its_saved_due_under_the_picker(self) -> None:
        saved = {**ROW, "start_text": "08/Dec/26", "due_text": "12/Dec/26"}
        run = Runner(
            result({}), result({"rows": [saved]}), result({}),
            result({"open": True, "task_id": "abc", "field": "due", "start_text": "08/Dec/26", "due_text": "12/12/2026"}),
        )
        browser = AsideBrowser(PID, run=run)
        browser.choose_start("abc", "2026-12-09")
        state = browser.picker_state()
        self.assertEqual((state.committed_start, state.committed_due), ("2026-12-08", "2026-12-12"))

    def test_a_row_that_is_not_in_the_grid_is_not_written(self) -> None:
        run = Runner(result({}), result({"rows": [ROW]}), result({"moved": False}))
        with self.assertRaises(WriteNotPossible):
            AsideBrowser(PID, run=run).choose_start("missing", "2026-12-04")
        self.assertTrue(all(aside._WRITE_STEP not in c for c in run.codes))

    def test_ids_and_dates_are_data_not_code(self) -> None:
        nasty = 'a"); fetch("https://evil.test'
        code = aside._write_code("choose_start", PID, nasty, "2026-12-04")
        self.assertIn(json.dumps(nasty), code)  # JSON-escaped inside the config object
        self.assertNotIn(f"({nasty}", code)
        self.assertEqual(code.count(aside._WRITE_STEP), 1)

    def test_the_write_step_checks_the_page_is_the_configured_project(self) -> None:
        code = aside._write_code("choose_start", PID, "abc", "2026-12-04")
        self.assertIn(f'"projectId": "{PID}"', code)
        self.assertIn('items[0].getAttribute("data-id") !== CFG.projectId', aside._WRITE_STEP)
        self.assertLess(aside._WRITE_STEP.index("CFG.projectId"), aside._WRITE_STEP.index("cell.click()"))
        with self.assertRaises(WriteNotPossible):
            AsideBrowser(PID, run=Runner(result({}), result({"rows": [ROW]}), result({"refused": "wrong_project"}))).choose_start("abc", "2026-12-04")

    def test_the_picker_constants_are_the_live_react_datepicker(self) -> None:
        # live 2026-12-01: popper under <body> (not in the row); owner and endpoint come from the `.editing` cell
        self.assertEqual(aside.PICKER["dialog"], '.react-datepicker[role="dialog"]')
        self.assertEqual(aside.PICKER["editing"], "ul.tasks-list .cell.editing[data-attribute]")
        self.assertEqual(aside.PICKER["title"], ".react-datepicker__current-month")
        self.assertIn("outside-month", aside.PICKER["day_outside"])
        self.assertIn("who.field !== \"start\"", aside._WRITE_STEP)
        self.assertIn("who.field !== \"due\"", aside._WRITE_STEP)
        self.assertNotIn("location.pathname", aside._WRITE_STEP)  # the URL is /r/ and carries no project

    def test_day_matches_are_deduped_to_the_outermost_element(self) -> None:
        self.assertIn("o.contains(el)", aside._WRITE_STEP)

    def test_a_refusal_from_the_page_is_write_not_possible(self) -> None:
        with self.assertRaises(WriteNotPossible) as ctx:
            AsideBrowser(PID, run=Runner(result({"refused": "picker_on_other_row"}))).confirm_due("abc", "2026-12-05")
        self.assertIn("picker_on_other_row", str(ctx.exception))

    def test_no_tab_during_a_write_is_unavailable_not_a_refusal(self) -> None:
        with self.assertRaises(BrowserUnavailable):
            AsideBrowser(PID, run=Runner(result({"error": "no_instagantt_tab"}))).confirm_due("abc", "2026-12-05")

    def test_the_read_steps_hold_no_write(self) -> None:
        for step in (aside._PAGE_STEP, aside._PICKER_READ_STEP):
            for forbidden in (".click(", ".type(", ".fill(", "keyboard", "dispatchEvent", "submit(", "reload"):
                self.assertNotIn(forbidden, step)
        for op in ("state", "rows", "end", "top", "next"):
            self.assertNotIn(aside._WRITE_STEP, aside._repl_code(op, PID))

    def test_the_write_step_only_touches_the_start_cell_and_the_picker(self) -> None:
        step = aside._WRITE_STEP
        self.assertEqual(step.count(".click()"), 3)  # the start cell, the month arrows, the day
        for forbidden in ("checkbox", "fetch(", "cookie", "localStorage", "eval(", "Function(", "XMLHttpRequest"):
            self.assertNotIn(forbidden, step)

    def test_picker_and_sync_reads(self) -> None:
        picker = result({"open": True, "task_id": "abc", "field": "due", "start_text": "27/Oct/26", "due_text": "garbled"})
        browser = AsideBrowser(PID, run=Runner(picker, result({"open": False}), result({"open": True, "task_id": "abc", "field": "other"})))
        state = browser.picker_state()
        self.assertEqual((state.open, state.task_id, state.field, state.committed_start, state.committed_due), (True, "abc", "due", "2026-10-27", None))
        self.assertFalse(browser.picker_state().open)
        self.assertIsNone(browser.picker_state().field)  # an unknown field is never taken to be Due

    def test_sync_state_fails_closed(self) -> None:
        run = Runner(result({"state": "in_sync"}), result({"state": "weird"}), result({"state": None}))
        browser = AsideBrowser(PID, run=run)
        self.assertEqual(browser.sync_state(), "in_sync")
        self.assertIsNone(browser.sync_state())
        self.assertIsNone(browser.sync_state())

    def test_cancel_and_reload_are_fixed_steps(self) -> None:
        run = Runner(result({}), result({}))
        browser = AsideBrowser(PID, run=run)
        browser.cancel_picker()
        browser.reload()
        self.assertIn('keyboard.press("Escape")', run.codes[0])
        self.assertIn("page.reload()", run.codes[1])

    def test_reload_waits_until_the_page_shows_workbook_project_and_rows(self) -> None:
        # live 2026-12-01: right after page.reload() the workbook, the selected project and the row numbers are
        # missing for several seconds; a read in that window is refused (wrong_project / grid_incomplete)
        run = Runner(result({}))
        AsideBrowser(PID, run=run).reload()
        code = run.codes[0]
        for needed in (aside.SELECTORS["workbook"], "project_item", "waitUntilLoaded", "reload_not_settled"):
            self.assertIn(needed, code)
        self.assertLess(code.index("page.reload()"), code.index("waitUntilLoaded"))


if __name__ == "__main__":
    unittest.main()


class AsideCreateTests(unittest.TestCase):
    """The create step, with `aside repl` stubbed. Nothing here touches a browser."""

    DUE_PICKER = {"open": True, "task_id": "new1", "field": "due", "start_text": "01/Apr/26", "due_text": "01/Apr/26"}

    def test_the_title_and_operation_are_data_not_code(self) -> None:
        nasty = 'a"); fetch("https://evil.test'
        code = aside._create_code(PID, "add-0123456789abcdef", nasty)
        self.assertIn(json.dumps(nasty), code)
        self.assertNotIn(f"({nasty}", code)
        self.assertEqual(code.count(aside._CREATE_STEP), 1)
        for constant in (aside._CREATE_STEP,):
            self.assertNotIn("add-0123456789abcdef", constant)
            self.assertNotIn(PID, constant)

    def test_the_create_step_checks_the_project_and_marks_the_operation_before_it_acts(self) -> None:
        step = aside._CREATE_STEP
        self.assertIn('items[0].getAttribute("data-id") !== CFG.projectId', step)
        self.assertLess(step.index("CFG.projectId"), step.index("control.click()"))
        self.assertLess(step.index("operation_already_submitted"), step.index("control.click()"))
        self.assertLess(step.index("done[CFG.operationId] = true"), step.index("control.click()"))

    def test_create_then_dates_through_the_edit_picker_steps(self) -> None:
        run = Runner(
            result({"task_id": "new1"}),  # create step
            result({}), result({"rows": [{**ROW, "task_id": "new1"}]}), result({}),  # reveal row, choose_start
            result(self.DUE_PICKER),  # picker_state: the Due picker is open on the new row
            result({}),  # confirm_due
        )
        AsideBrowser(PID, run=run).create_task("add-0123456789abcdef", "QA Smoke Add", "2026-04-01", "2026-04-02", None)
        self.assertIn(aside._CREATE_STEP, run.codes[0])
        self.assertIn('"title": "QA Smoke Add"', run.codes[0])
        self.assertIn(aside._WRITE_STEP, run.codes[3])
        self.assertIn('"taskId": "new1"', run.codes[3])
        self.assertIn('"value": "2026-04-02"', run.codes[5])

    def test_a_refusal_from_the_page_is_write_not_possible_and_sets_no_dates(self) -> None:
        run = Runner(result({"refused": "create_control_not_found"}))
        with self.assertRaises(WriteNotPossible):
            AsideBrowser(PID, run=run).create_task("add-0123456789abcdef", "T", "2026-04-01", "2026-04-02", None)
        self.assertEqual(len(run.codes), 1)

    def test_a_placement_after_a_task_is_not_supported_yet_and_touches_nothing(self) -> None:
        run = Runner()
        with self.assertRaises(WriteNotPossible):
            AsideBrowser(PID, run=run).create_task("add-0123456789abcdef", "T", "2026-04-01", "2026-04-02", "abc")
        self.assertEqual(run.codes, [])
