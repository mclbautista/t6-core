"""Reconcile and replay (#824), against `FakeBrowser`. No browser, no network.

Reconcile re-reads the page and decides each open attempt from the live state and the durable records. It never
writes to the page. Replay of a verified plan makes zero writes and never creates a second task.
"""

from __future__ import annotations

import json
from typing import Any

from pydantic import ValidationError

from t6.instagantt import testing_plans as plans
from t6.instagantt.browser import BrowserUnavailable
from t6.instagantt.checkpoint import WriterBusy
from t6.instagantt.live import Outcome
from t6.instagantt.reconcile import ReconcileEntry, ReconcileResult, dump_reconcile_result, parse_reconcile_result
from t6.instagantt.testing import FakeBrowser, SimulatedCrash
from test_instagantt_apply_additions import OP1, OP2, AdditionsTestCase, add, plan_of
from test_instagantt_apply_edits import SCOPE, edit, pair

D_EDIT = (("2026-03-10", "2026-03-14"), ("2026-03-17", "2026-03-21"))
WRITE_CALLS = ("choose_start", "confirm_due", "create_task")


class ReconcileTestCase(AdditionsTestCase):
    def reconcile(self, fake: FakeBrowser | None = None, **kwargs: Any) -> ReconcileResult:
        return self.worker(fake, **kwargs).reconcile(SCOPE)

    def only(self, result: ReconcileResult, op: str) -> Outcome:
        (entry,) = [e for e in result.entries if e.outcome.operation_id == op]
        return entry.outcome

    def lines(self) -> list[dict[str, Any]]:
        path = self.store._dir / f"{SCOPE.project_id}.jsonl"
        return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []

    def assertNoWritesSince(self, mark: int, fake: FakeBrowser | None = None) -> None:
        fake = fake or self.fake
        self.assertEqual([c for c in fake.calls[mark:] if c in WRITE_CALLS], [])

    def open_ops(self) -> list[str]:
        return [a.operation_id for a in self.store.unresolved_attempts(SCOPE.project_id)]


class ReconcileEditTests(ReconcileTestCase):
    def plan(self) -> dict[str, Any]:
        return plans.make_plan(SCOPE, [edit("tsk-d", *D_EDIT)])

    def test_a_disconnect_where_the_change_landed_is_verified_with_read_back_evidence(self) -> None:
        self.fake.disconnect_after_submit(landed=True)
        applied = self.apply(self.plan())
        self.assertEqual(self.outcome(applied, "tsk-d").status, "uncertain")
        self.fake.clear_faults()
        self.fake._disconnect_after_submit = None
        mark = len(self.fake.calls)
        result = self.reconcile()
        out = self.only(result, "edit-tsk-d")
        self.assertEqual((out.status, out.target_id, out.accepted, out.stage), ("verified", "tsk-d", pair(*D_EDIT[1]), "edits"))
        assert out.read_back_evidence is not None
        self.assertEqual((out.read_back_evidence.reloaded, out.read_back_evidence.in_sync), (True, True))
        self.assertNoWritesSince(mark)
        self.assertEqual(self.open_ops(), [])
        # durable and attributable: the outcome line carries the attempt's run and plan digest
        (last,) = [x for x in self.lines() if x["kind"] == "outcome"]
        self.assertEqual((last["status"], last["run_id"], last["plan_digest"], last["target_id"]), ("verified", "run-test", applied.plan_digest, "tsk-d"))
        self.assertEqual([e.outcome.operation_id for e in result.verified(plan_digest=applied.plan_digest)], ["edit-tsk-d"])
        self.assertEqual(result.verified(plan_digest="0" * 64), [])
        self.assertEqual([e.outcome.operation_id for e in result.verified(run_id="run-test")], ["edit-tsk-d"])

    def test_a_disconnect_where_the_change_did_not_land_is_not_attempted_with_the_old_pair_intact(self) -> None:
        self.fake.disconnect_after_submit(landed=False)
        self.apply(self.plan())
        self.fake._disconnect_after_submit = None
        mark = len(self.fake.calls)
        result = self.reconcile()
        out = self.only(result, "edit-tsk-d")
        self.assertEqual((out.status, out.reason, out.target_id, out.accepted), ("not_attempted", None, None, None))
        self.assertEqual(self.fake.dates("tsk-d"), D_EDIT[0])
        self.assertNoWritesSince(mark)
        self.assertEqual(self.open_ops(), [])  # resolved as not landed: safe to re-plan
        self.assertEqual(result.verified(), [])
        self.assertEqual([x["kind"] for x in self.lines()], ["attempt", "resolution"])

    def test_a_state_that_matches_neither_pair_stays_uncertain_and_open(self) -> None:
        self.fake.teammate_edit_after_confirm("tsk-d", "2026-03-24", "2026-03-25")
        self.apply(self.plan())
        before = self.lines()
        result = self.reconcile()
        out = self.only(result, "edit-tsk-d")
        self.assertEqual((out.status, out.reason), ("uncertain", "verification_failed"))
        self.assertEqual(self.open_ops(), ["edit-tsk-d"])
        self.assertEqual(self.lines(), before)  # nothing resolved, nothing recorded

    def test_a_task_that_is_gone_stays_uncertain(self) -> None:
        self.fake.disconnect_after_submit(landed=True)
        self.apply(self.plan())
        self.fake.remove_task("tsk-d")
        out = self.only(self.reconcile(), "edit-tsk-d")
        self.assertEqual((out.status, out.reason), ("uncertain", "verification_failed"))
        self.assertEqual(self.open_ops(), ["edit-tsk-d"])

    def test_a_second_reconcile_has_nothing_left_to_decide(self) -> None:
        self.fake.disconnect_after_submit(landed=True)
        self.apply(self.plan())
        self.fake._disconnect_after_submit = None
        self.reconcile()
        mark = len(self.fake.calls)
        again = self.reconcile()
        self.assertEqual(again.entries, [])
        self.assertEqual(self.fake.calls[mark:], [])  # nothing ambiguous: no need to touch the page


