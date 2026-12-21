"""The additions stage of apply (#823), against `FakeBrowser`. No browser, no network."""

from __future__ import annotations

import json
from typing import Any

from t6.integrations.instagantt import testing_plans as plans
from t6.integrations.instagantt.browser import BrowserUnavailable
from t6.integrations.instagantt.checkpoint import CheckpointStore, WriterBusy
from t6.integrations.instagantt.live import ApplyResult, Outcome, dump_apply_result, parse_apply_result
from t6.integrations.instagantt.testing import FakeBrowser, SimulatedCrash
from test_instagantt_apply_edits import APPROVAL, SCOPE, ApplyTestCase, edit, pair, project

OP1, OP2, OP3 = "add-00000000000000a1", "add-00000000000000a2", "add-00000000000000a3"
D_EDIT = (("2026-03-10", "2026-03-14"), ("2026-03-17", "2026-03-21"))


def add(title: str = "New thing", dates: tuple[str, str] = ("2026-04-01", "2026-04-02"), op: str = OP1, after: str | None = None):  # type: ignore[no-untyped-def]
    return plans.addition(title, dates, after=after, operation_id=op)


def plan_of(additions: list[Any], edits: list[Any] | None = None) -> dict[str, Any]:
    return plans.make_plan(SCOPE, edits or [], additions=additions)


class AdditionsTestCase(ApplyTestCase):
    def addition(self, result: ApplyResult, op: str = OP1) -> Outcome:
        (found,) = [o for o in result.outcomes if o.operation_id == op]
        return found

    def statuses(self, result: ApplyResult) -> dict[str, tuple[str, str | None]]:
        return {o.operation_id: (o.status, o.reason) for o in result.outcomes}

    def assertNoCreate(self, fake: FakeBrowser | None = None) -> None:
        fake = fake or self.fake
        self.assertEqual(fake.create_calls, [])
        self.assertEqual(fake.creates, [])

    def restart(self) -> None:
        """A new worker over the same page and the same store directory, as after a crash."""
        self.store = CheckpointStore(self.store._dir)


