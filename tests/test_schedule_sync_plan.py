from __future__ import annotations

import copy
import json
import unittest
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from t6.integrations.instagantt.live import ApplyResult, DatePair, LiveScheduleSnapshot, TargetScope, Watched
from t6.integrations.instagantt.testing import FakeScheduleWorker
from t6.schedule.contract import ScheduleSnapshot, parse_response
from t6.integrations.instagantt.schedule_sync.plan import (
    ChangePlan,
    Placement,
    change_plan_json_schema,
    dump_change_plan,
    parse_change_plan,
)
from t6.integrations.instagantt.schedule_sync.planner import Association, build_plan

FIXTURES = Path(__file__).parent / "fixtures" / "instagantt" / "schedule_sync"
SCOPE = TargetScope(account="acct-synthetic", workbook="wb-synthetic", project_id="proj-synthetic-1")
BASELINE = {
    "tsk-a1": DatePair(start="2026-03-02", due="2026-03-06"),
    "tsk-a2": DatePair(start="2026-03-30", due="2026-04-03"),
    "tsk-a3": DatePair(start="2026-12-21", due="2026-12-25"),  # a teammate has since moved it
    "tsk-a5": DatePair(start="2026-05-04", due="2026-05-08"),
}
ASSOCIATIONS: dict[str, Association | str] = {
    "src-lock": "tsk-a1",
    "c-grade": "tsk-a2",
    "c-mix": "tsk-a3",
    "c-masters": Association(kind="new"),
}


def load(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text())


def source() -> ScheduleSnapshot:
    parsed = parse_response(load("source.v1.json"))
    assert isinstance(parsed, ScheduleSnapshot)
    return parsed


def live_worker() -> FakeScheduleWorker:
    return (
        FakeScheduleWorker(SCOPE)
        .add_task("tsk-a1", "Edit lock", "2026-03-02", "2026-03-06")
        .add_task("tsk-a2", "Colour grade", "2026-03-30", "2026-04-03")
        .add_task("tsk-a3", "Sound mix", "2026-12-28", "2027-01-02")
        .add_task("tsk-a4", "Pickups")
        .add_task("tsk-a5", "Archive", "2026-05-04", "2026-05-08")
    )


def dependency(task_id: str, related_task_id: str, start: str, due: str) -> Watched:
    return Watched(task_id=task_id, kind="dependency", related_task_id=related_task_id, start=start, due=due)


def after_task(task_id: str) -> Placement:
    return Placement(position="after_task", after_task_id=task_id)


def live_snapshot(worker: FakeScheduleWorker | None = None) -> LiveScheduleSnapshot:
    snap = (worker or live_worker()).read(SCOPE)
    # tsk-a2 moving may cascade into tsk-a5 (a dependency); the fake has no links, so add the watched relation.
    return snap.model_copy(
        update={
            "watched": [dependency("tsk-a5", "tsk-a2", "2026-05-04", "2026-05-08")]
        }
    )


def plan(**kwargs: Any) -> ChangePlan:
    args: dict[str, Any] = {"baseline": BASELINE, "associations": ASSOCIATIONS}
    args.update(kwargs)
    live = args.pop("live", None) or live_snapshot()
    source_snapshot = args.pop("source", None) or source()
    return build_plan(source_snapshot, live, args.pop("baseline"), args.pop("associations"), **args)