class ReconcileAdditionTests(ReconcileTestCase):
    def test_a_timeout_where_the_task_exists_exactly_once_is_verified_with_its_id(self) -> None:
        self.fake.create_timeout(landed=True)
        applied = self.apply(plan_of([add()]))
        self.assertEqual(self.addition(applied).status, "uncertain")
        self.fake._create_timeout = None
        mark = len(self.fake.calls)
        result = self.reconcile()
        out = self.only(result, OP1)
        self.assertEqual((out.status, out.target_id, out.accepted, out.stage), ("verified", "new-1", pair("2026-04-01", "2026-04-02"), "additions"))
        self.assertNoWritesSince(mark)
        self.assertEqual(self.open_ops(), [])
        (last,) = [x for x in self.lines() if x["kind"] == "outcome"]
        self.assertEqual((last["operation_id"], last["target_id"], last["stage"]), (OP1, "new-1", "additions"))
        self.assertEqual(len(self.fake.creates), 1)

    def test_a_timeout_where_no_task_exists_is_not_attempted_and_a_reapply_creates_exactly_one(self) -> None:
        self.fake.create_timeout(landed=False)
        plan = plan_of([add()])
        self.apply(plan)
        self.fake._create_timeout = None
        out = self.only(self.reconcile(), OP1)
        self.assertEqual((out.status, out.reason, out.target_id), ("not_attempted", None, None))
        self.assertEqual(self.open_ops(), [])
        self.assertEqual(self.fake.creates, [])
        result = self.apply(plan)  # approved again: safe to try
        self.assertEqual(self.addition(result).status, "verified")
        self.assertEqual(len(self.fake.creates), 1)

    def test_two_similar_tasks_stay_uncertain(self) -> None:
        self.fake.create_timeout(landed=True).teammate_creates_on_create("New thing", "2026-04-01", "2026-04-02")
        self.apply(plan_of([add()]))
        self.fake._create_timeout = None
        out = self.only(self.reconcile(), OP1)
        self.assertEqual((out.status, out.reason, out.target_id), ("uncertain", "target_not_unique", None))
        self.assertEqual(self.open_ops(), [OP1])

    def test_a_crash_after_the_submit_is_decided_by_a_new_worker_from_the_log_and_the_page(self) -> None:
        self.fake.crash_after_create(landed=True)
        with self.assertRaises(SimulatedCrash):
            self.apply(plan_of([add()]))
        self.fake._crash_after_create = None
        self.restart()
        out = self.only(self.reconcile(), OP1)
        self.assertEqual((out.status, out.target_id), ("verified", "new-1"))

    def test_a_crash_before_the_submit_is_not_landed(self) -> None:
        self.fake.crash_before_create()
        with self.assertRaises(SimulatedCrash):
            self.apply(plan_of([add()]))
        self.fake._crash_before_create = False
        self.restart()
        out = self.only(self.reconcile(), OP1)
        self.assertEqual((out.status, out.target_id), ("not_attempted", None))
        self.assertEqual(self.open_ops(), [])

    def test_the_right_title_in_the_wrong_place_or_with_other_dates_is_never_verified(self) -> None:
        self.fake.create_timeout(landed=True).create_misplaced()
        self.apply(plan_of([add(after="tsk-c")]))
        self.fake._create_timeout = None
        out = self.only(self.reconcile(), OP1)
        self.assertEqual((out.status, out.reason, out.target_id), ("uncertain", "verification_failed", "new-1"))
        self.assertEqual(self.open_ops(), [OP1])

    def test_the_right_title_with_other_dates_is_never_verified(self) -> None:
        self.fake.create_timeout(landed=True).create_with_dates("2026-05-01", "2026-05-02")
        self.apply(plan_of([add()]))
        self.fake._create_timeout = None
        out = self.only(self.reconcile(), OP1)
        self.assertEqual((out.status, out.reason, out.target_id), ("uncertain", "verification_failed", "new-1"))

    def test_the_planned_dates_with_another_title_are_not_proof(self) -> None:
        self.fake.create_timeout(landed=True)
        self.apply(plan_of([add("Wanted", ("2026-04-01", "2026-04-02"))]))
        self.fake._create_timeout = None
        self.fake._row("new-1").title = "Something else"
        out = self.only(self.reconcile(), OP1)
        self.assertEqual((out.status, out.reason, out.target_id), ("uncertain", "verification_failed", None))

    def test_a_task_that_was_on_the_page_before_the_attempt_is_not_a_candidate(self) -> None:
        self.fake.add_task("tsk-x", "New thing", "2026-04-01", "2026-04-02")
        self.store.record_attempt(**self.attempt_args(OP1, known=[t for t in self.fake.snapshot()]))
        out = self.only(self.reconcile(), OP1)
        self.assertEqual((out.status, out.target_id), ("not_attempted", None))  # the old task is not our create

    def test_known_limit_a_lone_teammate_task_that_matches_reads_as_verified(self) -> None:
        # Our create silently did nothing; a teammate then added a task with the same title, dates and place. The page cannot
        # tie a row to an operation ID, so this is read as ours. Documented in docs/instagantt-apply-edits.md.
        self.store.record_attempt(**self.attempt_args(OP1, known=list(self.fake.snapshot())))
        self.fake.add_task("mate-1", "New thing", "2026-04-01", "2026-04-02")
        out = self.only(self.reconcile(), OP1)
        self.assertEqual((out.status, out.target_id), ("verified", "mate-1"))

    def test_a_task_already_claimed_by_another_operation_is_not_reused(self) -> None:
        self.fake.create_timeout(landed=True)
        self.apply(plan_of([add("Same", op=OP1)]))
        self.fake._create_timeout = None
        self.reconcile()  # OP1 -> new-1
        self.store.record_attempt(**self.attempt_args(OP2, title="Same", known=[k for k in self.fake.snapshot() if k != "new-1"]))
        out = self.only(self.reconcile(), OP2)
        self.assertEqual((out.status, out.target_id), ("not_attempted", None))  # new-1 belongs to OP1

    def test_an_attempt_without_the_before_state_cannot_be_proven(self) -> None:
        self.store.record_attempt(**self.attempt_args(OP1, known=None))
        self.fake.add_task("mate-1", "New thing", "2026-04-01", "2026-04-02")
        out = self.only(self.reconcile(), OP1)
        self.assertEqual((out.status, out.reason), ("uncertain", "uncertain_save"))
        self.assertEqual(self.open_ops(), [OP1])

    def test_a_placement_after_a_task_needs_the_new_row_right_after_it(self) -> None:
        self.fake.create_timeout(landed=True)
        self.apply(plan_of([add(after="tsk-c")]))
        self.fake._create_timeout = None
        out = self.only(self.reconcile(), OP1)
        self.assertEqual((out.status, out.target_id), ("verified", "new-1"))

    def test_reconcile_decides_several_open_attempts_each_on_its_own(self) -> None:
        self.store.record_attempt(**self.attempt_args(OP1, title="Landed", known=list(self.fake.snapshot())))
        self.store.record_attempt(**self.attempt_args(OP2, title="Absent", known=list(self.fake.snapshot())))
        self.fake.add_task("n-1", "Landed", "2026-04-01", "2026-04-02")
        result = self.reconcile()
        self.assertEqual({e.outcome.operation_id: e.outcome.status for e in result.entries}, {OP1: "verified", OP2: "not_attempted"})
        self.assertEqual(self.open_ops(), [])

    def attempt_args(self, op: str, *, title: str = "New thing", known: list[str] | None, after: str | None = None) -> dict[str, Any]:
        digest = "a" * 64
        return {
            "project_id": SCOPE.project_id,
            "run_id": "run-old",
            "plan_id": "plan-0123456789abcdef",
            "plan_version": 1,
            "plan_digest": digest,
            "operation_id": op,
            "stage": "additions",
            "title": title,
            "proposed": pair("2026-04-01", "2026-04-02"),
            "known_task_ids": known,
            "after_task_id": after,
        }