class VerifiedAdditionTests(AdditionsTestCase):
    def test_mixed_plan_runs_edits_then_additions_one_at_a_time_in_plan_order(self) -> None:
        plan = plan_of([add("First new", op=OP1), add("Second new", ("2026-04-03", "2026-04-06"), op=OP2)], [edit("tsk-d", *D_EDIT)])
        before = self.fake.snapshot()
        result = self.apply(plan)
        self.assertEqual(
            self.statuses(result),
            {"edit-tsk-d": ("verified", None), OP1: ("verified", None), OP2: ("verified", None)},
        )
        first, second = self.addition(result, OP1), self.addition(result, OP2)
        self.assertEqual((first.target_id, first.accepted), ("new-1", pair("2026-04-01", "2026-04-02")))
        self.assertEqual((second.target_id, second.accepted), ("new-2", pair("2026-04-03", "2026-04-06")))
        for out in (first, second):
            self.assertEqual((out.stage, out.read_back_evidence.reloaded, out.read_back_evidence.in_sync), ("additions", True, True))  # type: ignore[union-attr]
        self.assertEqual([c[:2] for c in self.fake.create_calls], [(OP1, "First new"), (OP2, "Second new")])
        self.assertEqual([(s.stage, s.status) for s in result.stages], [("edits", "complete"), ("additions", "complete")])
        # only the two planned rows are new, and the edit's row changed; nothing else did
        after = self.fake.snapshot()
        self.assertEqual({k: v for k, v in after.items() if k not in ("new-1", "new-2")}, {**before, "tsk-d": ("Multi-day", "2026-03-17", "2026-03-21")})
        self.assertEqual((after["new-1"], after["new-2"]), (("First new", "2026-04-01", "2026-04-02"), ("Second new", "2026-04-03", "2026-04-06")))

    def test_already_correct_edits_open_the_gate_too(self) -> None:
        plan = plan_of([add()], [edit("tsk-c", ("2026-03-01", "2026-03-01"), ("2026-03-09", "2026-03-09"))])
        result = self.apply(plan)
        self.assertEqual(self.statuses(result), {"edit-tsk-c": ("skipped_already_correct", None), OP1: ("verified", None)})

    def test_an_additions_only_plan_runs_when_the_run_is_allowed(self) -> None:
        result = self.apply(plan_of([add()]))
        self.assertEqual(self.addition(result).status, "verified")
        self.assertEqual([(s.stage, s.status) for s in result.stages], [("edits", "complete"), ("additions", "complete")])

    def test_each_creation_is_checkpointed_with_its_assigned_id_and_attempted_before_it_is_submitted(self) -> None:
        class Spy(CheckpointStore):
            def record_attempt(inner, **kwargs: Any):  # type: ignore[no-untyped-def]
                self.fake.calls.append(f"ATTEMPT {kwargs['operation_id']}")
                return super().record_attempt(**kwargs)

        self.store = Spy(self.store._dir)
        plan = plan_of([add("A", op=OP1), add("B", op=OP2)])
        self.apply(plan)
        calls = self.fake.calls
        self.assertLess(calls.index(f"ATTEMPT {OP1}"), calls.index("create_task"))
        self.assertLess(calls.index("create_task"), calls.index(f"ATTEMPT {OP2}"))  # one at a time: B's intent after A's creation
        lines = [json.loads(x) for x in (self.store._dir / f"{SCOPE.project_id}.jsonl").read_text().splitlines()]
        self.assertEqual([(x["kind"], x["operation_id"]) for x in lines], [("attempt", OP1), ("outcome", OP1), ("attempt", OP2), ("outcome", OP2)])
        attempt = lines[0]
        self.assertEqual(
            (attempt["stage"], attempt["target_task_id"], attempt["title"], attempt["expected_live"], attempt["proposed"], attempt["run_id"]),
            ("additions", None, "A", None, {"due": "2026-04-02", "start": "2026-04-01"}, "run-test"),
        )
        self.assertEqual((lines[1]["stage"], lines[1]["status"], lines[1]["target_id"]), ("additions", "verified", "new-1"))
        self.assertEqual(self.store.unresolved_attempts(SCOPE.project_id), [])

    def test_a_placement_after_a_task_puts_the_new_row_right_after_it(self) -> None:
        result = self.apply(plan_of([add("After C", after="tsk-c")]))
        self.assertEqual(self.addition(result).status, "verified")
        ids = list(self.fake.snapshot())
        self.assertEqual(ids[ids.index("tsk-c") + 1], "new-1")

    def test_the_result_is_a_valid_apply_result(self) -> None:
        result = self.apply(plan_of([add()]))
        self.assertEqual(parse_apply_result(dump_apply_result(result)), result)