class ThreeWayTests(unittest.TestCase):
    def test_one_of_each_outcome(self) -> None:
        p = plan()
        self.assertEqual([n.target_task_id for n in p.noops], ["tsk-a1"])
        self.assertEqual([e.target_task_id for e in p.edits], ["tsk-a2"])
        self.assertEqual([a.title for a in p.additions], ["Deliver masters"])
        self.assertEqual([c.target_task_id for c in p.conflicts], ["tsk-a3"])

    def test_edit_carries_expected_live_proposed_and_downstream(self) -> None:
        edit = plan().edits[0]
        self.assertEqual(edit.operation_id, "edit-tsk-a2")
        self.assertEqual(edit.expected_live, DatePair(start="2026-03-30", due="2026-04-03"))
        # Saturday to Saturday, unchanged
        self.assertEqual(edit.proposed, DatePair(start="2026-04-04", due="2026-04-11"))
        self.assertEqual([(d.task_id, d.kind, d.expected_live) for d in edit.downstream_scope],
                         [("tsk-a5", "dependency", DatePair(start="2026-05-04", due="2026-05-08"))])
        self.assertEqual(edit.provenance.candidate_key, "c-grade")
        self.assertIn("tsk-a2", edit.explanation)

    def test_downstream_is_transitive_and_cycle_safe(self) -> None:
        # a1 depends on a5, a5 depends on a2 (the edited task), a2 depends on a1 (a cycle), a4 is a rollup parent of a1.
        watched = [
            dependency("tsk-a5", "tsk-a2", "2026-05-04", "2026-05-08"),
            dependency("tsk-a1", "tsk-a5", "2026-03-02", "2026-03-06"),
            dependency("tsk-a2", "tsk-a1", "2026-03-30", "2026-04-03"),
            Watched(task_id="tsk-a4", kind="rollup", related_task_id="tsk-a1"),
        ]
        edit = plan(live=live_snapshot().model_copy(update={"watched": watched})).edits[0]
        self.assertEqual(
            [(d.task_id, d.kind, d.expected_live) for d in edit.downstream_scope],
            [
                ("tsk-a1", "dependency", DatePair(start="2026-03-02", due="2026-03-06")),
                ("tsk-a4", "rollup", None),
                ("tsk-a5", "dependency", DatePair(start="2026-05-04", due="2026-05-08")),
            ],
        )

    def test_a_predecessor_is_not_downstream(self) -> None:
        only_pred = [dependency("tsk-a2", "tsk-a1", "2026-03-30", "2026-04-03")]
        planned = plan(live=live_snapshot().model_copy(update={"watched": only_pred}))
        self.assertEqual(planned.edits[0].downstream_scope, [])

    def test_unlinked_edit_has_empty_downstream(self) -> None:
        unlinked = live_snapshot().model_copy(update={"watched": []})
        self.assertEqual(plan(live=unlinked).edits[0].downstream_scope, [])

    def test_conflict_has_no_winner(self) -> None:
        conflict = plan().conflicts[0]
        self.assertEqual(conflict.reason, "live_changed_since_baseline")
        self.assertEqual(conflict.live, DatePair(start="2026-12-28", due="2027-01-02"))
        self.assertEqual(conflict.baseline, BASELINE["tsk-a3"])
        self.assertEqual(conflict.proposed, DatePair(start="2027-01-04", due="2027-01-08"))
        self.assertTrue({"winner", "resolution", "chosen"}.isdisjoint(type(conflict).model_fields))

    def test_missing_baseline_is_a_conflict_not_an_edit(self) -> None:
        p = plan(baseline={})
        self.assertEqual({c.reason for c in p.conflicts}, {"baseline_missing"})
        self.assertEqual(p.edits, [])

    def test_addition_has_identity_absence_check_and_placement(self) -> None:
        addition = plan().additions[0]
        self.assertTrue(addition.operation_id.startswith("add-"))
        self.assertEqual(addition.expected_absence.title, "Deliver masters")
        self.assertEqual(addition.placement.position, "end_of_project")
        self.assertEqual(addition.proposed, DatePair(start="2026-12-30", due="2027-01-04"))  # year rollover
        self.assertEqual(addition.provenance.candidate_key, "c-masters")

    def test_unreviewed_new_task_is_held_not_added(self) -> None:
        assocs = {k: v for k, v in ASSOCIATIONS.items() if k != "c-masters"}
        p = plan(associations=assocs)
        self.assertEqual(p.additions, [])
        held = {h.provenance.candidate_key: h.reason for h in p.held}
        self.assertEqual(held["c-masters"], "unreviewed_new_task")

    def test_placement_after_unknown_task_is_held(self) -> None:
        bad = {**ASSOCIATIONS, "c-masters": Association(kind="new", placement=after_task("tsk-zz"))}
        p = plan(associations=bad)
        self.assertEqual(p.additions, [])
        self.assertIn("placement_unresolved", {h.reason for h in p.held})

    def test_placement_after_known_task_is_kept(self) -> None:
        ok = {**ASSOCIATIONS, "c-masters": Association(kind="new", placement=after_task("tsk-a5"))}
        self.assertEqual(plan(associations=ok).additions[0].placement.after_task_id, "tsk-a5")