class ReconcileFailClosedTests(ReconcileTestCase):
    def open_one(self) -> None:
        self.fake.create_timeout(landed=True)
        self.apply(plan_of([add()]))
        self.fake._create_timeout = None

    def test_a_damaged_line_blocks_resolution_and_is_flagged(self) -> None:
        self.open_one()
        path = self.store._dir / f"{SCOPE.project_id}.jsonl"
        with path.open("ab") as handle:
            handle.write(b"{not json\n")
        raw = path.read_bytes()
        mark = len(self.fake.calls)
        result = self.reconcile()
        self.assertEqual((result.checkpoint_damaged, result.damaged_lines), (True, [2]))
        out = self.only(result, OP1)
        self.assertEqual((out.status, out.reason), ("uncertain", "checkpoint_failed"))
        self.assertEqual(path.read_bytes(), raw)  # nothing recorded
        self.assertEqual(self.fake.calls[mark:], [])  # and the page was not even touched

    def test_a_torn_tail_blocks_resolution_too(self) -> None:
        self.open_one()
        path = self.store._dir / f"{SCOPE.project_id}.jsonl"
        with path.open("ab") as handle:
            handle.write(b'{"kind":"attempt"')
        result = self.reconcile()
        self.assertTrue(result.checkpoint_damaged)
        self.assertTrue(result.torn_tail)
        self.assertEqual(self.only(result, OP1).status, "uncertain")

    def test_a_clean_store_is_not_flagged(self) -> None:
        self.open_one()
        result = self.reconcile()
        self.assertEqual((result.checkpoint_damaged, result.damaged_lines, result.torn_tail), (False, [], False))

    def test_a_refused_read_decides_nothing(self) -> None:
        self.open_one()
        before = self.lines()
        self.fake.logged_out()
        result = self.reconcile()
        out = self.only(result, OP1)
        self.assertEqual((out.status, out.reason), ("uncertain", "auth_expired"))
        self.assertEqual(self.lines(), before)
        self.assertEqual(self.open_ops(), [OP1])

    def test_a_page_in_another_project_decides_nothing(self) -> None:
        self.open_one()
        self.fake.project("someone-else")
        out = self.only(self.reconcile(), OP1)
        self.assertEqual((out.status, out.reason), ("uncertain", "wrong_project"))

    def test_a_grid_that_never_settles_decides_nothing(self) -> None:
        self.open_one()
        self.fake.never_in_sync()
        out = self.only(self.reconcile(), OP1)
        self.assertEqual((out.status, out.reason), ("uncertain", "not_in_sync"))
        self.assertEqual(self.open_ops(), [OP1])

    def test_an_incomplete_grid_decides_nothing(self) -> None:
        self.open_one()
        self.fake.expect_extra_rows(3)
        out = self.only(self.reconcile(), OP1)
        self.assertEqual((out.status, out.reason), ("uncertain", "incomplete_coverage"))

    def test_a_browser_that_is_gone_decides_nothing(self) -> None:
        self.open_one()

        class Gone(FakeBrowser):
            def reload(self) -> None:
                raise BrowserUnavailable("scripted")

        gone = Gone(SCOPE)
        out = self.only(self.reconcile(gone), OP1)
        self.assertEqual((out.status, out.reason), ("uncertain", "disconnected"))

    def test_an_unwritable_resolution_is_not_reported_as_decided(self) -> None:
        self.open_one()

        def boom(*args: Any, **kwargs: Any) -> Any:
            raise OSError("disk full")

        self.store.record = boom  # type: ignore[method-assign]
        out = self.only(self.reconcile(), OP1)
        self.assertEqual((out.status, out.reason, out.target_id), ("uncertain", "checkpoint_failed", "new-1"))
        self.assertEqual(self.open_ops(), [OP1])

    def test_it_holds_the_writer_lock(self) -> None:
        self.open_one()
        with self.store.writer(SCOPE.project_id):
            with self.assertRaises(WriterBusy):
                self.reconcile()

    def test_a_reconcile_result_is_a_valid_document(self) -> None:
        self.open_one()
        result = self.reconcile()
        self.assertEqual(parse_reconcile_result(dump_reconcile_result(result)), result)
        with self.assertRaises(ValidationError):
            ReconcileEntry.model_validate({"run_id": "r"})

    def test_it_needs_a_store(self) -> None:
        from t6.instagantt.worker import BrowserScheduleWorker

        with self.assertRaises(RuntimeError):
            BrowserScheduleWorker(self.fake).reconcile(SCOPE)


