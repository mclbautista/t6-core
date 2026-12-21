"""The image starts the API server with the named command, not a module path (ADR 0002)."""

import json
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parent.parent


class ImageCommandTest(unittest.TestCase):
    def test_default_command_is_t6_server_run(self) -> None:
        cmds = re.findall(r"^CMD (\[.*\])\s*$", (ROOT / "Dockerfile").read_text(), re.MULTILINE)
        self.assertEqual([json.loads(cmd) for cmd in cmds], [["t6", "server", "run"]])

    def test_smoke_test_checks_the_default_command(self) -> None:
        script = (ROOT / "scripts" / "image-smoke-test.sh").read_text()
        live = [line for line in script.splitlines() if not line.lstrip().startswith("#")]
        self.assertTrue(any('= \'["t6","server","run"]\'' in line for line in live), "no live line checks the default command")


if __name__ == "__main__":
    unittest.main()