class NeverDeleteOrGuessTests(unittest.TestCase):
    def test_live_task_absent_from_source_is_left_alone(self) -> None:
        p = plan()
        touched = (
            {e.target_task_id for e in p.edits}
            | {n.target_task_id for n in p.noops}
            | {c.target_task_id for c in p.conflicts}
        )
        self.assertNotIn("tsk-a5", touched)
        self.assertNotIn("tsk-a4", touched)

    def test_candidate_missing_from_source_changes_nothing(self) -> None:
        data = load("source.v1.json")
        data["candidates"] = [c for c in data["candidates"] if c["candidate_key"] != "c-grade"]
        p = plan(source=parse_response(data))
        self.assertEqual(p.edits, [])
        self.assertTrue(all(not hasattr(p, name) for name in ("deletes", "removals")))

    def test_incomplete_group_candidate_is_held_even_with_an_association(self) -> None:
        assocs = {**ASSOCIATIONS, "c-trailer": "tsk-a5"}
        p = plan(associations=assocs)
        held = {h.provenance.candidate_key: h for h in p.held}
        self.assertEqual(held["c-trailer"].reason, "group_incomplete")
        self.assertNotIn("tsk-a5", [e.target_task_id for e in p.edits])
        self.assertEqual(p.preview.incomplete_groups, ["m01-jan"])
        self.assertEqual(p.preview.held_groups, ["m02-feb"])

    def test_incomplete_group_candidate_is_not_added_even_when_reviewed_new(self) -> None:
        p = plan(associations={**ASSOCIATIONS, "c-trailer": Association(kind="new")})
        self.assertNotIn("Trailer cut", [a.title for a in p.additions])

    def test_partial_live_read_holds_everything(self) -> None:
        partial = live_worker().partial_grid(rows=2).read(SCOPE)
        p = plan(live=partial)
        self.assertEqual((p.edits, p.additions, p.noops, p.conflicts), ([], [], [], []))
        self.assertEqual({h.reason for h in p.held}, {"live_incomplete"})
        self.assertEqual(p.preview.live_coverage, "partial")

    def test_target_missing_from_live_is_held(self) -> None:
        p = plan(associations={**ASSOCIATIONS, "c-grade": "tsk-gone"})
        self.assertIn(("c-grade", "target_missing"), [(h.provenance.candidate_key, h.reason) for h in p.held])

    def test_two_candidates_for_one_task_are_both_held(self) -> None:
        p = plan(associations={**ASSOCIATIONS, "c-masters": "tsk-a2"})
        reasons = {h.provenance.candidate_key: h.reason for h in p.held}
        self.assertEqual(reasons["c-grade"], "duplicate_target")
        self.assertEqual(reasons["c-masters"], "duplicate_target")
        self.assertNotIn("tsk-a2", [e.target_task_id for e in p.edits])

    def test_unscheduled_live_task_is_held(self) -> None:
        p = plan(associations={**ASSOCIATIONS, "c-grade": "tsk-a4"})
        self.assertIn(("c-grade", "live_unscheduled"), [(h.provenance.candidate_key, h.reason) for h in p.held])

    def test_multiline_title_is_collapsed_to_one_line(self) -> None:
        data = load("source.v1.json")
        for c in data["candidates"]:
            if c["candidate_key"] == "c-masters":
                c["title"] = "Deliver\n masters"
        self.assertEqual(plan(source=parse_response(data)).additions[0].title, "Deliver masters")