class ReplayTests(ReconcileTestCase):
    def writes_so_far(self) -> int:
        return len([c for c in self.fake.calls if c in WRITE_CALLS])

    def test_a_fully_verified_plan_replays_with_zero_writes_and_zero_creates(self) -> None:
        plan = plan_of([add("First", op=OP1), add("Second", ("2026-04-03", "2026-04-04"), op=OP2)], [edit("tsk-d", *D_EDIT)])
        first = self.apply(plan)
        self.assertEqual(set(o.status for o in first.outcomes), {"verified"})
        before = (self.writes_so_far(), len(self.fake.writes), len(self.fake.creates), self.fake.snapshot())
        self.restart()
        second = self.apply(plan)
        self.assertEqual((self.writes_so_far(), len(self.fake.writes), len(self.fake.creates), self.fake.snapshot()), before)
        self.assertEqual(self.fake.write_calls, before[0])
        self.assertEqual(
            self.statuses(second),
            {"edit-tsk-d": ("skipped_already_correct", None), OP1: ("verified", None), OP2: ("verified", None)},
        )
        self.assertEqual([(s.stage, s.status) for s in second.stages], [("edits", "complete"), ("additions", "complete")])
        replayed = self.addition(second, OP1)
        self.assertEqual((replayed.target_id, replayed.accepted), ("new-1", pair("2026-04-01", "2026-04-02")))
        assert replayed.read_back_evidence is not None
        self.assertEqual(replayed.read_back_evidence.reloaded, False)  # read from the page now, not written now

    def test_a_replayed_addition_is_recorded_under_the_new_run(self) -> None:
        plan = plan_of([add()])
        self.apply(plan)
        self.restart()
        self.apply(plan, run_id=lambda: "run-again")
        self.assertEqual([c.run_id for c in self.store.confirmed(SCOPE.project_id, plan["plan_digest"])], ["run-test", "run-again"])
        self.assertEqual(len(self.fake.creates), 1)

    def test_replay_after_reconcile_resolved_an_edit_does_not_edit_again(self) -> None:
        self.fake.disconnect_after_submit(landed=True)
        plan = plans.make_plan(SCOPE, [edit("tsk-d", *D_EDIT)])
        self.apply(plan)
        self.fake._disconnect_after_submit = None
        self.reconcile()
        writes = self.writes_so_far()
        replay = self.apply(plan)
        self.assertEqual(self.statuses(replay), {"edit-tsk-d": ("skipped_already_correct", None)})
        self.assertEqual(self.writes_so_far(), writes)

    def test_replay_after_reconcile_resolved_an_addition_does_not_create_again(self) -> None:
        self.fake.create_timeout(landed=True)
        plan = plan_of([add()])
        self.apply(plan)
        self.fake._create_timeout = None
        self.reconcile()
        creates = len(self.fake.create_calls)
        replay = self.apply(plan)
        out = self.addition(replay)
        self.assertEqual((out.status, out.target_id), ("verified", "new-1"))
        self.assertEqual(len(self.fake.create_calls), creates)
        self.assertEqual(len([k for k in self.fake.snapshot() if k.startswith("new-")]), 1)

    def test_a_checkpointed_target_that_is_gone_is_never_recreated(self) -> None:
        plan = plan_of([add()])
        self.apply(plan)
        self.fake.remove_task("new-1")
        self.restart()
        out = self.addition(self.apply(plan))
        self.assertEqual((out.status, out.reason), ("blocked", "stale_expectation"))
        self.assertEqual(len(self.fake.create_calls), 1)

    def test_a_checkpointed_target_with_other_values_is_not_trusted(self) -> None:
        plan = plan_of([add()])
        self.apply(plan)
        self.fake.teammate_edit("new-1", "2026-06-01", "2026-06-02")
        self.restart()
        out = self.addition(self.apply(plan))
        self.assertEqual((out.status, out.reason), ("blocked", "stale_expectation"))
        self.assertEqual(len(self.fake.create_calls), 1)

    def test_a_same_title_task_without_a_checkpoint_is_still_not_ours(self) -> None:
        self.fake.add_task("tsk-x", "New thing", "2026-04-01", "2026-04-02")
        out = self.addition(self.apply(plan_of([add()])))
        self.assertEqual((out.status, out.reason), ("blocked", "expected_absence_failed"))
        self.assertNoCreate()

    def test_the_checkpoint_is_for_the_same_operation_and_planned_values(self) -> None:
        self.apply(plan_of([add(op=OP1)]))
        self.restart()
        other = self.addition(self.apply(plan_of([add("New thing", ("2026-05-01", "2026-05-02"), op=OP1)])))
        self.assertEqual((other.status, other.reason), ("blocked", "stale_expectation"))  # same op, other dates: not the same ask
        self.assertEqual(len(self.fake.create_calls), 1)

    def test_nine_verified_edits_and_one_uncertain_edit_report_exactly_that(self) -> None:
        class TenthIsDisturbed(FakeBrowser):
            def confirm_due(self, task_id: str, due: str) -> None:
                if task_id == "t-10":
                    self.teammate_edit_after_confirm("t-10", "2026-04-20", "2026-04-21")  # a third value right after our commit
                super().confirm_due(task_id, due)

        fake = TenthIsDisturbed(SCOPE)
        for n in range(1, 11):
            fake.add_task(f"t-{n:02d}", f"Task {n}", f"2026-03-{n:02d}", f"2026-03-{n:02d}")
        edits = [edit(f"t-{n:02d}", (f"2026-03-{n:02d}",) * 2, (f"2026-05-{n:02d}",) * 2) for n in range(1, 11)]
        plan = plans.make_plan(SCOPE, edits, additions=[add()])
        result = self.apply(plan, fake)
        statuses = [o.status for o in result.outcomes if o.stage == "edits"]
        self.assertEqual(statuses, ["verified"] * 9 + ["uncertain"])
        self.assertEqual(self.addition(result).status, "not_attempted")
        self.assertEqual(self.addition(result).reason, "gate_not_met")
        self.assertEqual([(s.stage, s.status) for s in result.stages], [("edits", "incomplete"), ("additions", "not_attempted")])
        self.assertEqual(fake.creates, [])
        # replay: the nine are skipped as already correct, the tenth stays blocked on its third value; no write at all
        calls = fake.write_calls
        replay = self.apply(plan, fake)
        self.assertEqual([o.status for o in replay.outcomes if o.stage == "edits"], ["skipped_already_correct"] * 9 + ["blocked"])
        self.assertEqual(fake.write_calls, calls)


