import unittest

from t6.notion.package_specs import ChecklistItem, PackageSpecReader
from t6.notion.testing import FakeNotion, package_spec_properties


class PackageSpecReaderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fake = FakeNotion()
        self.fake.add_snapshot_data_source("specs", "package_specs")
        self.general = self.fake.add_page("specs", package_spec_properties(
            package_kind="Color", version="1", advisory_items=("Picture lock", "Reference"),
        ))
        self.client = self.fake.add_page("specs", package_spec_properties(
            package_kind="Color", client_spec="Studio A", version="2.1",
            advisory_items=("Reference",), blocking_items=("  EDL  ",),
        ))
        self.fake.add_page("specs", package_spec_properties(package_kind="Sound", version="1"))
        notion = self.fake.client()
        self.addCleanup(notion.close)
        self.reader = PackageSpecReader(notion, "specs")

    def test_general_spec_is_all_advisory(self) -> None:
        spec, = self.reader.find("Color")
        self.assertEqual((spec.page_id, spec.package_kind, spec.client_spec, spec.version),
                         (self.general["id"], "Color", None, "1"))
        self.assertEqual(spec.items, (ChecklistItem("Picture lock"), ChecklistItem("Reference")))

    def test_client_spec_and_blocking_items(self) -> None:
        spec, = self.reader.find("Color", "Studio A")
        self.assertEqual((spec.page_id, spec.version), (self.client["id"], "2.1"))
        self.assertEqual(spec.items, (ChecklistItem("Reference"), ChecklistItem("EDL", True)))
        self.assertEqual(self.reader.find("Color", "other"), ())
        self.assertTrue(all(request.method == "POST" and request.url.path.endswith("/query")
                            for request in self.fake.requests))

    def test_a_kind_prefix_sets_the_item_kind_and_leaves_the_text(self) -> None:
        self.fake.add_page("specs", package_spec_properties(
            package_kind="vfx_prep", version="1", advisory_items=("MISE: Notes", "plain line", "mise:"),
            blocking_items=("mise: Project file copied", "Pipeline:  Plates nested", "handoff: Sheet sent", "other: Not a kind"),
        ))
        spec, = self.reader.find("vfx_prep")
        self.assertEqual(spec.items, (
            ChecklistItem("Notes", False, "mise"), ChecklistItem("plain line"), ChecklistItem("mise:"),
            ChecklistItem("Project file copied", True, "mise"), ChecklistItem("Plates nested", True, "pipeline"),
            ChecklistItem("Sheet sent", True, "handoff"), ChecklistItem("other: Not a kind", True),
        ))

    def test_archived_and_duplicate_rows(self) -> None:
        self.fake.add_page("specs", package_spec_properties(package_kind="Color", version="3"))
        archived = self.fake.add_page("specs", package_spec_properties(package_kind="Color", version="4"))
        self.fake._pages[archived["id"]]["archived"] = True
        self.assertEqual([spec.version for spec in self.reader.find("Color")], ["1", "3"])

    def test_a_renamed_property_does_not_break_reads(self) -> None:
        for name, renamed in (("Package kind", "Kind of package"), ("Client spec", "For client"), ("Version", "Rev"),
                              ("Advisory items", "Nice to have"), ("Blocking items", "Must have")):
            self.fake.rename_property("specs", name, renamed)
        spec, = self.reader.find("Color", "Studio A")
        self.assertEqual((spec.version, spec.items), ("2.1", (ChecklistItem("Reference"), ChecklistItem("EDL", True))))
        query, = [r for r in self.fake.requests if r.url.path.endswith("/query")][-1:]
        self.assertNotIn(b"Package kind", query.content)

    def test_missing_version_is_not_silently_used(self) -> None:
        self.fake.add_page("specs", package_spec_properties(package_kind="Sound", version=""))
        with self.assertRaisesRegex(ValueError, "has no version"):
            self.reader.find("Sound")


if __name__ == "__main__":
    unittest.main()
