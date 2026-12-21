from __future__ import annotations

import copy
import json
import unittest
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from t6.integrations.instagantt.live import (
    ApplyResult,
    LiveScheduleSnapshot,
    ScheduleWorker,
    TargetScope,
    Task,
    WorkerDisconnected,
    WorkerRefusal,
    apply_result_json_schema,
    dump_apply_result,
    dump_live_snapshot,
    live_snapshot_json_schema,
    parse_apply_result,
    parse_live_snapshot,
)
from t6.integrations.instagantt.testing import FakeScheduleWorker

FIXTURES = Path(__file__).parent / "fixtures" / "instagantt"
ALL_STATUSES = {"verified", "skipped_already_correct", "blocked", "failed", "not_attempted", "uncertain"}


def load(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text())


class SnapshotFixtureTests(unittest.TestCase):
    def test_fixtures_round_trip(self) -> None:
        for name in ("live_snapshot.v1.json", "live_snapshot.partial.v1.json"):
            parsed = parse_live_snapshot(load(name))
            self.assertEqual(dump_live_snapshot(parsed), load(name))
            self.assertEqual(parse_live_snapshot(json.dumps(dump_live_snapshot(parsed))), parsed)

    def test_parses_from_text(self) -> None:
        parsed = parse_live_snapshot((FIXTURES / "live_snapshot.v1.json").read_text())
        self.assertEqual(parsed.schema_version, "LiveScheduleSnapshot/v1")

    def test_partial_is_valid_but_not_usable_for_apply(self) -> None:
        self.assertTrue(parse_live_snapshot(load("live_snapshot.v1.json")).usable_for_apply)
        self.assertFalse(parse_live_snapshot(load("live_snapshot.partial.v1.json")).usable_for_apply)

    def test_scope_request_fixture_parses(self) -> None:
        self.assertEqual(TargetScope.model_validate(load("scope.request.v1.json")).project_id, "proj-synthetic-1")

    def test_committed_schemas_match_the_models(self) -> None:
        self.assertEqual(load("live_snapshot.schema.v1.json"), live_snapshot_json_schema())
        self.assertEqual(load("apply_result.schema.v1.json"), apply_result_json_schema())


class SnapshotValidationTests(unittest.TestCase):
    def rejects(self, mutate: Any) -> None:
        data = copy.deepcopy(load("live_snapshot.v1.json"))
        mutate(data)
        with self.assertRaises(ValidationError):
            parse_live_snapshot(data)

    def test_datetime_string_is_rejected(self) -> None:
        self.rejects(lambda d: d["tasks"][0].update(start="2026-03-02T00:00:00Z"))
        self.rejects(lambda d: d["tasks"][0].update(due="2026-03-06 10:00"))

    def test_impossible_or_reversed_dates_are_rejected(self) -> None:
        self.rejects(lambda d: d["tasks"][0].update(start="2026-02-30"))
        self.rejects(lambda d: d["tasks"][0].update(start="2026-03-07"))

    def test_missing_task_id_is_rejected(self) -> None:
        self.rejects(lambda d: d["tasks"][0].pop("task_id"))
        self.rejects(lambda d: d["tasks"][0].update(task_id=""))
        self.rejects(lambda d: d["watched"][0].update(related_task_id=""))

    def test_row_number_is_not_an_id(self) -> None:
        for value in ("3", "17", "row-3", "Row 3", "row_12", "row#4"):
            self.rejects(lambda d, v=value: d["tasks"][0].update(task_id=v))

    def test_duplicate_task_ids_are_rejected(self) -> None:
        self.rejects(lambda d: d["tasks"][1].update(task_id="tsk-a1"))

    def test_unscheduled_must_have_null_dates_and_scheduled_needs_both(self) -> None:
        self.rejects(lambda d: d["tasks"][3].update(start="2026-03-02"))
        self.rejects(lambda d: d["tasks"][0].update(due=None))
        self.rejects(lambda d: d["tasks"][0].update(start=None, due=None))

    def test_complete_coverage_needs_all_rows(self) -> None:
        self.rejects(lambda d: d["coverage"].update(rows_expected=5))

    def test_other_schema_version_and_unknown_field_are_rejected(self) -> None:
        self.rejects(lambda d: d.update(schema_version="LiveScheduleSnapshot/v2"))
        self.rejects(lambda d: d["tasks"][0].update(row=1))
        self.rejects(lambda d: d.update(command="click"))

    def test_unscheduled_differs_from_a_dated_task(self) -> None:
        unscheduled = Task(task_id="t-1", title="Mix", unscheduled=True)
        dated = Task(task_id="t-1", title="Mix", start="2026-03-02", due="2026-03-02")
        self.assertNotEqual(unscheduled, dated)
        self.assertTrue(unscheduled.unscheduled)
        self.assertIsNone(unscheduled.start)

    def test_duplicate_titles_and_calendar_rollover_pass_through(self) -> None:
        snap = parse_live_snapshot(load("live_snapshot.v1.json"))
        self.assertEqual([t.title for t in snap.tasks].count("Colour grade"), 2)
        rollover = next(t for t in snap.tasks if t.task_id == "tsk-a3")
        self.assertEqual((rollover.start, rollover.due), ("2026-12-28", "2027-01-02"))