class MixedPlanEndToEndTests(ReconcileTestCase):
    """#696 'edits-first with a mixed plan', end to end on the fake."""

    EDITS = [
        edit("tsk-c", ("2026-03-01", "2026-03-01"), ("2026-03-09", "2026-03-09")),  # live already has the proposal
        edit("tsk-e", ("2026-03-18", "2026-03-19"), ("2026-03-20", "2026-03-21")),  # already has it
        edit("tsk-d", *D_EDIT),  # the one that goes wrong
    ]

    def additions(self) -> list[Any]:
        return [add("First new", op=OP1), add("Second new", ("2026-04-03", "2026-04-06"), op=OP2)]

    def titles(self) -> list[str]:
        return [v[0] for v in self.fake.snapshot().values()]

    def test_an_uncertain_edit_holds_the_additions_and_reconcile_then_resumption_completes_them_once(self) -> None:
        v1 = plans.make_plan(SCOPE, self.EDITS, additions=self.additions())
        self.fake.disconnect_after_submit(landed=True)
        first = self.apply(v1)
        self.assertEqual(
            self.statuses(first),
            {
                "edit-tsk-c": ("skipped_already_correct", None),
                "edit-tsk-e": ("skipped_already_correct", None),
                "edit-tsk-d": ("uncertain", "disconnected"),
                OP1: ("not_attempted", "gate_not_met"),
                OP2: ("not_attempted", "gate_not_met"),
            },
        )
        self.assertEqual(self.fake.creates, [])
        self.assertEqual(self.fake.create_calls, [])

        self.fake._disconnect_after_submit = None
        writes = self.fake.write_calls
        rec = self.reconcile()
        self.assertEqual(self.only(rec, "edit-tsk-d").status, "verified")
        self.assertEqual(self.fake.write_calls, writes)

        v2 = plans.make_plan(SCOPE, self.EDITS, additions=self.additions(), plan_version=2)
        self.assertNotEqual(v1["plan_digest"], v2["plan_digest"])
        second = self.apply(v2)
        self.assertEqual(
            self.statuses(second),
            {
                "edit-tsk-c": ("skipped_already_correct", None),
                "edit-tsk-e": ("skipped_already_correct", None),
                "edit-tsk-d": ("skipped_already_correct", None),
                OP1: ("verified", None),
                OP2: ("verified", None),
            },
        )
        self.assertEqual(len(self.fake.creates), 2)
        self.assertEqual(self.titles().count("First new"), 1)
        self.assertEqual(self.titles().count("Second new"), 1)
        self.assertEqual(second.plan_version, 2)
        # and once more: nothing is written, nothing is created
        writes, creates = self.fake.write_calls, len(self.fake.creates)
        third = self.apply(v2)
        self.assertEqual((self.fake.write_calls, len(self.fake.creates)), (writes, creates))
        self.assertEqual({o.status for o in third.outcomes if o.stage == "additions"}, {"verified"})

    def test_an_edit_that_stays_uncertain_is_dropped_by_the_revised_plan_and_the_additions_still_complete_once(self) -> None:
        v1 = plans.make_plan(SCOPE, self.EDITS, additions=self.additions())
        self.fake.teammate_edit_after_confirm("tsk-d", "2026-03-24", "2026-03-25")
        first = self.apply(v1)
        self.assertEqual(self.outcome(first, "tsk-d").status, "uncertain")
        self.assertEqual(self.fake.creates, [])

        rec = self.reconcile()
        self.assertEqual(self.only(rec, "edit-tsk-d").status, "uncertain")
        self.assertEqual(self.open_ops(), ["edit-tsk-d"])
        self.assertEqual(self.fake.creates, [])

        # the revised plan re-plans tsk-d as a conflict (not an edit) and keeps the additions
        v2 = plans.make_plan(SCOPE, self.EDITS[:2], additions=self.additions(), plan_version=2)
        second = self.apply(v2)
        self.assertEqual({o.status for o in second.outcomes}, {"skipped_already_correct", "verified"})
        self.assertEqual(len(self.fake.creates), 2)
        self.assertEqual(self.titles().count("First new"), 1)
        self.assertEqual(self.fake.dates("tsk-d"), ("2026-03-24", "2026-03-25"))  # the contested task was never touched again
        self.assertEqual(self.open_ops(), ["edit-tsk-d"])  # still reported until a human resolves it

    def test_a_create_that_timed_out_is_reconciled_and_the_resumed_plan_creates_no_duplicate(self) -> None:
        plan = plan_of(self.additions())
        self.fake.create_timeout(landed=True)
        first = self.apply(plan)
        self.assertEqual(self.statuses(first), {OP1: ("uncertain", "disconnected"), OP2: ("not_attempted", None)})
        self.fake._create_timeout = None
        self.assertEqual(self.only(self.reconcile(), OP1).status, "verified")
        resumed = self.apply(plans.make_plan(SCOPE, [], additions=self.additions(), plan_version=2))
        self.assertEqual(self.statuses(resumed), {OP1: ("verified", None), OP2: ("verified", None)})
        self.assertEqual(len(self.fake.creates), 2)
        self.assertEqual(self.titles().count("First new"), 1)
        self.assertEqual(self.fake.create_calls[1][0], OP2)  # the second create call is the second addition, not a retry of the first