class TentativeTests(unittest.TestCase):
    PROMO = {**ASSOCIATIONS, "c-promo": Association(kind="new")}

    def test_tentative_is_held_with_its_marker(self) -> None:
        p = plan(associations=self.PROMO)
        promo = [h for h in p.held if h.provenance.candidate_key == "c-promo"][0]
        self.assertEqual((promo.reason, promo.tentative), ("tentative", "TBC"))
        self.assertNotIn("Promo cut", [a.title for a in p.additions])

    def test_accept_tentative_adds_it_and_keeps_the_marker(self) -> None:
        p = plan(associations=self.PROMO, accept_tentative=True)
        promo = [a for a in p.additions if a.title == "Promo cut"][0]
        self.assertEqual(promo.tentative, "TBC")
        self.assertTrue(p.preview.accept_tentative)


class DeterminismTests(unittest.TestCase):
    def test_same_inputs_same_bytes(self) -> None:
        first, second = plan(), plan()
        dumped = [json.dumps(dump_change_plan(p), sort_keys=True) for p in (first, second)]
        self.assertEqual(dumped[0], dumped[1])
        self.assertEqual(first.plan_digest, second.plan_digest)

    def test_candidate_order_in_source_does_not_matter(self) -> None:
        data = load("source.v1.json")
        data["candidates"].reverse()
        self.assertEqual(plan(source=parse_response(data)).plan_digest, plan().plan_digest)

    def test_changing_one_date_changes_the_digest(self) -> None:
        data = load("source.v1.json")
        for c in data["candidates"]:
            if c["candidate_key"] == "c-grade":
                c["due"] = "2026-04-12"
        self.assertNotEqual(plan(source=parse_response(data)).plan_digest, plan().plan_digest)

    def test_plan_version_changes_digest_but_not_plan_id(self) -> None:
        one, two = plan(), plan(plan_version=2)
        self.assertEqual(one.plan_id, two.plan_id)
        self.assertNotEqual(one.plan_digest, two.plan_digest)

    def test_baseline_change_changes_the_digest(self) -> None:
        moved = {**BASELINE, "tsk-a5": DatePair(start="2026-05-05", due="2026-05-08")}
        self.assertNotEqual(plan(baseline=moved).plan_digest, plan().plan_digest)

    def test_digest_is_sha256_of_the_plan_without_it(self) -> None:
        import hashlib

        data = dump_change_plan(plan())
        digest = data.pop("plan_digest")
        encoded = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()
        self.assertEqual(digest, hashlib.sha256(encoded).hexdigest())

    def test_operation_ids_are_stable_when_dates_change(self) -> None:
        data = load("source.v1.json")
        for c in data["candidates"]:
            if c["candidate_key"] == "c-masters":
                c["due"] = "2027-01-05"
        before, after = plan().additions[0], plan(source=parse_response(data)).additions[0]
        self.assertEqual(before.operation_id, after.operation_id)


