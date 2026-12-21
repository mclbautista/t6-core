"""The top level of `src/t6` holds only the agreed names (spec #899).

NOT_YET_MOVED lists the modules and packages that still sit at the top and have a ticket to move them. Each
move ticket removes its names from the list; the last ticket empties it. A name that is on neither list fails.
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

NOT_YET_MOVED = frozenset({
    "agent", "bay", "bay_drift", "bay_scan", "bay_scanner", "bay_stamps", "cli", "cli_jo", "cli_studio",
    "concern", "concern_eval_cases", "concern_export", "concern_observe", "concern_scan", "concern_sheet",
    "concern_task", "consumer", "crm", "deliverable", "deliverable_templates", "drive_reads", "drive_verbs",
    "fleet", "floor", "frameio", "frameio_hold", "google", "init_data", "instagantt", "jo_draft", "job_order",
    "list_history", "list_models", "list_names", "list_store", "list_timelines", "list_tokens", "lists", "llm",
    "mcp", "media", "media_links", "media_migration", "notion", "notion_edits", "operator", "ops", "package",
    "person", "planner", "pm_notes", "privacy_build", "project_start", "project_writes", "queue_dismiss",
    "registry", "resolve", "server", "swing_import", "timeline", "timeline_conflicts", "transcribe",
    "transcript", "verb_calls", "version", "vfxprep", "vfxprep_export", "vfxprep_grant", "vfxprep_plans",
    "vfxprep_premiere", "vfxprep_read", "vfxprep_record", "vfxprep_rules", "vfxprep_stored", "vfxprep_undo",
    "vfxprep_verbs", "vfxprep_writes", "wheel", "worker",
})


def top_level() -> set[str]:
    return {path.name.removesuffix(".py") for path in SRC.iterdir() if path.name != "__pycache__" and not path.name.startswith(".")}


class LayoutTest(unittest.TestCase):
    def test_the_two_lists_do_not_overlap(self) -> None:
        self.assertEqual(AGREED & NOT_YET_MOVED, frozenset())

    def test_every_top_level_name_is_agreed_or_listed_as_not_yet_moved(self) -> None:
        unknown = sorted(top_level() - AGREED - NOT_YET_MOVED)
        self.assertEqual(unknown, [], "loose module or folder at the top of src/t6: put it in a concept folder")

    def test_a_moved_name_is_taken_off_the_not_yet_moved_list(self) -> None:
        gone = sorted(NOT_YET_MOVED - top_level())
        self.assertEqual(gone, [], "moved: remove it from NOT_YET_MOVED")


if __name__ == "__main__":
    unittest.main()
