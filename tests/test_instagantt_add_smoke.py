"""Addition smoke for the QA project only (#823).

`AddSmokeLogicOnFakeTests` runs the smoke steps against `FakeBrowser` built from the QA task list. It always runs.

`LiveAddSmokeTests` runs the same steps against the real QA project. It WRITES and it CANNOT UNDO: this worker has no
delete, so every live run LEAVES ONE SYNTHETIC QA TASK BEHIND (its title starts with "QA Smoke Add"). Delete it by
hand in Instagantt afterwards, and the next run's row count (`rows_expected`) must be raised by one if you keep it.
It is skipped unless T6_INSTAGANTT_LIVE_ADD_SMOKE=1. Run it by hand on the worker host, with the Aside Browser profile
connected and the QA project open and signed in:

    T6_INSTAGANTT_LIVE_ADD_SMOKE=1 \\
    T6_INSTAGANTT_ASIDE_PROFILE=<aside browser profile id> \\
    T6_INSTAGANTT_QA_WORKBOOK='Instagantt Sync Sandbox' python -m unittest tests.test_instagantt_add_smoke

The project ID is fixed to the QA project from #812 (`gS7oSXLixstHMZZNmHTv`); the worker is built with that one
project on its writer allowlist. Status: PENDING. Not yet run live: the Aside Browser profile was not connected, and the
create control, the new row's DOM and the date picker in `t6.integrations.instagantt.aside` are unverified.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from t6.integrations.instagantt.aside import AsideBrowser
from t6.integrations.instagantt.browser import ScheduleBrowser
from t6.integrations.instagantt.checkpoint import CheckpointStore
from t6.integrations.instagantt.live import ApplyResult, DatePair, TargetScope
from t6.integrations.instagantt.testing import FakeBrowser
from t6.integrations.instagantt.testing_plans import addition, describe_results, make_plan
from t6.integrations.instagantt.worker import BrowserScheduleWorker

EXPECTED = json.loads((Path(__file__).parent / "fixtures" / "instagantt" / "qa_project_tasks.json").read_text())
QA_PROJECT_ID = EXPECTED["project"]
APPROVAL = "approval-smoke"
TITLE_PREFIX = "QA Smoke Add"
DATES = ("2027-02-01", "2027-02-02")
OPERATION_ID = "add-5a0e5a0e5a0e5a0e"


class _Approved:
    def is_valid(self, approval_ref: str, plan: object) -> bool:
        return approval_ref == APPROVAL


def run_add_smoke(browser: ScheduleBrowser, scope: TargetScope, store_dir: Path, *, stamp: str) -> ApplyResult:
    """Create one QA task, check it was read back with exactly the planned title and dates and that nothing else
    changed. Returns the ApplyResult. The task is NOT removed: there is no delete in scope. Every failure message lists
    the status, reason and watched effects of the outcome."""
    if scope.project_id != QA_PROJECT_ID:
        raise ValueError("the addition smoke is fixed to the QA project")
    worker = BrowserScheduleWorker(
        browser, approvals=_Approved(), store=CheckpointStore(store_dir), writable_projects={QA_PROJECT_ID}
    )
    title = f"{TITLE_PREFIX} {stamp}"
    before = {t.task_id: (t.title, t.start, t.due) for t in worker.read(scope).tasks}
    result = worker.apply(make_plan(scope, [], additions=[addition(title, DATES, operation_id=OPERATION_ID)]), APPROVAL)
    (outcome,) = result.outcomes
    detail = describe_results([result])
    assert outcome.status == "verified", detail
    assert outcome.accepted == DatePair(start=DATES[0], due=DATES[1]), detail
    after = {t.task_id: (t.title, t.start, t.due) for t in worker.read(scope).tasks}
    read_back = outcome.target_id is not None and after[outcome.target_id] == (title, *DATES)
    assert read_back, f"the new task was not read back; {detail}"
    assert {k: v for k, v in after.items() if k != outcome.target_id} == before, f"an unrelated task changed; {detail}"
    return result


class AddSmokeLogicOnFakeTests(unittest.TestCase):
    def test_the_smoke_creates_one_task_and_changes_nothing_else(self) -> None:
        scope = TargetScope(account="qa@example.test", workbook="Sandbox", project_id=QA_PROJECT_ID)
        fake = FakeBrowser(scope)
        for t in EXPECTED["tasks"]:
            fake.add_task(t["task_id"], t["title"], t["start"], t["due"])
        before = fake.snapshot()
        with tempfile.TemporaryDirectory() as tmp:
            result = run_add_smoke(fake, scope, Path(tmp), stamp="test")
        (created,) = fake.creates
        self.assertEqual(created[0], OPERATION_ID)
        self.assertEqual({k: v for k, v in fake.snapshot().items() if k != created[1]}, before)
        self.assertTrue((result.outcomes[0].target_id or "").startswith("new-"))

    def test_a_failed_step_names_status_reason_and_watched_effects(self) -> None:
        scope = TargetScope(account="qa@example.test", workbook="Sandbox", project_id=QA_PROJECT_ID)
        fake = FakeBrowser(scope).never_in_sync()
        for t in EXPECTED["tasks"]:
            fake.add_task(t["task_id"], t["title"], t["start"], t["due"])
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(AssertionError) as ctx:
            run_add_smoke(fake, scope, Path(tmp), stamp="test")
        self.assertIn("status=blocked reason=not_in_sync watched_effects=[]", str(ctx.exception))

    def test_the_smoke_refuses_another_project(self) -> None:
        other = TargetScope(account="qa@example.test", workbook="Sandbox", project_id="otherproject0000000")
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(ValueError):
            run_add_smoke(FakeBrowser(other), other, Path(tmp), stamp="test")


@unittest.skipUnless(
    os.environ.get("T6_INSTAGANTT_LIVE_ADD_SMOKE") == "1",
    "set T6_INSTAGANTT_LIVE_ADD_SMOKE=1 to CREATE a task in the QA project (it cannot be removed by the worker)",
)
class LiveAddSmokeTests(unittest.TestCase):
    """WRITES to the QA project and leaves one synthetic task titled "QA Smoke Add <timestamp>" behind."""

    def test_one_addition_is_created_and_read_back(self) -> None:
        scope = TargetScope(
            account="aside-profile",  # a caller label; the Aside driver checks no account
            workbook=os.environ.get("T6_INSTAGANTT_QA_WORKBOOK", "Instagantt Sync Sandbox"),
            project_id=QA_PROJECT_ID,
        )
        browser = AsideBrowser(QA_PROJECT_ID, profile=os.environ.get("T6_INSTAGANTT_ASIDE_PROFILE"))
        stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with tempfile.TemporaryDirectory() as tmp:
            result = run_add_smoke(browser, scope, Path(tmp), stamp=stamp)
        print(f"{stamp} live addition smoke: {result.outcomes[0].status}; one QA task left behind")  # no credentials


if __name__ == "__main__":
    unittest.main()
