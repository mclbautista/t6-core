import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from t6.ids import EntityKind, T6Id
from t6.projects.registry.sqlite import SqliteProjectRegistry

PACKAGE = "t6k_" + "1" * 32
TIMELINE = "t6t_" + "2" * 32


def shot(db: sqlite3.Connection, code: str, shot_id: str | None = None, package: str = PACKAGE) -> str:
    shot_id = shot_id or str(T6Id.mint(EntityKind.VFX_SHOT))
    db.execute(
        "INSERT INTO vfx_shots (id, package_id, code, category, task, record_in, record_out, marker_frame, graphic_index, state) "
        "VALUES (?, ?, ?, 'cleanup', 'remove wire', '01:00:10:00', '01:00:12:00', 86640, 3, 'marked')",
        (shot_id, package, code),
    )
    return shot_id


class VfxIdTests(unittest.TestCase):
    def test_shot_id_has_the_t6f_prefix(self) -> None:
        self.assertEqual(EntityKind.VFX_SHOT.value, "f")
        self.assertTrue(str(T6Id.mint(EntityKind.VFX_SHOT)).startswith("t6f_"))


class VfxTableTests(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "db"
        SqliteProjectRegistry(self.path)

    def test_shot_code_is_unique_per_package_only(self) -> None:
        with closing(sqlite3.connect(self.path)) as db, db:
            shot(db, "VFX_010")
            shot(db, "VFX_010", package="t6k_" + "9" * 32)
            with self.assertRaises(sqlite3.IntegrityError):
                shot(db, "VFX_010")

    def test_plate_links_to_a_timeline_by_stamp(self) -> None:
        with closing(sqlite3.connect(self.path)) as db, db:
            shot_id = shot(db, "VFX_010")
            db.execute(
                "INSERT INTO vfx_plates (timeline_id, shot_id, track_name, timeline_name, source_clips, ocf, source_in, source_out, resolution, camera, stable_key) "
                "VALUES (?, ?, 'PL01', 'VFX_010_PL01', '[\"A001_C002\"]', 'A001_C002', '01:00:00:00', '01:00:03:00', '4096x2160', 'A', 'MAIN|PL01|01:00:10:00')",
                (TIMELINE, shot_id),
            )
            self.assertEqual(db.execute("SELECT timeline_id FROM vfx_plates WHERE shot_id = ?", (shot_id,)).fetchone(), (TIMELINE,))
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute(
                    "INSERT INTO vfx_plates (timeline_id, shot_id, track_name, timeline_name, source_clips, stable_key) VALUES (?, ?, 'PL01', 'x', '[]', 'k')",
                    (TIMELINE, shot_id),
                )

    def test_shot_code_history_is_kept_and_append_only(self) -> None:
        with closing(sqlite3.connect(self.path)) as db, db:
            shot_id = shot(db, "VFX_010")
            db.execute("INSERT INTO vfx_shot_code_history (shot_id, code, actor, at) VALUES (?, 'VFX_010', 'owner', 1.0)", (shot_id,))
            db.execute("UPDATE vfx_shots SET code = 'VFX_011' WHERE id = ?", (shot_id,))
            db.execute("INSERT INTO vfx_shot_code_history (shot_id, code, actor, at) VALUES (?, 'VFX_011', 'owner', 2.0)", (shot_id,))
            self.assertEqual(
                [row[0] for row in db.execute("SELECT code FROM vfx_shot_code_history WHERE shot_id = ? ORDER BY id", (shot_id,))],
                ["VFX_010", "VFX_011"],
            )
            with self.assertRaises(sqlite3.DatabaseError):
                db.execute("UPDATE vfx_shot_code_history SET code = 'x'")
            with self.assertRaises(sqlite3.DatabaseError):
                db.execute("DELETE FROM vfx_shot_code_history")

    def test_migration_is_readable_by_the_previous_release(self) -> None:
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT forward_only FROM schema_version WHERE version = 68").fetchone(), (0,))


if __name__ == "__main__":
    unittest.main()
