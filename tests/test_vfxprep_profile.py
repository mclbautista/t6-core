"""Show profile (t6-core#784): Notion model, studio defaults, snapshot stored on the Package."""

from __future__ import annotations

import unittest
from typing import Any

from test_person import MemoryRegistry
from t6.ids import EntityKind, T6Id
from t6.integrations.notion.package_specs import PackageSpecReader
from t6.integrations.notion.show_profiles import ShowProfileReader
from t6.integrations.notion.testing import FakeNotion, package_spec_properties, show_profile_properties
from t6.deliverables.package import PackageStore
from t6.preview import PreviewTokens
from t6.verbs import Ambiguous, Done, Preview, Refused
from t6.deliverables.vfxprep.rules import RULES
from t6.deliverables.vfxprep.rules.profile import (
    DEFAULT_CATEGORY_RULES, DEFAULT_FRAME_RATE, DEFAULT_GRAPHICS_TRACK, DEFAULT_NAMING_PATTERN,
    DEFAULT_SHOT_CODE_PATTERN, DEFAULT_TRACK_NAMES, ProfileError, resolve_profile,
)


class ProfileDefaultsTests(unittest.TestCase):
    def test_no_page_is_all_defaults(self) -> None:
        profile = resolve_profile("SHW")
        self.assertEqual(profile["source"], "default")
        self.assertEqual(profile["version"], "default")
        self.assertEqual(profile["track_names"], {"V1": "PL01", "V2": "EL01"})
        self.assertEqual(profile["graphics_track"], DEFAULT_GRAPHICS_TRACK)
        self.assertEqual(profile["frame_rate"], DEFAULT_FRAME_RATE)
        self.assertEqual(profile["naming_pattern"], DEFAULT_NAMING_PATTERN)
        self.assertEqual(profile["shot_code_pattern"], DEFAULT_SHOT_CODE_PATTERN)
        self.assertEqual([tuple(rule) for rule in profile["category_rules"]], list(DEFAULT_CATEGORY_RULES))
        self.assertEqual(DEFAULT_CATEGORY_RULES, tuple((c, k, rx.pattern) for c, k, rx in RULES))

    def test_blank_fields_take_defaults_and_set_fields_win(self) -> None:
        profile = resolve_profile("SHW", page_id="p", version="3", graphics_track="  ", track_names="\n",
                                  shot_code_pattern=None, frame_rate=23.976, naming_pattern="")
        self.assertEqual((profile["source"], profile["version"], profile["page_id"]), ("notion", "3", "p"))
        self.assertEqual(profile["graphics_track"], DEFAULT_GRAPHICS_TRACK)
        self.assertEqual(profile["track_names"], DEFAULT_TRACK_NAMES)
        self.assertEqual(profile["frame_rate"], 23.976)
        profile = resolve_profile("SHW", page_id="p", version="1", graphics_track="V5", track_names="V1 = A\nV2 = B\nV3=C",
                                  category_rules="Crowd | Green | crowd\nOther | Cream | .")
        self.assertEqual((profile["graphics_track"], profile["track_names"]), ("V5", {"V1": "A", "V2": "B", "V3": "C"}))
        self.assertEqual(profile["category_rules"], [["Crowd", "Green", "crowd"], ["Other", "Cream", "."]])

    def test_bad_text_is_refused(self) -> None:
        for field, value in (("graphics_track", "3"), ("track_names", "V1 PL01"), ("track_names", "V1 = A\nV1 = B"),
                             ("track_names", "V1 = A\nV2 = A"), ("shot_code_pattern", "("), ("frame_rate", -1),
                             ("naming_pattern", "{shot}_{x}_{track}"), ("naming_pattern", "{shot}_{task}"),
                             ("category_rules", "Crowd | Green"), ("category_rules", "A | B | (")):
            with self.subTest(field=field, value=value), self.assertRaises(ProfileError):
                resolve_profile("SHW", page_id="p", version="1", **{field: value})  # type: ignore[arg-type]
        with self.assertRaises(ProfileError):
            resolve_profile("SHW", page_id="p", version=" ")
        with self.assertRaises(ProfileError):
            resolve_profile(" ")


class ShowProfileReaderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fake = FakeNotion()
        self.fake.add_snapshot_data_source("profiles", "show_profiles")
        self.page = self.fake.add_page("profiles", show_profile_properties(show="SHW", version="2", frame_rate=25, track_names="V1 = BG01"))
        self.fake.add_page("profiles", show_profile_properties(show="OTHER", version="9"))
        notion = self.fake.client()
        self.addCleanup(notion.close)
        self.reader = ShowProfileReader(notion, "profiles")

    def test_reads_the_page_and_fills_defaults(self) -> None:
        profile, = self.reader.find("SHW")
        self.assertEqual((profile["page_id"], profile["version"], profile["frame_rate"]), (self.page["id"], "2", 25.0))
        self.assertEqual(profile["track_names"], {"V1": "BG01"})
        self.assertEqual(profile["graphics_track"], DEFAULT_GRAPHICS_TRACK)
        self.assertEqual(profile["naming_pattern"], DEFAULT_NAMING_PATTERN)

    def test_unknown_show_gets_defaults(self) -> None:
        profile, = self.reader.find("NOPE")
        self.assertEqual((profile["source"], profile["version"]), ("default", "default"))

    def test_duplicates_visible_and_bad_page_names_the_page(self) -> None:
        self.fake.add_page("profiles", show_profile_properties(show="SHW", version="3"))
        self.assertEqual(len(self.reader.find("SHW")), 2)
        bad = self.fake.add_page("profiles", show_profile_properties(show="BAD", graphics_track="x"))
        with self.assertRaisesRegex(ProfileError, bad["id"]):
            self.reader.find("BAD")


