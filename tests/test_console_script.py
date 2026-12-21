"""The installed `t6` console script runs as its own process, not in-process."""

import json
from pathlib import Path
import subprocess
import sys
import unittest


class ConsoleScriptTest(unittest.TestCase):
    def test_t6_version_runs_as_a_subprocess(self) -> None:
        script = Path(sys.executable).parent / "t6"
        self.assertTrue(script.is_file(), f"no t6 console script next to {sys.executable}")
        done = subprocess.run([str(script), "version"], capture_output=True, text=True, check=False)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("version", json.loads(done.stdout))


if __name__ == "__main__":
    unittest.main()