class ContractTests(unittest.TestCase):
    def test_golden_fixture_matches_the_planner(self) -> None:
        self.assertEqual(load("change_plan.v1.json"), dump_change_plan(plan()))

    def test_fixture_round_trips(self) -> None:
        parsed = parse_change_plan(load("change_plan.v1.json"))
        self.assertEqual(dump_change_plan(parsed), load("change_plan.v1.json"))
        self.assertEqual(parse_change_plan((FIXTURES / "change_plan.v1.json").read_text()), parsed)

    def test_committed_schema_matches_the_model(self) -> None:
        self.assertEqual(load("change_plan.schema.v1.json"), change_plan_json_schema())

    def rejects(self, mutate: Any) -> None:
        data = copy.deepcopy(load("change_plan.v1.json"))
        mutate(data)
        with self.assertRaises(ValidationError):
            parse_change_plan(data)

    def test_tampered_content_fails_the_digest(self) -> None:
        self.rejects(lambda d: d["edits"][0]["proposed"].update(due="2026-04-12"))

    def test_other_schema_version_is_rejected(self) -> None:
        self.rejects(lambda d: d.update(schema_version="ChangePlan/v2"))

    def test_executable_free_text_and_locator_fields_are_rejected(self) -> None:
        for field in ("selector", "locator", "xpath", "command", "script", "instruction", "url", "password", "token"):
            self.rejects(lambda d, f=field: d["edits"][0].update({f: "x"}))
            self.rejects(lambda d, f=field: d["additions"][0].update({f: "x"}))
            self.rejects(lambda d, f=field: d.update({f: "x"}))

    def test_unsupported_operations_are_rejected(self) -> None:
        for key in ("renames", "deletes", "dependency_edits", "metadata_edits", "calendar_rules"):
            self.rejects(lambda d, k=key: d.update({k: []}))
        self.rejects(lambda d: d["edits"][0].update(new_title="Renamed"))
        self.rejects(lambda d: d["edits"][0].update(operation="delete"))
        self.rejects(lambda d: d["edits"][0].update(dependencies=["tsk-a1"]))
        self.rejects(lambda d: d["edits"][0].update(metadata={"color": "red"}))

    def test_title_must_be_one_line(self) -> None:
        self.rejects(lambda d: d["additions"][0].update(title="a\nb"))

    def test_only_explanation_is_free_text_and_it_is_marked_non_executable(self) -> None:
        schema = change_plan_json_schema()
        for name in ("Edit", "Addition", "Noop", "Conflict", "Held"):
            self.assertIs(schema["$defs"][name]["properties"]["explanation"]["x-executable"], False)

    def test_duplicate_operation_ids_are_rejected(self) -> None:
        def dupe(d: dict[str, Any]) -> None:
            d["additions"][0]["operation_id"] = d["edits"][0]["operation_id"]

        self.rejects(dupe)

    def test_counts_must_match(self) -> None:
        self.rejects(lambda d: d["preview"]["counts"].update(edits=5))

    def test_dates_are_date_only_and_real(self) -> None:
        self.rejects(lambda d: d["edits"][0]["proposed"].update(start="2026-04-04T00:00:00Z"))
        self.rejects(lambda d: d["edits"][0]["proposed"].update(start="2026-02-30"))

    def test_after_task_placement_needs_an_id(self) -> None:
        self.rejects(lambda d: d["additions"][0]["placement"].update(position="after_task"))
        self.rejects(lambda d: d["additions"][0]["placement"].update(after_task_id="tsk-a1"))

    def test_expected_absence_must_name_the_title(self) -> None:
        self.rejects(lambda d: d["additions"][0]["expected_absence"].update(title="Other"))

    def test_row_number_target_is_rejected(self) -> None:
        self.rejects(lambda d: d["edits"][0].update(target_task_id="row-3"))


class ApplyResultMappingTests(unittest.TestCase):
    def test_plan_fields_map_onto_apply_result(self) -> None:
        p = plan()
        result = ApplyResult.model_validate(
            {
                "plan_id": p.plan_id,
                "plan_version": p.plan_version,
                "plan_digest": p.plan_digest,
                "scope": p.scope.model_dump(),
                "approval_ref": "appr-1",
                "run_id": "run-1",
                "stages": [
                    {"stage": "edits", "status": "not_attempted"},
                    {"stage": "additions", "status": "not_attempted"},
                ],
                "outcomes": [
                    {"operation_id": op, "stage": stage, "status": "not_attempted", "reason": "gate_not_met"}
                    for stage, ops in (
                        ("edits", [e.operation_id for e in p.edits]),
                        ("additions", [a.operation_id for a in p.additions]),
                    )
                    for op in ops
                ],
            }
        )
        self.assertEqual(result.scope, p.scope)
        self.assertEqual({o.operation_id for o in result.outcomes}, {"edit-tsk-a2", p.additions[0].operation_id})


if __name__ == "__main__":
    unittest.main()
