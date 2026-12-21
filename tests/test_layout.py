"""The top level of `src/t6` holds only the agreed names (spec #899).

A name that is not in AGREED fails: put a new module in a concept folder, `integrations` or `apps`.
"""

from pathlib import Path
import unittest

import t6

SRC = Path(t6.__file__).resolve().parent

# The agreed top level: one folder per business concept in the Business Concepts note's order, the two
# adapter/program groups, the two public import paths (ADR 0002), the domain model, and shared plumbing.
AGREED = frozenset({
    "projects", "deliverables", "job_orders", "bays", "drives", "cameras", "studios", "persons", "concerns",
    "integrations", "apps",
    "client", "verbs", "domain",
    "ids", "preview", "verbflow", "vocabulary", "approval", "chat_link", "abang", "lookup", "privacy", "testing",
    "schedule", "schedule_sync", "schedule_read",  # the schedule family stays put (spec #899, out of scope)
    "__init__", "__main__", "py.typed",
})


def top_level() -> set[str]:
    return {path.name.removesuffix(".py") for path in SRC.iterdir() if path.name != "__pycache__" and not path.name.startswith(".")}


class LayoutTest(unittest.TestCase):
    def test_every_top_level_name_is_agreed(self) -> None:
        unknown = sorted(top_level() - AGREED)
        self.assertEqual(unknown, [], "loose module or folder at the top of src/t6: put it in a concept folder")


if __name__ == "__main__":
    unittest.main()