class ApplyResultTests(unittest.TestCase):
    def rejects(self, mutate: Any, name: str = "apply_result.v1.json") -> None:
        data = copy.deepcopy(load(name))
        mutate(data)
        with self.assertRaises(ValidationError):
            parse_apply_result(data)

    def test_fixtures_round_trip(self) -> None:
        for name in ("apply_result.v1.json", "apply_result.complete.v1.json"):
            parsed = parse_apply_result(load(name))
            self.assertEqual(dump_apply_result(parsed), load(name))

    def test_all_six_statuses_are_covered_by_fixtures(self) -> None:
        parsed = parse_apply_result(load("apply_result.v1.json"))
        self.assertEqual({o.status for o in parsed.outcomes}, ALL_STATUSES)

    def test_unknown_status_is_rejected(self) -> None:
        self.rejects(lambda d: d["outcomes"][0].update(status="done"))

    def test_verified_needs_target_accepted_pair_and_read_back(self) -> None:
        for field in ("target_id", "accepted", "read_back_evidence"):
            self.rejects(lambda d, f=field: d["outcomes"][0].update({f: None}))

    def test_unverified_outcome_carries_no_accepted_pair(self) -> None:
        self.rejects(lambda d: d["outcomes"][2].update(accepted={"start": "2026-03-09", "due": "2026-03-13"}))

    def test_creation_target_id_must_not_be_a_row_number(self) -> None:
        self.rejects(lambda d: d["outcomes"][2].update(target_id="12"))

    def test_duplicate_operation_ids_are_rejected(self) -> None:
        self.rejects(lambda d: d["outcomes"][1].update(operation_id="op-edit-1"))

    def test_digest_must_be_sha256_hex(self) -> None:
        self.rejects(lambda d: d.update(plan_digest="abc"))

    def test_complete_stage_cannot_hide_an_unverified_outcome(self) -> None:
        self.rejects(lambda d: d["stages"][0].update(status="complete"))
        self.rejects(
            lambda d: d["stages"][1].update(status="not_attempted") or d["outcomes"][6].update(status="blocked")
        )

    def test_no_free_text_command_field(self) -> None:
        self.rejects(lambda d: d["outcomes"][0].update(command="click Save"))
        self.rejects(lambda d: d.update(command="click Save"))

    def test_scope_is_required(self) -> None:
        self.rejects(lambda d: d.pop("scope"))
        self.assertEqual(parse_apply_result(load("apply_result.v1.json")).scope.project_id, "proj-synthetic-1")

    def test_blocked_failed_and_uncertain_need_a_reason(self) -> None:
        for i in (2, 3, 4):
            self.rejects(lambda d, i=i: d["outcomes"][i].update(reason=None))

    def test_not_attempted_may_carry_only_the_gate_reason(self) -> None:
        data = copy.deepcopy(load("apply_result.v1.json"))
        self.assertEqual(parse_apply_result(data).outcomes[6].reason, "gate_not_met")
        self.rejects(lambda d: d["outcomes"][5].update(reason="stale_expectation"))

    def test_watched_effect_names_its_related_task_and_dates_pair_up(self) -> None:
        self.rejects(lambda d: d["outcomes"][0]["watched_effects"][0].pop("related_task_id"))
        self.rejects(lambda d: d["outcomes"][0]["watched_effects"][0].update(due=None))
        self.rejects(lambda d: d["outcomes"][0]["watched_effects"][0].update(start="2026-04-11"))
        self.rejects(lambda d: d["outcomes"][0]["watched_effects"][0].update(before_due=None))
        self.rejects(lambda d: d["outcomes"][0]["watched_effects"][0].update(before_start="2026-04-11"))

    def test_only_an_edit_can_be_skipped(self) -> None:
        self.rejects(lambda d: d["outcomes"][1].update(stage="additions"))


class FakeWorkerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.scope = TargetScope.model_validate(load("scope.request.v1.json"))
        self.fake = FakeScheduleWorker(self.scope)
        self.fake.add_task("t-1", "Edit lock", "2026-03-02", "2026-03-06")
        self.fake.add_task("t-2", "Colour grade", "2026-03-09", "2026-03-13")
        self.fake.add_task("t-3", "Sound mix")

    def test_complete_and_partial_reads_are_distinguishable(self) -> None:
        complete = self.fake.read(self.scope)
        self.fake.partial_grid(rows=1)
        partial = self.fake.read(self.scope)
        self.assertTrue(complete.usable_for_apply)
        self.assertEqual(complete.coverage.rows_rendered, 3)
        self.assertFalse(partial.usable_for_apply)
        self.assertEqual((partial.coverage.rows_rendered, partial.coverage.rows_expected), (1, 3))
        self.assertEqual(self.fake.read(self.scope).coverage.status, "complete")  # the fault was one-shot
        for snap in (complete, partial):
            self.assertEqual(parse_live_snapshot(dump_live_snapshot(snap)), snap)

    def test_unscheduled_task_is_explicit(self) -> None:
        snap = self.fake.read(self.scope)
        self.assertTrue(snap.tasks[2].unscheduled)

    def test_refusals_are_typed_exceptions_not_snapshots(self) -> None:
        faults = (
            ("expire_auth", "auth_expired"),
            ("wrong_project", "wrong_project"),
            ("wrong_account", "wrong_account"),
        )
        for script, code in faults:
            getattr(self.fake, script)()
            with self.assertRaises(WorkerRefusal) as ctx:
                self.fake.read(self.scope)
            self.assertEqual(ctx.exception.code, code)

    def test_reading_another_scope_is_refused(self) -> None:
        other = self.scope.model_copy(update={"project_id": "proj-other"})
        with self.assertRaises(WorkerRefusal) as ctx:
            self.fake.read(other)
        self.assertEqual(ctx.exception.code, "wrong_project")

    def test_teammate_edit_changes_value_and_revision(self) -> None:
        before = self.fake.read(self.scope)
        self.fake.set_dates("t-1", "2026-03-16", "2026-03-20")
        after = self.fake.read(self.scope)
        self.assertNotEqual(before.read_revision, after.read_revision)
        self.assertEqual(after.tasks[0].start, "2026-03-16")

    def test_min_revision_refuses_a_stale_read(self) -> None:
        self.assertEqual(self.fake.read(self.scope, min_revision="rev-1").read_revision, "rev-1")
        with self.assertRaises(WorkerRefusal) as ctx:
            self.fake.read(self.scope, min_revision="rev-2")
        self.assertEqual(ctx.exception.code, "stale_target")
        self.fake.set_dates("t-1", "2026-03-16", "2026-03-20")
        self.assertEqual(self.fake.read(self.scope, min_revision="rev-2").read_revision, "rev-2")

    def test_revision_ordering_is_numeric_not_textual(self) -> None:
        for _ in range(9):
            self.fake.set_dates("t-1", "2026-03-16", "2026-03-20")  # rev-10
        self.assertEqual(self.fake.read(self.scope, min_revision="rev-9").read_revision, "rev-10")
        with self.assertRaises(WorkerRefusal):
            self.fake.read(self.scope, min_revision="rev-11")

    def test_unordered_min_revision_is_an_error(self) -> None:
        with self.assertRaises(ValueError):
            self.fake.read(self.scope, min_revision="latest")

    def _result(self) -> ApplyResult:
        return parse_apply_result(load("apply_result.v1.json"))

    def test_apply_returns_scripted_result_and_records_the_plan(self) -> None:
        result = self._result()
        self.fake.apply_returns(result)
        self.assertEqual(self.fake.apply({"plan_id": "p"}, "approval-1"), result)
        self.assertEqual(self.fake.applies, [{"plan_id": "p"}])
        with self.assertRaises(AssertionError):
            self.fake.apply({}, "approval-1")

    def test_edit_during_apply_lands_at_apply_time(self) -> None:
        self.fake.apply_returns(self._result()).edit_during_apply("t-2", "2026-03-23", "2026-03-27")
        self.assertEqual(self.fake.tasks[1].start, "2026-03-09")
        self.fake.apply({}, "approval-1")
        self.assertEqual(self.fake.tasks[1].start, "2026-03-23")

    def test_disconnect_after_submit_raises_after_edits_landed(self) -> None:
        self.fake.disconnect_after_submit().edit_during_apply("t-1", "2026-03-09", "2026-03-13")
        with self.assertRaises(WorkerDisconnected):
            self.fake.apply({}, "approval-1")
        self.assertEqual(self.fake.tasks[0].start, "2026-03-09")

    def test_fake_satisfies_the_worker_interface(self) -> None:
        worker: ScheduleWorker = self.fake
        self.assertIsInstance(worker.read(self.scope), LiveScheduleSnapshot)


if __name__ == "__main__":
    unittest.main()
