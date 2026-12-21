from __future__ import annotations

import unittest
from datetime import datetime, timezone

from t6.integrations.instagantt.browser import PageState, RawRow
from t6.integrations.instagantt.live import (
    TargetScope,
    WorkerRefusal,
    dump_live_snapshot,
    parse_live_snapshot,
)
from t6.integrations.instagantt.live_read import parse_grid_date, read_snapshot
from t6.integrations.instagantt.testing import FakeBrowser
from t6.integrations.instagantt.worker import BrowserScheduleWorker

SCOPE = TargetScope(account="qa@example.test", workbook="Sandbox", project_id="proj0000000000000001")
NOW = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)


def grid(n: int, window: int = 10, step: int = 6) -> FakeBrowser:
    fake = FakeBrowser(SCOPE, window=window, step=step)
    for i in range(1, n + 1):
        fake.add_task(f"task{i:016d}", f"Task {i}", f"2026-03-{(i % 28) + 1:02d}", f"2026-03-{(i % 28) + 1:02d}")
    return fake


def read(fake: FakeBrowser, **kwargs):  # type: ignore[no-untyped-def]
    return read_snapshot(fake, SCOPE, clock=lambda: NOW, **kwargs)


class RefusalTests(unittest.TestCase):
    def refusal(self, fake: FakeBrowser, **kwargs):  # type: ignore[no-untyped-def]
        with self.assertRaises(WorkerRefusal) as ctx:
            read(fake, **kwargs)
        return ctx.exception.code

    def test_auth_expired(self) -> None:
        self.assertEqual(self.refusal(grid(3).logged_out()), "auth_expired")

    def test_a_read_does_not_check_an_account(self) -> None:
        # Instagantt shows no account; identity is the configured Aside profile. The browser state has no account at all.
        self.assertNotIn("account", PageState.__dataclass_fields__)
        self.assertEqual(grid(3).page_state().workbook, SCOPE.workbook)
        scope = TargetScope(account="any caller label", workbook=SCOPE.workbook, project_id=SCOPE.project_id)
        self.assertTrue(read_snapshot(grid(3), scope).usable_for_apply)

    def test_wrong_project_workbook_and_unknown(self) -> None:
        self.assertEqual(self.refusal(grid(3).project("other00000000000000")), "wrong_project")
        self.assertEqual(self.refusal(grid(3).project(None)), "wrong_project")
        self.assertEqual(self.refusal(grid(3).workbook("Client Workbook")), "wrong_project")
        self.assertEqual(self.refusal(grid(3).workbook(None)), "wrong_project")

    def test_wrong_project_reads_no_rows(self) -> None:
        fake = grid(3).project("other00000000000000")
        self.refusal(fake)
        self.assertNotIn("read_rows", fake.calls)
        self.assertNotIn("scroll_next", fake.calls)

    def test_stale_target_orders_by_read_time(self) -> None:
        self.assertEqual(self.refusal(grid(3), min_revision="rev-2026-12-01T09:00:01Z-0123456789ab"), "stale_target")
        same = read(grid(3), min_revision="rev-2026-12-01T09:00:00Z-0123456789ab")
        self.assertEqual(len(same.tasks), 3)

    def test_unorderable_required_revision_is_stale_not_a_crash(self) -> None:
        for bad in ("latest", "rev-2", "rev-2026-12-01T09:00:00Z"):
            self.assertEqual(self.refusal(grid(3), min_revision=bad), "stale_target", bad)

    def test_a_snapshot_revision_can_be_required_back(self) -> None:
        first = read(grid(3))
        self.assertEqual(len(read(grid(3), min_revision=first.read_revision).tasks), 3)

    def test_grid_incomplete_editor_open(self) -> None:
        self.assertEqual(self.refusal(grid(3).editor_open()), "grid_incomplete")

    def test_grid_incomplete_persistent_placeholder(self) -> None:
        self.assertEqual(self.refusal(grid(3).transient_placeholder(reads=99)), "grid_incomplete")

    def test_grid_incomplete_short_initial_chunk_is_never_complete(self) -> None:
        self.assertEqual(self.refusal(grid(25, window=10, step=6).stuck_after(1)), "grid_incomplete")

    def test_grid_incomplete_unknown_row_count(self) -> None:
        self.assertEqual(self.refusal(grid(5).unknown_row_count()), "grid_incomplete")

    def test_grid_incomplete_page_claims_more_rows_than_render(self) -> None:
        self.assertEqual(self.refusal(grid(25).expect_extra_rows(1)), "grid_incomplete")

    def test_grid_incomplete_when_project_changes_during_the_read(self) -> None:
        self.assertEqual(self.refusal(grid(25).edit_after_windows(2)), "grid_incomplete")

    def test_scroll_that_stops_short_names_the_end_of_the_grid(self) -> None:
        class NoEnd(FakeBrowser):
            def at_end(self) -> bool:
                return False

        fake = NoEnd(SCOPE, window=10, step=6)
        for i in range(1, 26):
            fake.add_task(f"task{i:016d}", f"Task {i}", "2026-03-02", "2026-03-02")
        with self.assertRaises(WorkerRefusal) as ctx:
            read(fake)
        self.assertIn("end of the grid", str(ctx.exception))

    def test_unchanged_page_reads_fine_while_the_clock_advances_every_call(self) -> None:
        ticks = iter(range(10_000))

        def clock() -> datetime:
            return datetime(2026, 12, 1, 9, 0, 0, tzinfo=timezone.utc).replace(second=next(ticks) % 60)

        fake = FakeBrowser(SCOPE, window=10, step=6)
        for i in range(1, 26):
            fake.add_task(f"task{i:016d}", f"Task {i}", "2026-03-02", "2026-03-02")
        snap = read_snapshot(fake, SCOPE, clock=clock)
        self.assertEqual(len(snap.tasks), 25)

    def test_revision_is_start_time_plus_content_hash(self) -> None:
        a, b = read(grid(5)), read(grid(5))
        self.assertEqual(a.read_revision, b.read_revision)
        self.assertRegex(a.read_revision, r"^rev-2026-12-01T09:00:00Z-[0-9a-f]{12}$")
        self.assertNotEqual(read(grid(6)).read_revision, a.read_revision)
        changed = grid(5).set_date_style("iso").reorder([f"task{i:016d}" for i in (2, 1, 3, 4, 5)])
        self.assertNotEqual(read(changed).read_revision, a.read_revision)

    def test_teammate_edit_between_first_and_last_window_is_refused(self) -> None:
        fake = grid(25).edit_after_windows(2)
        with self.assertRaises(WorkerRefusal) as ctx:
            read(fake)
        self.assertEqual(ctx.exception.code, "grid_incomplete")
        self.assertIn("changed during the read", str(ctx.exception))

    def test_refusal_is_not_a_snapshot(self) -> None:
        ok = read(grid(3))
        self.assertTrue(ok.usable_for_apply)
        with self.assertRaises(WorkerRefusal):
            read(grid(3).logged_out())


