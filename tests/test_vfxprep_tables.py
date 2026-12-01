"""The vfxprep tables and the `t6f_` ID (#783, spec #771)."""
import sqlite3
import unittest

from test_person import MemoryRegistry
from t6.ids import EntityKind, T6Id
from t6.registry import sqlite as migrations

SHOT_A = str(T6Id.mint(EntityKind.VFX_SHOT))
SHOT_B = str(T6Id.mint(EntityKind.VFX_SHOT))
STAMP = str(T6Id.mint(EntityKind.TIMELINE))


class VfxprepTableTests(unittest.TestCase):
    def setUp(self) -> None:
        self.registry = MemoryRegistry()
        self.addCleanup(self.registry.db.close)
        self.db = self.registry.db
        self.db.execute("INSERT INTO projects VALUES ('proj', 1, 'SHOW', 'SHOW', 'in', 0)")
        self.db.execute("INSERT INTO deliverables VALUES ('del', 'proj', 'FTR', NULL, NULL, NULL)")
        for package in ('pkg', 'pkg2'):
            self.db.execute("INSERT INTO packages VALUES (?, 'del', 'vfx_prep', 'owner', 'x', 'owner', NULL, '{}', '[]', 'prepared', NULL, 1)", (package,))

    def shot(self, shot_id: str, package: str = 'pkg', code: str = 'VFX010') -> None:
        self.db.execute("INSERT INTO vfx_shots VALUES (?, ?, ?, 'CLEANUP', 'remove boom', '01:00:10:00', '01:00:14:00', 86400, 3, 'marked')",
                        (shot_id, package, code))

    def test_shot_id_has_the_t6f_prefix(self) -> None:
        self.assertRegex(SHOT_A, r'^t6f_[0-9a-f]{32}$')
        self.assertEqual(T6Id.parse(SHOT_A, EntityKind.VFX_SHOT).value, SHOT_A)
        with self.assertRaises(ValueError):
            T6Id.parse(STAMP, EntityKind.VFX_SHOT)

    def test_migration_only_adds_tables_so_the_previous_release_reads_it(self) -> None:
        number, forward_only, sql = next(m for m in migrations._MIGRATIONS if m[0] == 69)
        self.assertEqual((number, forward_only), (69, False))
        self.assertTrue(all(s.strip().startswith('CREATE TABLE vfx_') for s in sql.split(';')))

    def test_shot_code_is_unique_per_package_only(self) -> None:
        self.shot(SHOT_A)
        self.shot(SHOT_B, package='pkg2')
        with self.assertRaises(sqlite3.IntegrityError):
            self.shot(str(T6Id.mint(EntityKind.VFX_SHOT)))

    def test_shot_code_history_is_kept_across_a_rename(self) -> None:
        self.shot(SHOT_A, code='VFX010')
        self.db.execute("INSERT INTO vfx_shot_codes (shot_id, shot_code, at, actor) VALUES (?, 'VFX010', 1.0, 'owner')", (SHOT_A,))
        self.db.execute("UPDATE vfx_shots SET shot_code = 'VFX015' WHERE id = ?", (SHOT_A,))
        self.db.execute("INSERT INTO vfx_shot_codes (shot_id, shot_code, at, actor) VALUES (?, 'VFX015', 2.0, 'owner')", (SHOT_A,))
        rows = self.db.execute('SELECT shot_code FROM vfx_shot_codes WHERE shot_id = ? ORDER BY id', (SHOT_A,)).fetchall()
        self.assertEqual(rows, [('VFX010',), ('VFX015',)])

    def test_plate_links_to_a_timeline_by_stamp(self) -> None:
        self.shot(SHOT_A)
        self.db.execute("INSERT INTO media_locations VALUES ('media', 'proj', 'proj', 'resolve-project', 'x', 'resolve-project', 1, NULL)")
        self.db.execute("INSERT INTO timelines (id, project_id, resolve_media_id, label) VALUES (?, 'proj', 'media', 'VFX010_PL01')", (STAMP,))
        self.db.execute('INSERT INTO vfx_plates VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                        (STAMP, SHOT_A, 'PL01', 'VFX010_PL01', '[]', 'A001C002', '01:00:00:00', '01:00:04:00', '4096x2160', 'Venice 2',
                         'main | PL01 | 01:00:10:00'))
        row = self.db.execute('SELECT t.label, p.shot_id FROM vfx_plates p JOIN timelines t ON t.id = p.timeline_id').fetchone()
        self.assertEqual(row, ('VFX010_PL01', SHOT_A))
