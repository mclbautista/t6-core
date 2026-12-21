"""Edit smoke for the QA project only (#822).

`SmokeLogicOnFakeTests` runs the smoke steps against `FakeBrowser` built from the QA task list. It always runs.

`LiveEditSmokeTests` runs the same steps against the real QA project. It WRITES, so it is skipped unless
T6_INSTAGANTT_LIVE_WRITE_SMOKE=1. Run it by hand on the worker host, with the Aside Browser profile connected
and the QA project open and signed in:

    T6_INSTAGANTT_LIVE_WRITE_SMOKE=1 \\
    T6_INSTAGANTT_ASIDE_PROFILE=<aside browser profile id> \\
    T6_INSTAGANTT_QA_WORKBOOK='Instagantt Sync Sandbox' python -m unittest tests.test_instagantt_edit_smoke

The project ID is fixed to the QA project from #812 (`gS7oSXLixstHMZZNmHTv`); the worker is built with that one
project on its writer allowlist and nothing else can be targeted. It edits two QA tasks, one unlinked and one
linked, then restores every task it touched (a linked successor is restored by its own edit, because a cascade
does not undo itself). Status: first live run 2026-12-01 stopped at `uncertain` (`stale_expectation`) on the first edit with
no value changed; the driver was fixed for it and the run has not been repeated. Set T6_INSTAGANTT_ASIDE_PROFILE as in the read smoke.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from t6.integrations.instagantt.aside import AsideBrowser
from t6.integrations.instagantt.browser import ScheduleBrowser
from t6.integrations.instagantt.checkpoint import CheckpointStore
from t6.integrations.instagantt.live import ApplyResult, DatePair, TargetScope
from t6.integrations.instagantt.testing import FakeBrowser
from t6.integrations.instagantt.testing_plans import describe_results, down, edit, make_plan
from t6.integrations.instagantt.worker import BrowserScheduleWorker
from t6.integrations.instagantt.schedule_sync.plan import Edit

EXPECTED = json.loads((Path(__file__).parent / "fixtures" / "instagantt" / "qa_project_tasks.json").read_text())
QA_PROJECT_ID = EXPECTED["project"]
UNLINKED = "pGXeMszWPnVe8EzoFR2K"  # QA Unlinked Task
LINKED_A = "VWChg21muQ5VM20UkPnR"  # QA Linked A; QA Linked B depends on it
LINKED_B = "2wDA1BeWdMVPlywmwokR"
APPROVAL = "approval-smoke"


class _Approved:
    def is_valid(self, approval_ref: str, plan: object) -> bool:
        return approval_ref == APPROVAL


def _plus(value: str, days: int) -> str:
    return (date.fromisoformat(value) + timedelta(days=days)).isoformat()


def run_edit_smoke(browser: ScheduleBrowser, scope: TargetScope, store_dir: Path) -> list[ApplyResult]:
    """Edit one unlinked and one linked QA task, check each result, then restore. Returns every ApplyResult.

    Restores in a `finally`, from the live values read at the start, so a failed assertion still puts the QA
    project back. A restore that does not verify raises: the QA project is then not as it was found. Every failure
    message lists the status, reason and watched effects of every outcome so far.
    """
    if scope.project_id != QA_PROJECT_ID:
        raise ValueError("the edit smoke is fixed to the QA project")
    worker = BrowserScheduleWorker(
        browser, approvals=_Approved(), store=CheckpointStore(store_dir), writable_projects={QA_PROJECT_ID}
    )
    results: list[ApplyResult] = []

    def live() -> dict[str, DatePair]:
        return {t.task_id: DatePair(start=t.start, due=t.due) for t in worker.read(scope).tasks if t.start and t.due}

    def apply_one(op: Edit) -> ApplyResult:
        result = worker.apply(make_plan(scope, [op]), APPROVAL)
        results.append(result)
        return result

    original = live()
    unlinked, a, b = original[UNLINKED], original[LINKED_A], original[LINKED_B]
    try:
        moved = DatePair(start=_plus(unlinked.start, 1), due=_plus(unlinked.due, 1))
        first = apply_one(edit(UNLINKED, (unlinked.start, unlinked.due), (moved.start, moved.due)))
        assert first.outcomes[0].status == "verified", describe_results(results)
        assert live()[LINKED_B] == b, f"an unlinked edit moved a linked task; {describe_results(results)}"

        a_new = DatePair(start=_plus(a.start, 1), due=_plus(a.due, 4))
        second = apply_one(edit(LINKED_A, (a.start, a.due), (a_new.start, a_new.due), [down(LINKED_B, expected=(b.start, b.due))]))
        assert second.outcomes[0].status == "verified", describe_results(results)
    finally:
        for task_id, down_scope in ((LINKED_A, [LINKED_B]), (LINKED_B, []), (UNLINKED, [])):
            now = live()
            if now[task_id] == original[task_id]:
                continue
            scope_edits = [down(t, expected=(now[t].start, now[t].due)) for t in down_scope]
            restored = apply_one(
                edit(task_id, (now[task_id].start, now[task_id].due), (original[task_id].start, original[task_id].due), scope_edits)
            )
            if restored.outcomes[0].status != "verified":
                raise RuntimeError(f"the QA project is not restored: {task_id}; {describe_results(results)}")
    assert live() == original, f"the QA project was not restored; {describe_results(results)}"
    return results


class SmokeLogicOnFakeTests(unittest.TestCase):
    def test_the_smoke_steps_edit_verify_and_restore(self) -> None:
        scope = TargetScope(account="qa@example.test", workbook="Sandbox", project_id=QA_PROJECT_ID)
        fake = FakeBrowser(scope)
        for t in EXPECTED["tasks"]:
            after = (LINKED_A,) if t["task_id"] == LINKED_B else ()
            fake.add_task(t["task_id"], t["title"], t["start"], t["due"], after=after)
        before = fake.snapshot()
        with tempfile.TemporaryDirectory() as tmp:
            results = run_edit_smoke(fake, scope, Path(tmp))
        self.assertEqual([r.outcomes[0].status for r in results], ["verified"] * 5)  # two edits, three restores
        self.assertEqual(fake.snapshot(), before)  # restored, including the cascaded successor
        self.assertEqual(len(fake.writes), 5)

    def test_a_failed_step_names_status_reason_and_watched_effects_of_every_outcome(self) -> None:
        scope = TargetScope(account="qa@example.test", workbook="Sandbox", project_id=QA_PROJECT_ID)
        fake = FakeBrowser(scope).never_in_sync()
        for t in EXPECTED["tasks"]:
            fake.add_task(t["task_id"], t["title"], t["start"], t["due"])
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(AssertionError) as ctx:
            run_edit_smoke(fake, scope, Path(tmp))
        message = str(ctx.exception)
        self.assertIn("status=blocked reason=not_in_sync watched_effects=[]", message)

    def test_the_smoke_refuses_another_project(self) -> None:
        other = TargetScope(account="qa@example.test", workbook="Sandbox", project_id="otherproject0000000")
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(ValueError):
            run_edit_smoke(FakeBrowser(other), other, Path(tmp))


@unittest.skipUnless(
    os.environ.get("T6_INSTAGANTT_LIVE_WRITE_SMOKE") == "1", "set T6_INSTAGANTT_LIVE_WRITE_SMOKE=1 to WRITE to the QA project"
)
class LiveEditSmokeTests(unittest.TestCase):
    def test_one_unlinked_and_one_linked_edit_then_restore(self) -> None:
        scope = TargetScope(
            account="aside-profile",  # a caller label; the Aside driver checks no account
            workbook=os.environ.get("T6_INSTAGANTT_QA_WORKBOOK", "Instagantt Sync Sandbox"),
            project_id=QA_PROJECT_ID,
        )
        browser = AsideBrowser(QA_PROJECT_ID, profile=os.environ.get("T6_INSTAGANTT_ASIDE_PROFILE"))
        with tempfile.TemporaryDirectory() as tmp:
            results = run_edit_smoke(browser, scope, Path(tmp))
        self.assertTrue(all(r.outcomes[0].status == "verified" for r in results), describe_results(results))
        stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
        print(f"{stamp} live edit smoke: {len(results)} verified edits, QA project restored")  # no credentials


if __name__ == "__main__":
    unittest.main()