class ScrollWindowTests(unittest.TestCase):
    def test_multi_window_grid_is_one_complete_snapshot(self) -> None:
        fake = grid(25, window=10, step=6)
        snap = read(fake)
        self.assertGreater(fake.calls.count("read_rows"), 2)
        self.assertEqual(snap.coverage.status, "complete")
        self.assertEqual((snap.coverage.rows_rendered, snap.coverage.rows_expected), (25, 25))
        ids = [t.task_id for t in snap.tasks]
        self.assertEqual(ids, [f"task{i:016d}" for i in range(1, 26)])
        self.assertEqual(len(set(ids)), 25)

    def test_grid_that_fits_one_window(self) -> None:
        self.assertEqual(len(read(grid(4, window=10, step=6)).tasks), 4)

    def test_snapshot_round_trips_the_contract(self) -> None:
        snap = read(grid(12))
        self.assertEqual(parse_live_snapshot(dump_live_snapshot(snap)), snap)

    def test_rescroll_starts_from_the_top(self) -> None:
        fake = grid(25)
        read(fake)
        self.assertEqual(len(read(fake).tasks), 25)

    def test_window_that_disagrees_with_an_earlier_one_is_refused(self) -> None:
        class Flaky(FakeBrowser):
            def read_rows(self) -> list[RawRow]:
                rows = super().read_rows()
                if self.calls.count("read_rows") == 2:
                    rows = [RawRow(r.task_id, "Renamed", r.start_text, r.due_text, r.row_number) for r in rows]
                return rows

        fake = Flaky(SCOPE, window=10, step=6)
        for i in range(1, 26):
            fake.add_task(f"task{i:016d}", f"Task {i}", "2026-03-02", "2026-03-02")
        with self.assertRaises(WorkerRefusal) as ctx:
            read(fake)
        self.assertEqual(ctx.exception.code, "grid_incomplete")