class ProfileSnapshotOnPackageTests(unittest.TestCase):
    def setUp(self) -> None:
        from t6.projects.registry import Registered
        self.registry = MemoryRegistry()
        self.addCleanup(self.registry.db.close)
        self.registry._new_id = lambda: str(T6Id.mint(EntityKind.PROJECT))
        project = self.registry.register(actor="setup", idempotency_key="setup", notion_page_id="project")
        assert isinstance(project, Registered)
        with self.registry._transaction() as db:
            db.execute("INSERT INTO persons VALUES ('sender', 'staff', '[]', '[]', NULL, 0, 1)")
            db.execute("INSERT INTO persons VALUES ('recipient', 'staff', '[]', '[]', NULL, 0, 1)")
            db.execute("INSERT INTO deliverables VALUES (?, ?, ?, NULL, NULL, NULL)", ("cut", project.project.id, "FTR"))
        self.fake = FakeNotion()
        self.fake.add_snapshot_data_source("specs", "package_specs")
        self.fake.add_snapshot_data_source("profiles", "show_profiles")
        self.fake.add_page("specs", package_spec_properties(package_kind="vfx_prep", version="1", blocking_items=("Plates linked",)))
        self.page = self.fake.add_page("profiles", show_profile_properties(show="SHW", version="1", frame_rate=25))
        notion = self.fake.client()
        self.addCleanup(notion.close)
        self.store = PackageStore(self.registry, PreviewTokens("secret"), PackageSpecReader(notion, "specs"), ShowProfileReader(notion, "profiles"))
        self.values = {"deliverable": "cut", "kind": "vfx_prep", "to": "Assistant", "recipient": "recipient", "show": "SHW"}

    def prepare(self, key: str) -> Any:
        preview = self.store.write("prepare", self.values, actor="sender", idempotency_key=key)
        assert isinstance(preview, Preview)
        self.assertIn("show_profile", preview.plan["spec"])
        done = self.store.write("prepare", self.values, actor="sender", idempotency_key=key, confirm=preview.token)
        assert isinstance(done, Done)
        return done.result["package_id"]

    def test_snapshot_is_stored_with_its_version_and_survives_edits(self) -> None:
        package = self.prepare("one")
        stored = self.store.get(package)["spec"]["show_profile"]  # type: ignore[index]
        self.assertEqual((stored["version"], stored["frame_rate"], stored["source"]), ("1", 25.0, "notion"))
        self.fake._pages[self.page["id"]]["properties"] = show_profile_properties(show="SHW", version="2", frame_rate=30)
        self.assertEqual(self.store.get(package)["spec"]["show_profile"]["version"], "1")  # type: ignore[index]
        later = self.prepare("two")
        self.assertEqual(self.store.get(later)["spec"]["show_profile"]["version"], "2")  # type: ignore[index]

    def test_profile_edit_between_preview_and_confirm_refuses(self) -> None:
        preview = self.store.write("prepare", self.values, actor="sender", idempotency_key="k")
        assert isinstance(preview, Preview)
        self.fake._pages[self.page["id"]]["properties"] = show_profile_properties(show="SHW", version="2")
        result = self.store.write("prepare", self.values, actor="sender", idempotency_key="k", confirm=preview.token)
        assert isinstance(result, Refused)
        self.assertEqual(result.rule, "package_changed")

    def test_default_profile_when_show_has_no_page_and_no_show_means_no_profile(self) -> None:
        self.values["show"] = "NEW"
        package = self.prepare_default()
        self.assertEqual(self.store.get(package)["spec"]["show_profile"]["version"], "default")  # type: ignore[index]
        del self.values["show"]
        preview = self.store.write("prepare", self.values, actor="sender", idempotency_key="plain")
        assert isinstance(preview, Preview)
        self.assertNotIn("show_profile", preview.plan["spec"])

    def prepare_default(self) -> str:
        preview = self.store.write("prepare", self.values, actor="sender", idempotency_key="d")
        assert isinstance(preview, Preview)
        done = self.store.write("prepare", self.values, actor="sender", idempotency_key="d", confirm=preview.token)
        assert isinstance(done, Done)
        return str(done.result["package_id"])

    def test_bad_profile_refuses_prepare(self) -> None:
        self.fake._pages[self.page["id"]]["properties"] = show_profile_properties(show="SHW", graphics_track="x")
        result = self.store.write("prepare", self.values, actor="sender", idempotency_key="bad")
        assert isinstance(result, Refused)
        self.assertEqual(result.rule, "profile")

    def test_duplicate_profiles_are_ambiguous(self) -> None:
        self.fake.add_page("profiles", show_profile_properties(show="SHW", version="3"))
        self.assertIsInstance(self.store.write("prepare", self.values, actor="sender", idempotency_key="amb"), Ambiguous)


if __name__ == "__main__":
    unittest.main()