class GateTests(AdditionsTestCase):
    def assertGated(self, result: ApplyResult, *ops: str) -> None:
        for op in ops:
            out = self.addition(result, op)
            self.assertEqual((out.status, out.reason), ("not_attempted", "gate_not_met"))
        self.assertNoCreate()
        self.assertNotIn("additions", {a.stage for a in self.store.attempts(SCOPE.project_id)})
        self.assertEqual(result.stages[1].status, "not_attempted")

    def test_one_blocked_edit_means_no_addition_is_attempted(self) -> None:
        plan = plan_of([add(op=OP1), add("Two", op=OP2)], [edit("tsk-d", *D_EDIT), edit("tsk-e", ("2026-03-01", "2026-03-01"), ("2026-03-30", "2026-03-30"))])
        result = self.apply(plan)
        self.assertEqual(self.outcome(result, "tsk-e").reason, "stale_expectation")
        self.assertGated(result, OP1, OP2)
        self.assertEqual(self.fake.dates("tsk-d"), ("2026-03-17", "2026-03-21"))  # the verified edit stays

    def test_an_uncertain_edit_gates_the_additions(self) -> None:
        self.fake.teammate_edit_after_confirm("tsk-d", "2026-03-30", "2026-03-31")
        result = self.apply(plan_of([add()], [edit("tsk-d", *D_EDIT)]))
        self.assertEqual(self.outcome(result, "tsk-d").status, "uncertain")
        self.assertGated(result, OP1)

    def test_a_failed_edit_gates_the_additions(self) -> None:
        self.fake.lose_write()
        result = self.apply(plan_of([add()], [edit("tsk-d", *D_EDIT)]))
        self.assertEqual(self.outcome(result, "tsk-d").status, "failed")
        self.assertGated(result, OP1)

    def test_a_not_attempted_edit_gates_the_additions(self) -> None:
        self.fake.never_in_sync()
        plan = plan_of([add()], [edit("tsk-d", *D_EDIT), edit("tsk-c", ("2026-03-01", "2026-03-01"), ("2026-03-09", "2026-03-09"))])
        result = self.apply(plan)
        self.assertGated(result, OP1)

    def test_a_disconnected_edit_stage_gates_the_additions(self) -> None:
        self.fake.disconnect_after_submit(landed=True)
        result = self.apply(plan_of([add()], [edit("tsk-d", *D_EDIT)]))
        self.assertEqual(self.outcome(result, "tsk-d").status, "uncertain")
        self.assertGated(result, OP1)

    def test_a_gate_that_is_not_met_explains_itself_in_the_result(self) -> None:
        result = self.apply(plan_of([add()], [edit("tsk-e", ("2026-03-01", "2026-03-01"), ("2026-03-30", "2026-03-30"))]))
        self.assertEqual(dump_apply_result(result)["outcomes"][1]["reason"], "gate_not_met")

    def test_an_invalid_approval_or_unlisted_project_creates_nothing(self) -> None:
        self.approvals.valid = False
        result = self.apply(plan_of([add()]))
        self.assertEqual(self.addition(result).status, "not_attempted")
        self.assertEqual(self.fake.calls, [])
        self.approvals.valid = True
        result = self.apply(plan_of([add()]), writable_projects=set())
        self.assertEqual(self.addition(result).status, "not_attempted")
        self.assertEqual(self.fake.calls, [])