class IdentityTests(unittest.TestCase):
    def build(self) -> FakeBrowser:
        fake = FakeBrowser(SCOPE, window=4, step=2)
        fake.add_task("dupA0000000000000001", "QA Duplicate Title", "2026-12-05", "2026-12-05")
        fake.add_task("dupB0000000000000002", "QA Duplicate Title", "2026-12-10", "2026-12-10")
        fake.add_task("zulu000000000000003", "QA Order Zulu", "2026-12-01", "2026-12-01")
        fake.add_task("alpha00000000000004", "QA Order Alpha", "2026-12-02", "2026-12-02")
        fake.add_task("tango00000000000005", "QA Order Tango", "2026-12-03", "2026-12-03")
        return fake

    def test_duplicate_titles_have_distinct_ids(self) -> None:
        snap = read(self.build())
        dup = [t for t in snap.tasks if t.title == "QA Duplicate Title"]
        self.assertEqual(len(dup), 2)
        self.assertEqual({t.task_id for t in dup}, {"dupA0000000000000001", "dupB0000000000000002"})
        self.assertNotEqual(dup[0].start, dup[1].start)

    def test_reordering_rows_changes_no_task_id(self) -> None:
        fake = self.build()
        before = {t.task_id: t for t in read(fake).tasks}
        fake.reorder(["tango00000000000005", "alpha00000000000004", "dupB0000000000000002", "zulu000000000000003", "dupA0000000000000001"])
        after_snap = read(fake)
        self.assertEqual({t.task_id: t for t in after_snap.tasks}, before)
        self.assertEqual(after_snap.tasks[0].task_id, "tango00000000000005")

    def test_a_row_number_is_never_an_id(self) -> None:
        fake = FakeBrowser(SCOPE).add_task("7", "Numeric ID", "2026-03-02", "2026-03-02")
        with self.assertRaises(WorkerRefusal) as ctx:
            read(fake)
        self.assertEqual(ctx.exception.code, "grid_incomplete")


class DateCellTests(unittest.TestCase):
    def test_dates_that_render_after_the_name_are_waited_for(self) -> None:
        fake = grid(15, window=10, step=6).late_dates(reads=2)
        snap = read(fake)
        self.assertEqual(len(snap.tasks), 15)
        self.assertTrue(all(t.start and t.due for t in snap.tasks))
        self.assertGreater(fake.calls.count("settle"), 0)

    def test_dates_that_never_render_are_refused_not_read_as_unscheduled(self) -> None:
        with self.assertRaises(WorkerRefusal) as ctx:
            read(grid(5).late_dates(reads=99))
        self.assertEqual(ctx.exception.code, "grid_incomplete")

    def test_transient_placeholder_clears_after_settle(self) -> None:
        self.assertEqual(len(read(grid(5).transient_placeholder(reads=1)).tasks), 5)

    def test_unscheduled_task(self) -> None:
        fake = grid(2).add_task("unsched000000000000009", "Not planned")
        task = read(fake).tasks[-1]
        self.assertTrue(task.unscheduled)
        self.assertEqual((task.start, task.due), (None, None))

    def test_half_dated_task_is_refused(self) -> None:
        fake = grid(3).half_dated("task0000000000000002", "2026-03-02", None)
        with self.assertRaises(WorkerRefusal) as ctx:
            read(fake)
        self.assertEqual(ctx.exception.code, "grid_incomplete")

    def test_every_grid_date_style_parses_to_the_same_dates(self) -> None:
        for style in ("iso", "day-mon-yy", "day-month-year", "day-mon-year"):
            snap = read(grid(3).set_date_style(style))
            self.assertEqual((snap.tasks[0].start, snap.tasks[0].due), ("2026-03-02", "2026-03-02"), style)

    def test_parse_grid_date(self) -> None:
        for text in ("27/Oct/26", "27/10/2026", "27 Oct 2026", "2026-10-27", " 27 oct 2026 "):
            self.assertEqual(parse_grid_date(text), "2026-10-27", text)
        for bad in ("", "Oct 27", "32/Oct/26", "27/13/2026", "tomorrow", "27/Foo/26"):
            with self.assertRaises(ValueError, msg=bad):
                parse_grid_date(bad)


