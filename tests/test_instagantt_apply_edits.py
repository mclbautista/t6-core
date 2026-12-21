"""The edits stage of apply (#822), against `FakeBrowser`. No browser, no network."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from t6.integrations.instagantt import testing_plans as plans
from t6.integrations.instagantt.browser import BrowserUnavailable
from t6.integrations.instagantt.checkpoint import CheckpointStore, PlanIdentity, WriterBusy
from t6.integrations.instagantt.live import (
    ApplyResult,
    DatePair,
    Outcome,
    TargetScope,
    WatchedEffect,
    WatchedKind,
    dump_apply_result,
    parse_apply_result,
)
from t6.integrations.instagantt.testing import FakeBrowser
from t6.integrations.instagantt.worker import BrowserScheduleWorker
from t6.integrations.instagantt.schedule_sync.plan import (
    Addition,
    ChangePlan,
    Conflict,
    Downstream,
    Edit,
    Held,
    Noop,
    Provenance,
)

SCOPE = TargetScope(account="qa@example.test", workbook="Sandbox", project_id="proj0000000000000001")
NOW = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
APPROVAL = "approval-1"


def pair(start: str, due: str) -> DatePair:
    return DatePair(start=start, due=due)


def project() -> FakeBrowser:
    return (
        FakeBrowser(SCOPE)
        .add_task("tsk-a", "Linked A", "2026-03-03", "2026-03-04")
        .add_task("tsk-b", "Linked B", "2026-03-05", "2026-03-06", after=("tsk-a",))
        .add_task("tsk-c", "Unlinked", "2026-03-09", "2026-03-09")
        .add_task("tsk-d", "Multi-day", "2026-03-10", "2026-03-14")
        .add_task("tsk-e", "Other", "2026-03-20", "2026-03-21")
        .add_task("tsk-p", "Rollup parent", "2026-03-16", "2026-03-18")
        .add_task("tsk-k1", "Child 1", "2026-03-16", "2026-03-17", parent="tsk-p")
        .add_task("tsk-k2", "Child 2", "2026-03-18", "2026-03-18", parent="tsk-p")
    )


def prov(key: str) -> Provenance:
    return plans.prov(key)


def edit(task: str, expected: tuple[str, str], proposed: tuple[str, str], downstream: list[Downstream] | None = None) -> Edit:
    return plans.edit(task, expected, proposed, downstream)


def down(task: str, kind: WatchedKind = "dependency", expected: tuple[str, str] | None = None) -> Downstream:
    return plans.down(task, kind, expected)


def addition() -> Addition:
    return plans.addition()


def make_plan(edits: list[Edit], **kwargs: Any) -> dict[str, Any]:
    return plans.make_plan(SCOPE, edits, **kwargs)


class Approvals:
    def __init__(self, valid: bool = True) -> None:
        self.valid = valid
        self.asked: list[tuple[str, str]] = []

    def is_valid(self, approval_ref: str, plan: ChangePlan) -> bool:
        self.asked.append((approval_ref, plan.plan_digest))
        return self.valid


class ApplyTestCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = CheckpointStore(Path(tmp.name))
        self.fake = project()
        self.approvals = Approvals()

    def worker(self, fake: FakeBrowser | None = None, **kwargs: Any) -> BrowserScheduleWorker:
        options: dict[str, Any] = {
            "approvals": self.approvals,
            "store": self.store,
            "writable_projects": {SCOPE.project_id},
            "clock": lambda: NOW,
            "run_id": lambda: "run-test",
            "sync_attempts": 3,
        }
        options.update(kwargs)
        return BrowserScheduleWorker(fake or self.fake, **options)

    def apply(self, plan: dict[str, Any], fake: FakeBrowser | None = None, **kwargs: Any) -> ApplyResult:
        return self.worker(fake, **kwargs).apply(plan, APPROVAL)

    def outcome(self, result: ApplyResult, task: str) -> Outcome:
        (found,) = [o for o in result.outcomes if o.operation_id == f"edit-{task}"]
        return found

    def statuses(self, result: ApplyResult) -> dict[str, tuple[str, str | None]]:
        return {o.operation_id: (o.status, o.reason) for o in result.outcomes}

    def assertNoWrite(self, fake: FakeBrowser | None = None) -> None:
        fake = fake or self.fake
        self.assertEqual(fake.writes, [])
        self.assertEqual(fake.draft_starts, [])  # not even a draft was opened

    def changed(self, before: dict[str, Any]) -> set[str]:
        after = self.fake.snapshot()
        return {task for task in before if before[task] != after[task]}


class VerifiedEditTests(ApplyTestCase):
    def test_exact_multi_day_edit_verifies_both_endpoints(self) -> None:
        before = self.fake.snapshot()
        result = self.apply(make_plan([edit("tsk-d", ("2026-03-10", "2026-03-14"), ("2026-03-17", "2026-03-21"))]))
        out = self.outcome(result, "tsk-d")
        self.assertEqual((out.status, out.reason), ("verified", None))
        self.assertEqual((out.target_id, out.accepted), ("tsk-d", pair("2026-03-17", "2026-03-21")))
        self.assertEqual(self.fake.dates("tsk-d"), ("2026-03-17", "2026-03-21"))
        self.assertEqual(out.watched_effects, [])
        evidence = out.read_back_evidence
        assert evidence is not None
        self.assertTrue(evidence.reloaded)
        self.assertTrue(evidence.in_sync)
        self.assertEqual(self.changed(before), {"tsk-d"})  # unlinked: nothing else moved; IDs and titles intact
        self.assertEqual([s.status for s in result.stages], ["complete", "not_attempted"])

    def test_the_picker_sequence_treats_the_first_selection_as_a_draft(self) -> None:
        self.apply(make_plan([edit("tsk-d", ("2026-03-10", "2026-03-14"), ("2026-03-17", "2026-03-21"))]))
        calls = [c for c in self.fake.calls if c in ("choose_start", "picker_state", "confirm_due", "reload", "read_rows")]
        first = calls.index("choose_start")
        self.assertEqual(calls[first : first + 3], ["choose_start", "picker_state", "confirm_due"])
        self.assertEqual(self.fake.draft_starts, [("tsk-d", "2026-03-17")])
        self.assertEqual(self.fake.writes, [("tsk-d", "2026-03-17", "2026-03-21")])  # one commit, after the Due
        self.assertLess(self.fake.calls.index("confirm_due"), self.fake.calls.index("reload"))  # read back after reload

    def test_a_linked_edit_with_its_cascade_in_scope_is_verified(self) -> None:
        before = self.fake.snapshot()
        plan = make_plan([edit("tsk-a", ("2026-03-03", "2026-03-04"), ("2026-03-04", "2026-03-06"), [down("tsk-b", expected=("2026-03-05", "2026-03-06"))])])
        out = self.outcome(self.apply(plan), "tsk-a")
        self.assertEqual(out.status, "verified")
        self.assertEqual(out.accepted, pair("2026-03-04", "2026-03-06"))
        self.assertEqual(self.fake.dates("tsk-b"), ("2026-03-07", "2026-03-08"))  # the cascade happened
        self.assertEqual(
            out.watched_effects,
            [
                WatchedEffect(
                    task_id="tsk-b",
                    kind="dependency",
                    related_task_id="tsk-a",
                    before_start="2026-03-05",
                    before_due="2026-03-06",
                    start="2026-03-07",
                    due="2026-03-08",
                    within_scope=True,
                )
            ],
        )
        self.assertEqual(self.changed(before), {"tsk-a", "tsk-b"})

    def test_a_rollup_cascade_in_scope_is_verified(self) -> None:
        plan = make_plan([edit("tsk-k1", ("2026-03-16", "2026-03-17"), ("2026-03-16", "2026-03-20"), [down("tsk-p", "rollup", ("2026-03-16", "2026-03-18"))])])
        out = self.outcome(self.apply(plan), "tsk-k1")
        self.assertEqual(out.status, "verified")
        self.assertEqual(self.fake.dates("tsk-p"), ("2026-03-16", "2026-03-20"))
        self.assertEqual([(e.task_id, e.kind, e.within_scope) for e in out.watched_effects], [("tsk-p", "rollup", True)])
        self.assertEqual(
            [(e.before_start, e.before_due, e.start, e.due) for e in out.watched_effects],
            [("2026-03-16", "2026-03-18", "2026-03-16", "2026-03-20")],
        )

    def test_the_result_is_a_valid_apply_result_with_the_plan_identity(self) -> None:
        plan = make_plan([edit("tsk-d", ("2026-03-10", "2026-03-14"), ("2026-03-17", "2026-03-21"))])
        result = self.apply(plan)
        self.assertEqual(parse_apply_result(dump_apply_result(result)), result)
        self.assertEqual(
            (result.plan_id, result.plan_version, result.plan_digest, result.approval_ref, result.run_id, result.scope),
            (plan["plan_id"], 1, plan["plan_digest"], APPROVAL, "run-test", SCOPE),
        )
        self.assertEqual(self.approvals.asked, [(APPROVAL, plan["plan_digest"])])


class UnauthorizedCascadeTests(ApplyTestCase):
    def test_a_linked_edit_when_the_plan_authorized_no_downstream_is_blocked_before_writing(self) -> None:
        plan = make_plan([edit("tsk-a", ("2026-03-03", "2026-03-04"), ("2026-03-04", "2026-03-06"))])
        result = self.apply(plan)
        self.assertEqual(self.statuses(result), {"edit-tsk-a": ("blocked", "unexpected_cascade")})
        self.assertNoWrite()
        self.assertEqual(self.fake.dates("tsk-b"), ("2026-03-05", "2026-03-06"))

    def test_a_rollup_parent_edit_moves_its_children_so_it_is_blocked_without_them_in_scope(self) -> None:
        plan = make_plan([edit("tsk-p", ("2026-03-16", "2026-03-18"), ("2026-03-23", "2026-03-25"))])
        self.assertEqual(self.statuses(self.apply(plan)), {"edit-tsk-p": ("blocked", "unexpected_cascade")})
        self.assertNoWrite()

    def test_a_cascade_outside_scope_that_the_grid_did_not_show_is_uncertain_and_reported(self) -> None:
        self.fake.link_hidden("tsk-e", "tsk-c")
        before = self.fake.snapshot()
        plan = make_plan(
            [
                edit("tsk-e", ("2026-03-20", "2026-03-21"), ("2026-03-23", "2026-03-24")),
                edit("tsk-d", ("2026-03-10", "2026-03-14"), ("2026-03-17", "2026-03-21")),
            ]
        )
        result = self.apply(plan)
        self.assertEqual(self.statuses(result), {"edit-tsk-e": ("uncertain", "unexpected_cascade"), "edit-tsk-d": ("verified", None)})
        self.assertEqual(self.outcome(result, "tsk-e").accepted, None)
        self.assertEqual(self.changed(before), {"tsk-e", "tsk-c", "tsk-d"})
        self.assertEqual([s.status for s in result.stages], ["incomplete", "not_attempted"])

    def test_the_blocked_cascade_never_reaches_the_task_it_would_move(self) -> None:
        plan = make_plan([edit("tsk-a", ("2026-03-03", "2026-03-04"), ("2026-03-04", "2026-03-06"), [down("tsk-b", expected=("2026-03-05", "2026-03-06"))])])
        self.fake.teammate_edit("tsk-b", "2026-03-05", "2026-03-07")  # B changed after the plan was made
        self.assertEqual(self.statuses(self.apply(plan)), {"edit-tsk-a": ("blocked", "stale_expectation")})
        self.assertNoWrite()


class NoopTests(ApplyTestCase):
    def test_a_proven_no_op_is_skipped_with_zero_writes_and_read_back_evidence(self) -> None:
        plan = make_plan([edit("tsk-d", ("2026-03-01", "2026-03-02"), ("2026-03-10", "2026-03-14"))])
        out = self.outcome(self.apply(plan), "tsk-d")
        self.assertEqual((out.status, out.accepted, out.target_id), ("skipped_already_correct", pair("2026-03-10", "2026-03-14"), "tsk-d"))
        assert out.read_back_evidence is not None
        self.assertTrue(out.read_back_evidence.in_sync)
        self.assertNoWrite()
        self.assertNotIn("reload", self.fake.calls)

    def test_an_all_no_op_plan_makes_zero_writes(self) -> None:
        plan = make_plan(
            [
                edit("tsk-c", ("2026-03-01", "2026-03-01"), ("2026-03-09", "2026-03-09")),
                edit("tsk-d", ("2026-03-01", "2026-03-02"), ("2026-03-10", "2026-03-14")),
            ]
        )
        result = self.apply(plan)
        self.assertEqual({s for s, _ in self.statuses(result).values()}, {"skipped_already_correct"})
        self.assertNoWrite()
        self.assertEqual([s.status for s in result.stages], ["complete", "not_attempted"])

    def test_replaying_a_verified_plan_makes_zero_writes(self) -> None:
        plan = make_plan([edit("tsk-a", ("2026-03-03", "2026-03-04"), ("2026-03-04", "2026-03-06"), [down("tsk-b", expected=("2026-03-05", "2026-03-06"))])])
        self.apply(plan)
        writes = list(self.fake.writes)
        again = self.apply(plan)
        self.assertEqual(self.statuses(again), {"edit-tsk-a": ("skipped_already_correct", None)})
        self.assertEqual(self.fake.writes, writes)


class LinkedEditsTests(ApplyTestCase):
    """Edit A's verified cascade moves linked task B before B's own edit runs."""

    def plan(self, b_proposed: tuple[str, str]) -> dict[str, Any]:
        return make_plan(
            [
                edit("tsk-a", ("2026-03-03", "2026-03-04"), ("2026-03-04", "2026-03-06"), [down("tsk-b", expected=("2026-03-05", "2026-03-06"))]),
                edit("tsk-b", ("2026-03-05", "2026-03-06"), b_proposed),
            ]
        )

    def test_the_later_edits_before_value_fails_closed(self) -> None:
        result = self.apply(self.plan(("2026-03-10", "2026-03-11")))
        self.assertEqual(self.statuses(result), {"edit-tsk-a": ("verified", None), "edit-tsk-b": ("blocked", "stale_expectation")})
        self.assertEqual(self.fake.writes, [("tsk-a", "2026-03-04", "2026-03-06")])
        self.assertEqual(self.fake.dates("tsk-b"), ("2026-03-07", "2026-03-08"))  # left where the cascade put it

    def test_the_later_edit_is_a_proven_no_op_when_the_cascade_already_landed_on_its_proposal(self) -> None:
        result = self.apply(self.plan(("2026-03-07", "2026-03-08")))
        self.assertEqual(self.statuses(result), {"edit-tsk-a": ("verified", None), "edit-tsk-b": ("skipped_already_correct", None)})
        self.assertEqual(len(self.fake.writes), 1)


class MixedPlanTests(ApplyTestCase):
    def test_mixed_plan_reports_each_status_and_never_runs_conflicts_held_or_gated_additions(self) -> None:
        noop = Noop(item_id="noop-tsk-k2", target_task_id="tsk-k2", live=pair("2026-03-18", "2026-03-18"), provenance=prov("k2"), explanation="same")
        conflict = Conflict(
            item_id="conflict-tsk-b",
            target_task_id="tsk-b",
            reason="live_changed_since_baseline",
            live=pair("2026-03-05", "2026-03-06"),
            baseline=pair("2026-03-01", "2026-03-02"),
            proposed=pair("2026-03-30", "2026-03-31"),
            provenance=prov("b"),
            explanation="moved",
        )
        held = Held(item_id="held-1", reason="tentative", title="x", proposed=pair("2026-03-30", "2026-03-31"), target_task_id="tsk-a", provenance=prov("h"), explanation="held")
        plan = make_plan(
            [
                edit("tsk-d", ("2026-03-10", "2026-03-14"), ("2026-03-17", "2026-03-21")),
                edit("tsk-c", ("2026-03-01", "2026-03-01"), ("2026-03-09", "2026-03-09")),
                edit("tsk-e", ("2026-03-01", "2026-03-01"), ("2026-03-30", "2026-03-30")),
                edit("tsk-zz", ("2026-03-01", "2026-03-01"), ("2026-03-30", "2026-03-30")),
            ],
            additions=[addition()],
            noops=[noop],
            conflicts=[conflict],
            held=[held],
        )
        before = self.fake.snapshot()
        result = self.apply(plan)
        self.assertEqual(
            self.statuses(result),
            {
                "edit-tsk-d": ("verified", None),
                "edit-tsk-c": ("skipped_already_correct", None),
                "edit-tsk-e": ("blocked", "stale_expectation"),
                "edit-tsk-zz": ("blocked", "incomplete_coverage"),
                "add-0123456789abcdef": ("not_attempted", "gate_not_met"),
            },
        )
        self.assertEqual([(s.stage, s.status) for s in result.stages], [("edits", "incomplete"), ("additions", "not_attempted")])
        self.assertEqual(self.fake.draft_starts, [("tsk-d", "2026-03-17")])
        self.assertEqual(self.changed(before), {"tsk-d"})  # the conflict, held and noop targets were not touched

    def test_a_plan_with_only_additions_makes_no_edit(self) -> None:
        result = self.apply(make_plan([], additions=[addition()]))  # the additions stage itself is tested in #823's module
        self.assertEqual([(s.stage, s.status) for s in result.stages], [("edits", "complete"), ("additions", "complete")])
        self.assertNoWrite()  # no edit opened a picker


class PreconditionTests(ApplyTestCase):
    PLAN_D = ("2026-03-10", "2026-03-14"), ("2026-03-17", "2026-03-21")

    def test_a_teammate_edit_before_apply_is_a_stale_expectation_and_the_rest_continues(self) -> None:
        self.fake.teammate_edit("tsk-d", "2026-03-11", "2026-03-14")
        plan = make_plan([edit("tsk-d", *self.PLAN_D), edit("tsk-e", ("2026-03-20", "2026-03-21"), ("2026-03-23", "2026-03-24"))])
        result = self.apply(plan)
        self.assertEqual(self.statuses(result), {"edit-tsk-d": ("blocked", "stale_expectation"), "edit-tsk-e": ("verified", None)})
        self.assertEqual(self.fake.dates("tsk-d"), ("2026-03-11", "2026-03-14"))

    def test_an_unscheduled_target_is_stale(self) -> None:
        self.fake.teammate_edit("tsk-d", None, None)
        self.assertEqual(self.statuses(self.apply(make_plan([edit("tsk-d", *self.PLAN_D)]))), {"edit-tsk-d": ("blocked", "stale_expectation")})

    def test_a_target_missing_from_the_read_is_incomplete_coverage(self) -> None:
        plan = make_plan([edit("tsk-gone", *self.PLAN_D)])
        self.assertEqual(self.statuses(self.apply(plan)), {"edit-tsk-gone": ("blocked", "incomplete_coverage")})
        self.assertNoWrite()

    def test_a_downstream_task_missing_from_the_read_is_incomplete_coverage(self) -> None:
        plan = make_plan([edit("tsk-d", *self.PLAN_D, [down("tsk-gone", expected=("2026-03-01", "2026-03-02"))])])
        self.assertEqual(self.statuses(self.apply(plan)), {"edit-tsk-d": ("blocked", "incomplete_coverage")})
        self.assertNoWrite()

    def test_a_downstream_task_that_changed_is_stale(self) -> None:
        plan = make_plan([edit("tsk-d", *self.PLAN_D, [down("tsk-e", expected=("2026-03-01", "2026-03-02"))])])
        self.assertEqual(self.statuses(self.apply(plan)), {"edit-tsk-d": ("blocked", "stale_expectation")})
        self.assertNoWrite()

    def test_an_incomplete_grid_is_incomplete_coverage_for_every_edit(self) -> None:
        for fake in (project().expect_extra_rows(1), project().unknown_row_count(), project().editor_open()):
            result = self.apply(make_plan([edit("tsk-d", *self.PLAN_D)]), fake)
            self.assertEqual(self.statuses(result), {"edit-tsk-d": ("blocked", "incomplete_coverage")})
            self.assertNoWrite(fake)

    def test_a_syncing_page_is_not_trusted(self) -> None:
        for fake in (project().never_in_sync(), project().sync_error()):
            result = self.apply(make_plan([edit("tsk-d", *self.PLAN_D)]), fake)
            self.assertEqual(self.statuses(result), {"edit-tsk-d": ("blocked", "not_in_sync")})
            self.assertNoWrite(fake)

    def test_a_late_in_sync_is_waited_for_and_the_read_repeated(self) -> None:
        fake = project()
        fake._sync_polls_left = 2  # still saving something a teammate did
        result = self.apply(make_plan([edit("tsk-d", *self.PLAN_D)]), fake)
        self.assertEqual(self.statuses(result), {"edit-tsk-d": ("verified", None)})

    def test_an_expired_approval_blocks_everything_without_touching_the_page(self) -> None:
        self.approvals.valid = False
        result = self.apply(make_plan([edit("tsk-d", *self.PLAN_D), edit("tsk-e", ("2026-03-20", "2026-03-21"), ("2026-03-23", "2026-03-24"))]), )
        self.assertEqual({r for _, r in self.statuses(result).values()}, {"approval_invalid"})
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(result.approval_ref, APPROVAL)

    def test_a_project_off_the_writer_allowlist_is_never_written(self) -> None:
        result = self.apply(make_plan([edit("tsk-d", *self.PLAN_D)]), writable_projects=set())
        self.assertEqual(self.statuses(result), {"edit-tsk-d": ("blocked", "wrong_project")})
        self.assertEqual(self.fake.calls, [])

    def test_a_read_only_worker_cannot_apply(self) -> None:
        with self.assertRaises(RuntimeError):
            BrowserScheduleWorker(self.fake).apply(make_plan([]), APPROVAL)

    def test_the_wrong_project_or_login_blocks_with_a_typed_status(self) -> None:
        cases = {
            "wrong_project": project().project("other00000000000000"),
            "auth_expired": project().logged_out(),
        }
        for reason, fake in cases.items():
            result = self.apply(make_plan([edit("tsk-d", *self.PLAN_D)]), fake)
            self.assertEqual(self.statuses(result), {"edit-tsk-d": ("blocked", reason)}, reason)
            self.assertNoWrite(fake)

    def test_a_workbook_that_is_not_the_planned_one_is_the_wrong_project(self) -> None:
        result = self.apply(make_plan([edit("tsk-d", *self.PLAN_D)]), project().workbook("Client Workbook"))
        self.assertEqual(self.statuses(result), {"edit-tsk-d": ("blocked", "wrong_project")})

    def test_an_unreachable_browser_stops_the_run_before_any_write(self) -> None:
        class Down(FakeBrowser):
            def page_state(self):  # type: ignore[no-untyped-def]
                raise BrowserUnavailable("not connected")

        fake = Down(SCOPE).add_task("tsk-d", "Multi-day", "2026-03-10", "2026-03-14").add_task("tsk-e", "Other", "2026-03-20", "2026-03-21")
        plan = make_plan([edit("tsk-d", *self.PLAN_D), edit("tsk-e", ("2026-03-20", "2026-03-21"), ("2026-03-23", "2026-03-24"))])
        result = self.apply(plan, fake)
        self.assertEqual(self.statuses(result), {"edit-tsk-d": ("blocked", "disconnected"), "edit-tsk-e": ("not_attempted", None)})
        self.assertNoWrite(fake)

    def test_a_plan_whose_digest_does_not_match_is_refused_untouched(self) -> None:
        plan = make_plan([edit("tsk-d", *self.PLAN_D)])
        plan["edits"][0]["proposed"]["due"] = "2026-03-30"
        with self.assertRaises(ValidationError):
            self.apply(plan)
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(self.approvals.asked, [])


class RaceAndFaultTests(ApplyTestCase):
    PLAN_D = PreconditionTests.PLAN_D

    def plan_d_then_e(self) -> dict[str, Any]:
        return make_plan([edit("tsk-d", *self.PLAN_D), edit("tsk-e", ("2026-03-20", "2026-03-21"), ("2026-03-23", "2026-03-24"))])

    def test_a_teammate_edit_during_the_picker_is_uncertain_and_nothing_is_confirmed(self) -> None:
        self.fake.teammate_edit_during_picker("tsk-d", "2026-03-12", "2026-03-15")
        result = self.apply(self.plan_d_then_e())
        self.assertEqual(self.statuses(result), {"edit-tsk-d": ("uncertain", "stale_expectation"), "edit-tsk-e": ("verified", None)})
        self.assertNotIn("confirm_due", self.fake.calls[: self.fake.calls.index("cancel_picker")])  # the draft was dropped, not confirmed
        self.assertEqual(self.fake.dates("tsk-d"), ("2026-03-12", "2026-03-15"))  # the teammate's values survive

    def test_a_teammate_edit_right_after_our_commit_is_uncertain_never_verified(self) -> None:
        self.fake.teammate_edit_after_confirm("tsk-d", "2026-03-01", "2026-03-02")
        result = self.apply(self.plan_d_then_e())
        self.assertEqual(self.statuses(result), {"edit-tsk-d": ("uncertain", "verification_failed"), "edit-tsk-e": ("verified", None)})

    def test_a_save_that_stored_a_different_pair_is_uncertain(self) -> None:
        self.fake.persist_other("2026-03-18", "2026-03-22")
        self.assertEqual(self.statuses(self.apply(self.plan_d_then_e()))["edit-tsk-d"], ("uncertain", "verification_failed"))

    def test_a_task_renamed_during_the_apply_is_uncertain(self) -> None:
        self.fake.teammate_rename_after_confirm("tsk-c", "Renamed")
        self.assertEqual(self.statuses(self.apply(self.plan_d_then_e()))["edit-tsk-d"], ("uncertain", "verification_failed"))

    def test_a_disconnect_after_a_submit_that_landed_is_uncertain_and_stops_the_run(self) -> None:
        self.fake.disconnect_after_submit(landed=True)
        result = self.apply(self.plan_d_then_e())
        self.assertEqual(self.statuses(result), {"edit-tsk-d": ("uncertain", "disconnected"), "edit-tsk-e": ("not_attempted", None)})
        self.assertEqual(len(self.fake.writes), 1)  # never retried
        self.assertEqual([s.status for s in result.stages], ["incomplete", "not_attempted"])

    def test_a_disconnect_after_a_submit_that_did_not_land_is_just_as_uncertain(self) -> None:
        self.fake.disconnect_after_submit(landed=False)
        result = self.apply(self.plan_d_then_e())
        self.assertEqual(self.outcome(result, "tsk-d").status, "uncertain")
        self.assertEqual(self.fake.writes, [])

    def test_a_disconnect_at_the_first_selection_is_uncertain(self) -> None:
        self.fake.disconnect_on_choose()
        self.assertEqual(self.statuses(self.apply(self.plan_d_then_e()))["edit-tsk-d"], ("uncertain", "disconnected"))

    def test_a_save_the_page_reports_as_lost_is_failed_and_the_next_edit_continues(self) -> None:
        self.fake.lose_write()
        result = self.apply(self.plan_d_then_e())
        self.assertEqual(self.outcome(result, "tsk-d").status, "failed")
        self.assertEqual(self.outcome(result, "tsk-d").reason, "verification_failed")
        self.assertEqual(self.fake.dates("tsk-d"), ("2026-03-10", "2026-03-14"))
        self.assertEqual(len(self.fake.draft_starts), 2)  # no retry of d; e was tried (and lost too)

    def test_a_pick_that_only_showed_until_reload_is_failed(self) -> None:
        self.fake.drop_on_reload()
        result = self.apply(make_plan([edit("tsk-d", *self.PLAN_D)]))
        self.assertEqual(self.statuses(result), {"edit-tsk-d": ("failed", "verification_failed")})

    def test_no_due_picker_means_no_confirm_and_a_failed_edit(self) -> None:
        self.fake.picker_never_opens()
        result = self.apply(make_plan([edit("tsk-d", *self.PLAN_D)]))
        self.assertEqual(self.statuses(result), {"edit-tsk-d": ("failed", "verification_failed")})
        self.assertNotIn("confirm_due", self.fake.calls)
        self.assertEqual(self.fake.writes, [])

    def test_a_due_picker_on_another_row_is_cancelled_not_confirmed(self) -> None:
        self.fake.picker_opens_on("tsk-e")
        result = self.apply(make_plan([edit("tsk-d", *self.PLAN_D)]))
        self.assertEqual(self.statuses(result), {"edit-tsk-d": ("failed", "verification_failed")})
        self.assertNotIn("confirm_due", self.fake.calls)
        self.assertEqual(self.fake.writes, [])
        self.assertEqual(self.fake.dates("tsk-e"), ("2026-03-20", "2026-03-21"))

    def test_a_slow_save_is_waited_for(self) -> None:
        self.fake.syncing_for(2)
        self.assertEqual(self.outcome(self.apply(make_plan([edit("tsk-d", *self.PLAN_D)])), "tsk-d").status, "verified")

    def test_a_save_that_never_reaches_in_sync_is_uncertain_and_stops_the_run(self) -> None:
        self.fake.syncing_for(99)
        result = self.apply(self.plan_d_then_e())
        self.assertEqual(self.statuses(result), {"edit-tsk-d": ("uncertain", "not_in_sync"), "edit-tsk-e": ("not_attempted", None)})
        self.assertEqual(len(self.fake.writes), 1)

    def test_a_login_lost_after_the_write_is_uncertain_and_stops_the_run(self) -> None:
        class LoggedOutOnReload(FakeBrowser):
            def reload(self) -> None:
                super().reload()
                self.logged_out()

        fake = LoggedOutOnReload(SCOPE)
        for t in project()._rows:
            fake.add_task(t.task_id, t.title, t.start, t.due, parent=t.parent_id, after=t.after)
        result = self.apply(self.plan_d_then_e(), fake)
        self.assertEqual(self.outcome(result, "tsk-d").status, "uncertain")  # the sync label is gone with the login
        self.assertEqual(self.outcome(result, "tsk-e").status, "not_attempted")


class FailClosedTests(ApplyTestCase):
    PLAN_D = PreconditionTests.PLAN_D

    def plan_three(self) -> dict[str, Any]:
        return make_plan(
            [
                edit("tsk-d", *self.PLAN_D),
                edit("tsk-e", ("2026-03-20", "2026-03-21"), ("2026-03-23", "2026-03-24")),
                edit("tsk-c", ("2026-03-09", "2026-03-09"), ("2026-03-11", "2026-03-11")),
            ]
        )

    def test_a_checkpoint_that_cannot_be_written_after_a_verified_write_is_uncertain_and_stops_the_run(self) -> None:
        class Failing(CheckpointStore):
            records = 0

            def record(inner, **kwargs: Any):  # type: ignore[no-untyped-def]
                inner.records += 1
                if inner.records == 2:
                    raise OSError("disk full")
                return super().record(**kwargs)

        self.store = Failing(self.store._dir)
        result = self.apply(self.plan_three())  # does not raise
        self.assertEqual(
            self.statuses(result),
            {"edit-tsk-d": ("verified", None), "edit-tsk-e": ("uncertain", "checkpoint_failed"), "edit-tsk-c": ("not_attempted", None)},
        )
        self.assertEqual(len(self.fake.writes), 2)
        self.assertEqual([c.operation_id for c in self.store.read(SCOPE.project_id)], ["edit-tsk-d"])
        self.assertEqual(parse_apply_result(dump_apply_result(result)), result)

    def test_an_attempt_that_cannot_be_written_blocks_the_edit_before_any_page_step(self) -> None:
        class NoAttempts(CheckpointStore):
            def record_attempt(inner, **kwargs: Any):  # type: ignore[no-untyped-def]
                raise OSError("read-only file system")

        self.store = NoAttempts(self.store._dir)
        result = self.apply(self.plan_three())
        self.assertEqual(
            self.statuses(result),
            {"edit-tsk-d": ("blocked", "checkpoint_failed"), "edit-tsk-e": ("not_attempted", None), "edit-tsk-c": ("not_attempted", None)},
        )
        self.assertNoWrite()

    def test_an_unreadable_saved_value_under_the_picker_is_a_disturbance(self) -> None:
        class Blind(FakeBrowser):
            def picker_state(self):  # type: ignore[no-untyped-def]
                from dataclasses import replace

                state = super().picker_state()
                return replace(state, committed_start=None, committed_due=None) if state.open else state

        fake = Blind(SCOPE).add_task("tsk-d", "Multi-day", "2026-03-10", "2026-03-14")
        result = self.apply(make_plan([edit("tsk-d", *self.PLAN_D)]), fake)
        self.assertEqual(self.statuses(result), {"edit-tsk-d": ("uncertain", "stale_expectation")})
        self.assertNotIn("confirm_due", fake.calls)
        self.assertEqual(fake.writes, [])

    def test_a_first_selection_the_page_refuses_is_blocked_not_failed(self) -> None:
        from t6.integrations.instagantt.browser import WriteNotPossible

        class Refuses(FakeBrowser):
            def choose_start(self, task_id: str, start: str) -> None:
                self.calls.append("choose_start")
                raise WriteNotPossible("start cell not found")

        fake = Refuses(SCOPE).add_task("tsk-d", "Multi-day", "2026-03-10", "2026-03-14")
        result = self.apply(make_plan([edit("tsk-d", *self.PLAN_D)]), fake)
        self.assertEqual(self.statuses(result), {"edit-tsk-d": ("blocked", "incomplete_coverage")})
        self.assertEqual(fake.writes, [])

    def test_an_incomplete_final_read_back_is_uncertain(self) -> None:
        from unittest import mock

        from t6.integrations.instagantt import apply as apply_module
        from t6.integrations.instagantt import live_read, readback
        from t6.integrations.instagantt.live import Coverage

        real = live_read.read_snapshot
        reads: list[int] = []

        def read(*args: Any, **kwargs: Any):  # type: ignore[no-untyped-def]
            snap = real(*args, **kwargs)
            reads.append(1)
            if len(reads) == 2:  # the read-back after the write
                return snap.model_copy(update={"coverage": Coverage(status="partial", rows_rendered=1, rows_expected=8)})
            return snap

        with mock.patch.object(readback, "read_snapshot", read), mock.patch.object(apply_module, "read_snapshot", read):
            result = self.apply(make_plan([edit("tsk-d", *self.PLAN_D)]))
        self.assertEqual(self.statuses(result), {"edit-tsk-d": ("uncertain", "incomplete_coverage")})

    def test_the_sync_label_is_checked_again_after_the_read_back(self) -> None:
        class DriftsAtTheEnd(FakeBrowser):
            polls = 0

            def sync_state(self):  # type: ignore[no-untyped-def]
                self.polls += 1
                return "syncing" if self.polls == 4 else super().sync_state()  # precheck, before reload, after reload, final

        fake = DriftsAtTheEnd(SCOPE).add_task("tsk-d", "Multi-day", "2026-03-10", "2026-03-14").add_task("tsk-e", "Other", "2026-03-20", "2026-03-21")
        plan = make_plan([edit("tsk-d", *self.PLAN_D), edit("tsk-e", ("2026-03-20", "2026-03-21"), ("2026-03-23", "2026-03-24"))])
        result = self.apply(plan, fake)
        self.assertEqual(self.statuses(result), {"edit-tsk-d": ("uncertain", "not_in_sync"), "edit-tsk-e": ("not_attempted", None)})

    def test_a_dependency_link_that_changed_during_the_edit_is_uncertain(self) -> None:
        class Unlinks(FakeBrowser):
            def confirm_due(self, task_id: str, due: str) -> None:
                super().confirm_due(task_id, due)
                self._row("tsk-b").after = ()  # a teammate removed the link

        fake = Unlinks(SCOPE).add_task("tsk-a", "Linked A", "2026-03-03", "2026-03-04").add_task("tsk-b", "Linked B", "2026-03-05", "2026-03-06", after=("tsk-a",))
        plan = make_plan([edit("tsk-a", ("2026-03-03", "2026-03-04"), ("2026-03-04", "2026-03-06"), [down("tsk-b", expected=("2026-03-05", "2026-03-06"))])])
        self.assertEqual(self.statuses(self.apply(plan, fake)), {"edit-tsk-a": ("uncertain", "verification_failed")})


class WriterAndCheckpointTests(ApplyTestCase):
    PLAN_D = PreconditionTests.PLAN_D

    def test_only_confirmed_outcomes_are_checkpointed(self) -> None:
        plan = make_plan(
            [
                edit("tsk-d", *self.PLAN_D),
                edit("tsk-c", ("2026-03-01", "2026-03-01"), ("2026-03-09", "2026-03-09")),
                edit("tsk-e", ("2026-03-01", "2026-03-01"), ("2026-03-30", "2026-03-30")),
            ]
        )
        result = self.apply(plan)
        recorded = self.store.confirmed(SCOPE.project_id, plan["plan_digest"])
        self.assertEqual([(c.operation_id, c.status, c.target_id) for c in recorded], [("edit-tsk-d", "verified", "tsk-d"), ("edit-tsk-c", "skipped_already_correct", "tsk-c")])
        first = recorded[0]
        self.assertEqual((first.run_id, first.approval_ref, first.plan_id, first.accepted), ("run-test", APPROVAL, plan["plan_id"], pair("2026-03-17", "2026-03-21")))
        self.assertEqual(self.outcome(result, "tsk-e").status, "blocked")

    def test_checkpoints_are_durable_json_lines_a_new_store_can_read(self) -> None:
        self.apply(make_plan([edit("tsk-d", *self.PLAN_D)]))
        lines = (self.store._dir / f"{SCOPE.project_id}.jsonl").read_text().splitlines()
        self.assertEqual([json.loads(line)["kind"] for line in lines], ["attempt", "outcome"])  # intent first, then the result
        data = json.loads(lines[1])
        self.assertEqual((data["schema_version"], data["stage"]), ("ApplyCheckpoint/v1", "edits"))
        self.assertEqual(len(CheckpointStore(self.store._dir).read(SCOPE.project_id)), 1)

    def test_an_attempt_records_the_intent_before_the_first_page_step(self) -> None:
        class Spy(CheckpointStore):
            def record_attempt(inner, **kwargs: Any):  # type: ignore[no-untyped-def]
                self.fake.calls.append("ATTEMPT")
                return super().record_attempt(**kwargs)

        self.store = Spy(self.store._dir)
        plan = make_plan([edit("tsk-d", *self.PLAN_D), edit("tsk-c", ("2026-03-01", "2026-03-01"), ("2026-03-09", "2026-03-09"))])
        self.apply(plan)
        self.assertLess(self.fake.calls.index("ATTEMPT"), self.fake.calls.index("choose_start"))
        (attempt,) = self.store.attempts(SCOPE.project_id)  # none for the proven no-op: no page step, no attempt
        self.assertEqual(
            (attempt.stage, attempt.operation_id, attempt.run_id, attempt.plan_id, attempt.plan_digest, attempt.target_task_id),
            ("edits", "edit-tsk-d", "run-test", plan["plan_id"], plan["plan_digest"], "tsk-d"),
        )
        self.assertEqual((attempt.expected_live, attempt.proposed), (pair(*self.PLAN_D[0]), pair(*self.PLAN_D[1])))

    def test_readers_skip_unknown_kinds_and_report_damaged_lines(self) -> None:
        self.apply(make_plan([edit("tsk-d", *self.PLAN_D)]))
        path = self.store._dir / f"{SCOPE.project_id}.jsonl"
        with path.open("a") as f:
            f.write(json.dumps({"kind": "future", "operation_id": "x"}) + "\n{not json\n")
        self.assertEqual(len(self.store.read(SCOPE.project_id)), 1)
        self.assertEqual(len(self.store.attempts(SCOPE.project_id)), 1)
        self.assertEqual(self.store.damaged_lines(SCOPE.project_id), [4])
        self.assertFalse(self.store.torn_tail(SCOPE.project_id))

    def test_a_torn_last_line_is_ignored_reported_and_not_glued_onto(self) -> None:
        self.apply(make_plan([edit("tsk-d", *self.PLAN_D)]))
        path = self.store._dir / f"{SCOPE.project_id}.jsonl"
        with path.open("a") as f:
            f.write('{"kind":"attempt","run_id":"run-x","oper')
        self.assertTrue(self.store.torn_tail(SCOPE.project_id))
        self.assertEqual((len(self.store.read(SCOPE.project_id)), len(self.store.attempts(SCOPE.project_id))), (1, 1))
        self.assertEqual(self.store.damaged_lines(SCOPE.project_id), [3])
        self.apply(make_plan([edit("tsk-e", ("2026-03-20", "2026-03-21"), ("2026-03-23", "2026-03-24"))]))
        self.assertFalse(self.store.torn_tail(SCOPE.project_id))
        self.assertEqual(len(self.store.read(SCOPE.project_id)), 2)  # the new records were readable

    def test_a_short_os_write_is_completed(self) -> None:
        import os as real_os
        from unittest import mock

        real_write = real_os.write
        with mock.patch("t6.integrations.instagantt.checkpoint.os.write", side_effect=lambda fd, data: real_write(fd, bytes(data)[:7])):
            self.apply(make_plan([edit("tsk-d", *self.PLAN_D)]))
        self.assertEqual((len(self.store.read(SCOPE.project_id)), self.store.damaged_lines(SCOPE.project_id)), (1, []))

    def test_an_unconfirmed_outcome_cannot_be_recorded(self) -> None:
        with self.assertRaises(ValueError):
            self.store.record(
                run_id="r", plan=PlanIdentity("p", 1, "0" * 64), approval_ref="a", project_id=SCOPE.project_id,
                outcome=Outcome(operation_id="edit-x", stage="edits", status="blocked", reason="stale_expectation"),
            )

    def test_one_writer_per_project(self) -> None:
        plan = make_plan([edit("tsk-d", *self.PLAN_D)])
        with self.store.writer(SCOPE.project_id):
            with self.assertRaises(WriterBusy):
                self.apply(plan)
            self.assertEqual(self.fake.calls, [])
        self.assertEqual(self.outcome(self.apply(plan), "tsk-d").status, "verified")  # released

    def test_the_lock_is_released_when_the_apply_raises(self) -> None:
        class Boom(FakeBrowser):
            def page_state(self):  # type: ignore[no-untyped-def]
                raise RuntimeError("boom")

        with self.assertRaises(RuntimeError):
            self.apply(make_plan([edit("tsk-d", *self.PLAN_D)]), Boom(SCOPE))
        with self.store.writer(SCOPE.project_id):
            pass

    def test_another_project_is_not_locked(self) -> None:
        with self.store.writer("projOTHER"):
            self.assertEqual(self.outcome(self.apply(make_plan([edit("tsk-d", *self.PLAN_D)])), "tsk-d").status, "verified")

    def test_a_project_id_is_not_a_path(self) -> None:
        with self.assertRaises(ValueError):
            with self.store.writer("../escape"):
                pass


class FakeBrowserWriteTests(unittest.TestCase):
    """The fake's own behaviour, so the tests above stand on something checked."""

    def test_the_first_selection_is_only_a_draft(self) -> None:
        fake = project()
        fake.choose_start("tsk-d", "2026-03-17")
        self.assertEqual(fake.dates("tsk-d"), ("2026-03-10", "2026-03-14"))
        state = fake.picker_state()
        self.assertEqual((state.open, state.task_id, state.field), (True, "tsk-d", "due"))
        self.assertTrue(fake.page_state().editor_open)
        fake.cancel_picker()
        self.assertEqual(fake.dates("tsk-d"), ("2026-03-10", "2026-03-14"))
        self.assertFalse(fake.picker_state().open)

    def test_the_second_selection_commits_and_cascades(self) -> None:
        fake = project()
        fake.choose_start("tsk-a", "2026-03-04")
        fake.confirm_due("tsk-a", "2026-03-06")
        self.assertEqual(fake.dates("tsk-a"), ("2026-03-04", "2026-03-06"))
        self.assertEqual(fake.dates("tsk-b"), ("2026-03-07", "2026-03-08"))
        self.assertEqual(fake.writes, [("tsk-a", "2026-03-04", "2026-03-06")])

    def test_no_cascade_when_the_successor_has_room(self) -> None:
        fake = project()
        fake.choose_start("tsk-a", "2026-03-03")
        fake.confirm_due("tsk-a", "2026-03-04")
        self.assertEqual(fake.dates("tsk-b"), ("2026-03-05", "2026-03-06"))

    def test_confirm_needs_an_open_picker_on_that_task(self) -> None:
        from t6.integrations.instagantt.browser import WriteNotPossible

        fake = project()
        with self.assertRaises(WriteNotPossible):
            fake.confirm_due("tsk-d", "2026-03-20")
        fake.choose_start("tsk-d", "2026-03-17")
        with self.assertRaises(WriteNotPossible):
            fake.confirm_due("tsk-e", "2026-03-20")
        with self.assertRaises(WriteNotPossible):
            fake.choose_start("tsk-nope", "2026-03-17")

    def test_sync_label_follows_a_commit(self) -> None:
        fake = project().syncing_for(2)
        self.assertEqual(fake.sync_state(), "in_sync")
        fake.choose_start("tsk-d", "2026-03-17")
        fake.confirm_due("tsk-d", "2026-03-21")
        self.assertEqual([fake.sync_state() for _ in range(3)], ["syncing", "syncing", "in_sync"])

    def test_rollup_parent_spans_its_children(self) -> None:
        fake = project()
        fake.choose_start("tsk-k2", "2026-03-25")
        fake.confirm_due("tsk-k2", "2026-03-26")
        self.assertEqual(fake.dates("tsk-p"), ("2026-03-16", "2026-03-26"))


if __name__ == "__main__":
    unittest.main()
