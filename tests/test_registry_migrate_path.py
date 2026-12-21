"""`t6 admin registry migrate <path>` creates or upgrades a registry database."""

import contextlib
import io
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from t6.apps.cli import main
from t6.projects.registry import SqliteProjectRegistry


def tables(path: Path) -> set[str]:
    db = sqlite3.connect(path)
    try:
        return {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    finally:
        db.close()


def project_rows(path: Path) -> list[tuple[object, ...]]:
    db = sqlite3.connect(path)
    try:
        return db.execute("SELECT id, revision, code, code_form, rotation, created_at FROM projects ORDER BY id").fetchall()
    finally:
        db.close()


class RegistryMigratePathTest(unittest.TestCase):
    def run_main(self, *argv: str) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            return main(list(argv)), out.getvalue()

    def test_creates_the_schema_and_is_safe_to_run_twice(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "registry.sqlite"
            code, output = self.run_main("admin", "registry", "migrate", str(path))
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(output), {"registry": str(path), "migrated": True})
            first = tables(path)
            self.assertTrue(first)
            code, _ = self.run_main("admin", "registry", "migrate", str(path))
            self.assertEqual(code, 0)
            self.assertEqual(tables(path), first)

    def test_keeps_the_data_of_an_existing_registry(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "registry.sqlite"
            SqliteProjectRegistry(path)
            before = tables(path)
            db = sqlite3.connect(path)
            try:
                with db:
                    db.execute(
                        "INSERT INTO projects (id, revision, code, code_form, rotation, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                        ("synthetic-project", 1, "SYN1", "SYN1", "in", 1_700_000_000.0),
                    )
            finally:
                db.close()
            rows = project_rows(path)
            self.assertEqual(len(rows), 1)
            self.assertEqual(self.run_main("admin", "registry", "migrate", str(path))[0], 0)
            self.assertEqual(tables(path), before)
            self.assertEqual(project_rows(path), rows)

    def test_an_unopenable_path_fails_with_status_2(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            code, _ = self.run_main("admin", "registry", "migrate", str(Path(directory) / "missing" / "r.sqlite"))
            self.assertEqual(code, 2)


if __name__ == "__main__":
    unittest.main()