class FakeSessionTests(ReconcileTestCase):
    def test_reopen_drops_an_unsaved_creation_and_an_open_picker_and_is_not_a_write(self) -> None:
        self.fake.drop_create_on_reload()
        self.apply(plan_of([add()]))
        self.assertEqual(self.fake.write_calls, 1)
        self.fake.reopen()
        self.assertNotIn("new-1", self.fake.snapshot())
        self.assertEqual(self.fake.write_calls, 1)
        self.assertEqual(self.fake.calls[-1], "reopen")

    def test_write_calls_count_submits_only(self) -> None:
        self.apply(plans.make_plan(SCOPE, [edit("tsk-d", *D_EDIT)]))
        self.assertEqual(self.fake.write_calls, 2)  # Start choice and Due confirmation


class CheckpointStoreTests(ReconcileTestCase):
    def test_a_resolution_closes_an_attempt_and_is_not_a_confirmed_outcome(self) -> None:
        self.fake.create_timeout(landed=False)
        self.apply(plan_of([add()]))
        (attempt,) = self.store.unresolved_attempts(SCOPE.project_id)
        self.store.record_resolution(project_id=SCOPE.project_id, attempt=attempt, resolved_by="reconcile-x")
        self.assertEqual(self.store.unresolved_attempts(SCOPE.project_id), [])
        self.assertEqual(self.store.read(SCOPE.project_id), [])
        self.assertEqual(self.store.damaged_lines(SCOPE.project_id), [])  # a known kind, not damage
        self.assertIsNone(self.store.verified_outcome(SCOPE.project_id, OP1))

    def test_a_later_attempt_reopens_an_operation_and_voids_an_older_confirmation(self) -> None:
        self.apply(plan_of([add()]))
        self.assertIsNotNone(self.store.verified_outcome(SCOPE.project_id, OP1))
        self.store.record_attempt(
            project_id=SCOPE.project_id, run_id="run-2", plan_id="plan-0123456789abcdef", plan_version=1, plan_digest="b" * 64,
            operation_id=OP1, stage="additions", title="New thing", proposed=pair("2026-04-01", "2026-04-02"),
        )
        self.assertIsNone(self.store.verified_outcome(SCOPE.project_id, OP1))
        self.assertEqual([a.operation_id for a in self.store.unresolved_attempts(SCOPE.project_id)], [OP1])

    def test_an_attempt_line_from_before_824_still_reads(self) -> None:
        path = self.store._dir / f"{SCOPE.project_id}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        old = {
            "schema_version": "ApplyCheckpoint/v1", "kind": "attempt", "run_id": "r", "plan_id": "p", "plan_version": 1,
            "plan_digest": "c" * 64, "operation_id": OP1, "stage": "additions", "target_task_id": None, "title": "T",
            "expected_live": None, "proposed": {"start": "2026-04-01", "due": "2026-04-02"}, "recorded_at": "2026-12-01T09:00:00Z",
        }
        path.write_text(json.dumps(old) + "\n")
        (attempt,) = self.store.unresolved_attempts(SCOPE.project_id)
        self.assertEqual((attempt.known_task_ids, attempt.after_task_id), (None, None))
