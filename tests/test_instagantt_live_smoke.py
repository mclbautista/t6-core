"""Live smoke test against the QA project only. Skipped unless T6_INSTAGANTT_LIVE_SMOKE=1.

Run by the worker host with the Aside Browser profile connected and the QA project open and signed in:

    T6_INSTAGANTT_LIVE_SMOKE=1 \\
    T6_INSTAGANTT_ASIDE_PROFILE=<aside browser profile id> \\
    T6_INSTAGANTT_QA_WORKBOOK='Instagantt Sync Sandbox' python -m unittest tests.test_instagantt_live_smoke

The Instagantt page does not show the signed-in account, so no account is checked: identity is the Aside profile
above; the workbook and the project ID are checked on the page (see `t6.integrations.instagantt.aside`).
It reads only. The project ID is fixed to the QA project from #812; no other project can be targeted.
"""

from __future__ import annotations

import json
import os
import unittest
from pathlib import Path

from t6.integrations.instagantt.aside import AsideBrowser
from t6.integrations.instagantt.live import TargetScope
from t6.integrations.instagantt.live_read import read_snapshot

EXPECTED = json.loads((Path(__file__).parent / "fixtures" / "instagantt" / "qa_project_tasks.json").read_text())
QA_PROJECT_ID = EXPECTED["project"]


class _RecordingBrowser(AsideBrowser):
    """Records what the page said about the end of the grid, so the test can assert the scroll reached it."""

    ended: list[bool]

    def at_end(self) -> bool:
        result = super().at_end()
        self.__dict__.setdefault("ended", []).append(result)
        return result


@unittest.skipUnless(os.environ.get("T6_INSTAGANTT_LIVE_SMOKE") == "1", "set T6_INSTAGANTT_LIVE_SMOKE=1 to run against the QA project")
class LiveSmokeTests(unittest.TestCase):
    def test_complete_snapshot_matches_the_synthetic_task_list(self) -> None:
        scope = TargetScope(
            account="aside-profile",  # a caller label; the Aside driver checks no account
            workbook=os.environ.get("T6_INSTAGANTT_QA_WORKBOOK", "Instagantt Sync Sandbox"),
            project_id=QA_PROJECT_ID,
        )
        browser = _RecordingBrowser(QA_PROJECT_ID, profile=os.environ.get("T6_INSTAGANTT_ASIDE_PROFILE"))
        snap = read_snapshot(browser, scope)
        self.assertEqual(snap.coverage.rows_expected, len(EXPECTED["tasks"]), "the page's own row count source")
        self.assertEqual(browser.ended, [True], "the scroll must reach the end of the grid")
        self.assertTrue(snap.usable_for_apply)
        live = {t.task_id: t for t in snap.tasks}
        self.assertEqual(set(live), {t["task_id"] for t in EXPECTED["tasks"]})
        self.assertEqual(len(snap.tasks), len(EXPECTED["tasks"]))
        for want in EXPECTED["tasks"]:
            got = live[want["task_id"]]
            self.assertEqual(got.title, want["title"])
            if want["task_id"] in EXPECTED["unscheduled"]:
                self.assertTrue(got.unscheduled)
            elif want["start"] is not None:
                self.assertEqual((got.start, got.due), (want["start"], want["due"]), want["title"])


if __name__ == "__main__":
    unittest.main()