class WatchedTests(unittest.TestCase):
    def build(self) -> FakeBrowser:
        fake = FakeBrowser(SCOPE, window=3, step=2)
        fake.add_task("linkA0000000000000001", "QA Linked A", "2026-12-03", "2026-12-04")
        fake.add_task("linkB0000000000000002", "QA Linked B", "2026-12-05", "2026-12-06", after=("linkA0000000000000001",))
        fake.add_task("parent000000000000003", "QA Rollup Parent", "2026-12-14", "2026-12-18")
        fake.add_task("child1000000000000004", "QA Rollup Child 1", "2026-12-14", "2026-12-15", parent="parent000000000000003")
        fake.add_task("child2000000000000005", "QA Rollup Child 2", "2026-12-16", "2026-12-18", parent="parent000000000000003")
        return fake

    def test_dependency_and_rollup_are_watched(self) -> None:
        snap = read(self.build())
        got = {(w.kind, w.task_id, w.related_task_id, w.start, w.due) for w in snap.watched}
        self.assertEqual(
            got,
            {
                ("dependency", "linkB0000000000000002", "linkA0000000000000001", "2026-12-05", "2026-12-06"),
                ("rollup", "parent000000000000003", "child1000000000000004", "2026-12-14", "2026-12-18"),
                ("rollup", "parent000000000000003", "child2000000000000005", "2026-12-14", "2026-12-18"),
            },
        )

    def test_dependencies_follow_ids_when_rows_are_reordered(self) -> None:
        fake = self.build()
        before = read(fake).watched
        fake.reorder(["child2000000000000005", "linkB0000000000000002", "child1000000000000004", "parent000000000000003", "linkA0000000000000001"])
        self.assertEqual(sorted(w.model_dump_json() for w in read(fake).watched), sorted(w.model_dump_json() for w in before))

    def test_unresolvable_predecessor_is_refused(self) -> None:
        class Broken(FakeBrowser):
            def read_rows(self) -> list[RawRow]:
                return [RawRow(r.task_id, r.title, r.start_text, r.due_text, r.row_number, r.parent_id, (99,)) for r in super().read_rows()]

        fake = Broken(SCOPE).add_task("a0000000000000000001", "A", "2026-03-02", "2026-03-02")
        with self.assertRaises(WorkerRefusal) as ctx:
            read(fake)
        self.assertEqual(ctx.exception.code, "grid_incomplete")

    def test_parent_outside_the_grid_is_refused(self) -> None:
        fake = FakeBrowser(SCOPE).add_task("c0000000000000000001", "C", "2026-03-02", "2026-03-02", parent="ghost00000000000000")
        with self.assertRaises(WorkerRefusal) as ctx:
            read(fake)
        self.assertEqual(ctx.exception.code, "grid_incomplete")


class WorkerTests(unittest.TestCase):
    def test_worker_reads_through_the_driver_and_passes_min_revision(self) -> None:
        worker = BrowserScheduleWorker(grid(5))
        self.assertEqual(len(worker.read(SCOPE).tasks), 5)
        with self.assertRaises(WorkerRefusal) as ctx:
            worker.read(SCOPE, min_revision="rev-9")
        self.assertEqual(ctx.exception.code, "stale_target")

    def test_worker_refuses_a_scope_it_was_not_pointed_at(self) -> None:
        worker = BrowserScheduleWorker(grid(5))
        other = TargetScope(account=SCOPE.account, workbook=SCOPE.workbook, project_id="otherproject0000000")
        with self.assertRaises(WorkerRefusal) as ctx:
            worker.read(other)
        self.assertEqual(ctx.exception.code, "wrong_project")

    def test_a_worker_built_to_read_cannot_apply(self) -> None:
        with self.assertRaises(RuntimeError):
            BrowserScheduleWorker(grid(1)).apply({}, "approval-1")


if __name__ == "__main__":
    unittest.main()