class ExpectedAbsenceTests(AdditionsTestCase):
    def test_a_same_title_task_blocks_the_creation_and_writes_no_attempt(self) -> None:
        result = self.apply(plan_of([add("Other", op=OP1)]))  # tsk-e is titled "Other"
        out = self.addition(result)
        self.assertEqual((out.status, out.reason, out.target_id), ("blocked", "expected_absence_failed", None))
        self.assertNoCreate()
        self.assertEqual(self.store.attempts(SCOPE.project_id), [])

    def test_the_comparison_ignores_case_and_spacing(self) -> None:
        result = self.apply(plan_of([add("  other ", op=OP1)]))
        self.assertEqual(self.addition(result).reason, "expected_absence_failed")
        self.assertNoCreate()

    def test_a_block_stops_the_stage_so_later_additions_are_not_attempted(self) -> None:
        result = self.apply(plan_of([add("Other", op=OP1), add("Fine", op=OP2)]))
        self.assertEqual(self.statuses(result), {OP1: ("blocked", "expected_absence_failed"), OP2: ("not_attempted", None)})
        self.assertNoCreate()
        self.assertEqual(result.stages[1].status, "incomplete")

    def test_replaying_a_plan_whose_addition_was_verified_creates_nothing_more(self) -> None:
        plan = plan_of([add()])
        self.apply(plan)
        self.restart()
        result = self.apply(plan)
        out = self.addition(result)
        self.assertEqual((out.status, out.target_id), ("verified", "new-1"))  # from the checkpointed ID, still on the page (#824)
        self.assertEqual(len(self.fake.creates), 1)
        self.assertEqual(len(self.fake.snapshot()), 9)

    def test_an_unsupported_placement_is_blocked_before_any_attempt_is_written(self) -> None:
        self.fake.unsupported_placement()
        result = self.apply(plan_of([add(after="tsk-c"), add("Later", op=OP2)]))
        out = self.addition(result)
        self.assertEqual((out.status, out.reason), ("blocked", "unsupported_placement"))
        self.assertEqual(self.addition(result, OP2).status, "not_attempted")
        self.assertEqual(self.store.attempts(SCOPE.project_id), [])  # no open attempt left behind
        self.assertEqual(self.store.unresolved_attempts(SCOPE.project_id), [])
        self.assertNoCreate()

    def test_a_supported_end_of_project_placement_is_unaffected(self) -> None:
        self.fake.unsupported_placement()
        self.assertEqual(self.addition(self.apply(plan_of([add()]))).status, "verified")

    def test_a_damaged_checkpoint_line_blocks_the_additions_before_any_write(self) -> None:
        path = self.store._dir / f"{SCOPE.project_id}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"{garbled\n")
        result = self.apply(plan_of([add(), add("Two", op=OP2)]))
        out = self.addition(result)
        self.assertEqual((out.status, out.reason), ("blocked", "checkpoint_failed"))
        self.assertEqual(self.addition(result, OP2).status, "not_attempted")
        self.assertNoCreate()
        self.assertEqual(self.store.attempts(SCOPE.project_id), [])

    def test_a_torn_checkpoint_tail_blocks_the_additions_too(self) -> None:
        path = self.store._dir / f"{SCOPE.project_id}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'{"kind":"attempt"')
        out = self.addition(self.apply(plan_of([add()])))
        self.assertEqual((out.status, out.reason), ("blocked", "checkpoint_failed"))
        self.assertNoCreate()

    def test_the_attempt_line_records_the_placement_and_the_tasks_present_before(self) -> None:
        self.fake.create_timeout(landed=False)
        self.apply(plan_of([add(after="tsk-c")]))
        (attempt,) = self.store.attempts(SCOPE.project_id)
        self.assertEqual(attempt.after_task_id, "tsk-c")
        self.assertEqual(attempt.known_task_ids, ["tsk-a", "tsk-b", "tsk-c", "tsk-d", "tsk-e", "tsk-p", "tsk-k1", "tsk-k2"])

    def test_a_missing_placement_task_blocks_before_any_attempt(self) -> None:
        result = self.apply(plan_of([add(after="tsk-gone")]))
        self.assertEqual((self.addition(result).status, self.addition(result).reason), ("blocked", "incomplete_coverage"))
        self.assertNoCreate()
        self.assertEqual(self.store.attempts(SCOPE.project_id), [])


class UncertainCreationTests(AdditionsTestCase):
    def assertHalted(self, result: ApplyResult, first: str = OP1, rest: tuple[str, ...] = (OP2,)) -> None:
        for op in rest:
            self.assertEqual((self.addition(result, op).status, self.addition(result, op).reason), ("not_attempted", None))
        self.assertEqual(len(self.fake.create_calls), 1)  # no second submit in the same run

    def test_a_timeout_where_the_task_exists_is_uncertain_and_not_retried(self) -> None:
        self.fake.create_timeout(landed=True)
        result = self.apply(plan_of([add(op=OP1), add("Two", op=OP2)]))
        out = self.addition(result)
        self.assertEqual((out.status, out.reason), ("uncertain", "disconnected"))
        self.assertHalted(result)
        self.assertEqual(len(self.fake.creates), 1)
        (attempt,) = self.store.unresolved_attempts(SCOPE.project_id)  # the intent is on disk, the outcome is not
        self.assertEqual((attempt.operation_id, attempt.stage, attempt.title), (OP1, "additions", "New thing"))
        self.assertEqual(self.store.read(SCOPE.project_id), [])

    def test_a_timeout_where_no_task_was_created_is_uncertain_and_not_retried(self) -> None:
        self.fake.create_timeout(landed=False)
        result = self.apply(plan_of([add(op=OP1), add("Two", op=OP2)]))
        self.assertEqual((self.addition(result).status, self.addition(result).reason), ("uncertain", "disconnected"))
        self.assertHalted(result)
        self.assertEqual(self.fake.creates, [])
        self.assertEqual(len(self.store.attempts(SCOPE.project_id)), 1)

    def test_a_lost_create_is_uncertain_not_unique_and_halts(self) -> None:
        self.fake.lose_create()
        result = self.apply(plan_of([add(op=OP1), add("Two", op=OP2)]))
        self.assertEqual((self.addition(result).status, self.addition(result).reason), ("uncertain", "target_not_unique"))
        self.assertHalted(result)

    def test_a_creation_that_vanishes_on_reload_is_uncertain(self) -> None:
        self.fake.drop_create_on_reload()
        result = self.apply(plan_of([add()]))
        self.assertEqual((self.addition(result).status, self.addition(result).reason), ("uncertain", "target_not_unique"))

    def test_two_new_tasks_are_not_one_proven_target(self) -> None:
        self.fake.teammate_creates_on_create("New thing", "2026-04-01", "2026-04-02")
        result = self.apply(plan_of([add(op=OP1), add("Two", op=OP2)]))
        out = self.addition(result)
        self.assertEqual((out.status, out.reason, out.target_id), ("uncertain", "target_not_unique", None))
        self.assertHalted(result)

    def test_a_retry_after_a_timeout_never_creates_again(self) -> None:
        self.fake.create_timeout(landed=True)
        plan = plan_of([add()])
        self.apply(plan)
        self.fake.clear_faults()
        self.fake._create_timeout = None
        self.restart()
        result = self.apply(plan)
        out = self.addition(result)
        self.assertEqual((out.status, out.reason), ("uncertain", "uncertain_save"))
        self.assertEqual(len(self.fake.create_calls), 1)  # still only the first submit
        self.assertEqual(len([k for k in self.fake.snapshot() if k.startswith("new-")]), 1)  # zero duplicates

    def test_a_retry_after_a_timeout_that_created_nothing_does_not_create_either(self) -> None:
        self.fake.create_timeout(landed=False)
        plan = plan_of([add()])
        self.apply(plan)
        self.fake._create_timeout = None
        result = self.apply(plan)
        self.assertEqual((self.addition(result).status, self.addition(result).reason), ("uncertain", "uncertain_save"))
        self.assertEqual(len(self.fake.create_calls), 1)  # left for reconcile (#824), not retried on a name or a date

    def test_a_crash_after_the_submit_leaves_an_attempt_and_a_new_worker_does_not_submit_again(self) -> None:
        self.fake.crash_after_create(landed=True)
        plan = plan_of([add()])
        with self.assertRaises(SimulatedCrash):
            self.apply(plan)
        self.assertEqual([a.operation_id for a in self.store.unresolved_attempts(SCOPE.project_id)], [OP1])
        self.fake._crash_after_create = None
        self.restart()
        result = self.apply(plan)  # the lock was released by the crash
        self.assertEqual((self.addition(result).status, self.addition(result).reason), ("uncertain", "uncertain_save"))
        self.assertEqual(len(self.fake.create_calls), 1)
        self.assertEqual([k for k in self.fake.snapshot() if k.startswith("new-")], ["new-1"])

    def test_a_crash_between_the_attempt_and_the_submit_is_not_resubmitted_blind(self) -> None:
        self.fake.crash_before_create()
        plan = plan_of([add()])
        with self.assertRaises(SimulatedCrash):
            self.apply(plan)
        self.assertEqual(self.fake.creates, [])
        self.fake._crash_before_create = False
        self.restart()
        result = self.apply(plan)
        self.assertEqual((self.addition(result).status, self.addition(result).reason), ("uncertain", "uncertain_save"))
        self.assertEqual(len(self.fake.create_calls), 1)
        self.assertEqual(self.fake.creates, [])

    def test_a_resolved_attempt_does_not_block_a_later_unrelated_operation(self) -> None:
        self.apply(plan_of([add("One", op=OP1)]))
        self.restart()
        result = self.apply(plan_of([add("Two", op=OP2)]))
        self.assertEqual(self.addition(result, OP2).status, "verified")

    def test_an_unreadable_checkpoint_file_is_not_a_license_to_create(self) -> None:
        path = self.store._dir / f"{SCOPE.project_id}.jsonl"
        path.mkdir(parents=True)  # reading it raises OSError
        result = self.apply(plan_of([add()]))
        out = self.addition(result)
        self.assertEqual((out.status, out.reason), ("blocked", "checkpoint_failed"))
        self.assertNoCreate()


class ReadBackJudgementTests(AdditionsTestCase):
    def test_a_created_row_in_the_wrong_place_is_uncertain_with_its_id(self) -> None:
        self.fake.create_misplaced()
        result = self.apply(plan_of([add(after="tsk-c")]))
        out = self.addition(result)
        self.assertEqual((out.status, out.reason, out.target_id), ("uncertain", "verification_failed", "new-1"))
        self.assertIsNone(out.accepted)

    def test_a_row_saved_with_other_dates_is_uncertain_with_its_id(self) -> None:
        self.fake.create_with_dates("2026-05-01", "2026-05-02")
        out = self.addition(self.apply(plan_of([add()])))
        self.assertEqual((out.status, out.reason, out.target_id), ("uncertain", "verification_failed", "new-1"))

    def test_a_creation_that_moved_an_unrelated_task_is_not_verified(self) -> None:
        original = self.fake.create_task

        def create_and_move(*args: Any) -> None:
            original(*args)
            self.fake.teammate_edit("tsk-e", "2026-06-01", "2026-06-02")

        setattr(self.fake, "create_task", create_and_move)
        out = self.addition(self.apply(plan_of([add()])))
        self.assertEqual((out.status, out.reason), ("uncertain", "unexpected_cascade"))

    def test_a_task_renamed_during_the_creation_is_not_verified(self) -> None:
        original = self.fake.create_task

        def create_and_rename(*args: Any) -> None:
            original(*args)
            self.fake._row("tsk-e").title = "Renamed"

        setattr(self.fake, "create_task", create_and_rename)
        out = self.addition(self.apply(plan_of([add()])))
        self.assertEqual((out.status, out.reason), ("uncertain", "verification_failed"))

    def test_a_save_that_never_reaches_in_sync_is_uncertain_and_halts(self) -> None:
        original = self.fake.create_task

        def create_then_hang(*args: Any) -> None:
            original(*args)
            self.fake.never_in_sync()

        setattr(self.fake, "create_task", create_then_hang)
        result = self.apply(plan_of([add(op=OP1), add("Two", op=OP2)]))
        self.assertEqual((self.addition(result).status, self.addition(result).reason), ("uncertain", "not_in_sync"))
        self.assertEqual(self.addition(result, OP2).status, "not_attempted")

    def test_a_slow_save_is_waited_for(self) -> None:
        self.fake.syncing_for(2)
        self.assertEqual(self.addition(self.apply(plan_of([add()]))).status, "verified")

    def test_a_browser_that_goes_away_before_the_submit_is_blocked_and_halts(self) -> None:
        class Gone(FakeBrowser):
            def page_state(self):  # type: ignore[no-untyped-def]
                raise BrowserUnavailable("gone")

        fake = Gone(SCOPE)
        result = self.apply(plan_of([add(op=OP1), add("Two", op=OP2)]), fake)
        self.assertEqual((self.addition(result).status, self.addition(result).reason), ("blocked", "disconnected"))
        self.assertEqual(self.addition(result, OP2).status, "not_attempted")
        self.assertNoCreate(fake)

    def test_a_syncing_page_is_not_trusted_for_the_pre_read(self) -> None:
        self.fake.never_in_sync()
        result = self.apply(plan_of([add()]))
        self.assertEqual((self.addition(result).status, self.addition(result).reason), ("blocked", "not_in_sync"))
        self.assertNoCreate()

    def test_an_incomplete_grid_creates_nothing(self) -> None:
        for fake in (project().expect_extra_rows(1), project().unknown_row_count(), project().editor_open()):
            result = self.apply(plan_of([add()]), fake)
            self.assertEqual((self.addition(result).status, self.addition(result).reason), ("blocked", "incomplete_coverage"))
            self.assertNoCreate(fake)


class CheckpointFailureTests(AdditionsTestCase):
    def test_an_attempt_that_cannot_be_written_means_no_create(self) -> None:
        class NoAttempts(CheckpointStore):
            def record_attempt(self, **kwargs: Any):  # type: ignore[no-untyped-def]
                raise OSError("disk full")

        self.store = NoAttempts(self.store._dir)
        result = self.apply(plan_of([add(op=OP1), add("Two", op=OP2)]))
        self.assertEqual((self.addition(result).status, self.addition(result).reason), ("blocked", "checkpoint_failed"))
        self.assertEqual(self.addition(result, OP2).status, "not_attempted")
        self.assertNoCreate()

    def test_an_outcome_that_cannot_be_written_is_uncertain_and_a_rerun_creates_nothing(self) -> None:
        class NoOutcomes(CheckpointStore):
            def record(self, **kwargs: Any):  # type: ignore[no-untyped-def]
                raise OSError("disk full")

        good = self.store
        self.store = NoOutcomes(good._dir)
        plan = plan_of([add(op=OP1), add("Two", op=OP2)])
        result = self.apply(plan)
        out = self.addition(result)
        self.assertEqual((out.status, out.reason, out.target_id), ("uncertain", "checkpoint_failed", "new-1"))
        self.assertEqual(self.addition(result, OP2).status, "not_attempted")
        self.store = good
        again = self.apply(plan)
        self.assertEqual((self.addition(again).status, self.addition(again).reason), ("uncertain", "uncertain_save"))
        self.assertEqual(len(self.fake.creates), 1)


class WriterLockTests(AdditionsTestCase):
    def test_additions_run_inside_the_writer_lock_of_the_edits(self) -> None:
        seen: list[bool] = []
        original = self.fake.create_task

        def check_locked(*args: Any) -> None:
            try:
                with self.store.writer(SCOPE.project_id):
                    seen.append(False)
            except WriterBusy:
                seen.append(True)
            original(*args)

        setattr(self.fake, "create_task", check_locked)
        self.apply(plan_of([add()], [edit("tsk-d", *D_EDIT)]))
        self.assertEqual(seen, [True])


class FakeBrowserCreateTests(AdditionsTestCase):
    def test_assigned_ids_are_unique_and_never_a_row_number(self) -> None:
        fake = FakeBrowser(SCOPE).add_task("new-1", "Taken", "2026-03-01", "2026-03-02")
        fake.create_task("op-a", "A", "2026-04-01", "2026-04-02", None)
        fake.create_task("op-b", "B", "2026-04-01", "2026-04-02", None)
        self.assertEqual(list(fake.snapshot()), ["new-1", "new-2", "new-3"])
        self.assertEqual(fake.creates, [("op-a", "new-2"), ("op-b", "new-3")])

    def test_after_a_task_and_at_the_end(self) -> None:
        fake = project()
        fake.create_task("op-a", "A", "2026-04-01", "2026-04-02", "tsk-a")
        fake.create_task("op-b", "B", "2026-04-01", "2026-04-02", None)
        ids = list(fake.snapshot())
        self.assertEqual((ids[1], ids[-1]), ("new-1", "new-2"))
        self.assertEqual(fake.dates("new-1"), ("2026-04-01", "2026-04-02"))

    def test_timeout_and_lost_create_scripts(self) -> None:
        fake = project().create_timeout(landed=False)
        with self.assertRaises(BrowserUnavailable):
            fake.create_task("op-a", "A", "2026-04-01", "2026-04-02", None)
        self.assertEqual(fake.creates, [])
        fake = project().create_timeout(landed=True)
        with self.assertRaises(BrowserUnavailable):
            fake.create_task("op-a", "A", "2026-04-01", "2026-04-02", None)
        self.assertEqual(len(fake.creates), 1)
        fake = project().lose_create()
        fake.create_task("op-a", "A", "2026-04-01", "2026-04-02", None)
        self.assertEqual((fake.creates, len(fake.create_calls)), ([], 1))

    def test_reload_drops_an_unsaved_creation(self) -> None:
        fake = project().drop_create_on_reload()
        fake.create_task("op-a", "A", "2026-04-01", "2026-04-02", None)
        self.assertIn("new-1", fake.snapshot())
        fake.reload()
        self.assertNotIn("new-1", fake.snapshot())
