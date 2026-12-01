"""vfxprep rules (#782, spec #771): naming, categories, marker note, rename sheet codec."""

import ast
import json
import unittest
from pathlib import Path

from t6.domain import vfxprep_rules as v

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "vfxprep" / "manual_run.json").read_text())
RULES = tuple(v.CategoryRule(r["category"], tuple(r["words"]), r["priority"], r["colour"]) for r in FIXTURE["rules"])
DEFAULT = v.CategoryRule(FIXTURE["default"]["category"], (), 0, FIXTURE["default"]["colour"])


class NamingTests(unittest.TestCase):
    def test_manual_run_names(self) -> None:
        for s in FIXTURE["shots"]:
            with self.subTest(s["name"]):
                self.assertEqual(v.shot_name(s["code"], s["category"], s["task"], s["track"]), s["name"])

    def test_task_text_is_made_safe_for_a_name(self) -> None:
        self.assertEqual(v.clean_task("  Remove  wire_on /left, actor "), "Remove-wire-on-left-actor")

    def test_empty_task_takes_the_trailing_slot_and_track_is_last(self) -> None:
        self.assertEqual(v.shot_name("A1", "COMP", "", "EL01"), "A1_COMP_EL01")
        self.assertEqual(v.shot_name("A1", "COMP", " / ", "EL01"), "A1_COMP_EL01")

    def test_bad_parts_are_refused(self) -> None:
        for args in [("", "C", "t", "PL01"), ("A_1", "C", "t", "PL01"), ("A1", "", "t", "PL01"),
                     ("A1", "C_D", "t", "PL01"), ("A1", "C", "t", ""), ("A1", "C", "t", "P L")]:
            with self.subTest(args), self.assertRaises(v.VfxprepRuleError):
                v.shot_name(*args)


class CategoryTests(unittest.TestCase):
    def test_manual_run_categories(self) -> None:
        for s in FIXTURE["shots"]:
            with self.subTest(s["text"]):
                self.assertEqual(v.categorize(s["text"], RULES, DEFAULT).category, s["category"])

    def test_priority_beats_order_and_ties_go_to_the_first_rule(self) -> None:
        self.assertEqual(v.categorize("sky comp wire", RULES, DEFAULT).category, "CLEANUP")
        self.assertEqual(v.categorize("wire phone", RULES, DEFAULT).category, "CLEANUP")

    def test_whole_words_only_and_case_blind(self) -> None:
        self.assertEqual(v.categorize("WIRE", RULES, DEFAULT).colour, "Green")
        self.assertEqual(v.categorize("wireless", RULES, DEFAULT).category, "MISC")


class NoteTests(unittest.TestCase):
    def test_round_trip(self) -> None:
        for s in FIXTURE["shots"]:
            with self.subTest(s["code"]):
                note = v.MarkerNote(s["code"], s["category"], s["text"])
                self.assertEqual(v.parse_note(v.format_note(note)), note)

    def test_text_may_hold_the_separator_because_the_parse_reads_from_the_end(self) -> None:
        note = v.MarkerNote("A1", "COMP", "a | b | c")
        self.assertEqual(v.parse_note(v.format_note(note)), note)

    def test_format_is_text_category_code(self) -> None:
        self.assertEqual(v.format_note(v.MarkerNote("A1", "COMP", "sky")), "sky | COMP | A1")

    def test_what_does_not_fit_is_refused(self) -> None:
        for bad in ["", "sky", "sky | COMP", "sky | COMP | ", "sky | | A1", "sky | CO MP | A1",
                    "sky | COMP | A_1", "sky | COMP | A1 ", "sky\n | COMP | A1", "sky | COMP | A1 | extra x"]:
            with self.subTest(bad), self.assertRaises(v.VfxprepRuleError):
                v.parse_note(bad)

    def test_format_refuses_what_the_parser_would(self) -> None:
        for note in [v.MarkerNote("", "C", "t"), v.MarkerNote("A1", "C D", "t"), v.MarkerNote("A1", "C", "a\nb")]:
            with self.subTest(note), self.assertRaises(v.VfxprepRuleError):
                v.format_note(note)


class SheetCodecTests(unittest.TestCase):
    KEY = v.StableKey("Main Cut v3", "PL01", "01:02:03:04")

    def test_key_round_trip_and_format(self) -> None:
        self.assertEqual(v.format_key(self.KEY), "Main Cut v3 | PL01 | 01:02:03:04")
        self.assertEqual(v.parse_key(v.format_key(self.KEY)), self.KEY)

    def test_key_timeline_may_hold_the_separator(self) -> None:
        key = v.StableKey("a | b", "EL01", "10:00:00;00")
        self.assertEqual(v.parse_key(v.format_key(key)), key)

    def test_bad_keys_are_refused(self) -> None:
        for bad in ["", "PL01 | 01:02:03:04", "T | PL01 | 1:2:3", " | PL01 | 01:02:03:04", "T |  | 01:02:03:04"]:
            with self.subTest(bad), self.assertRaises(v.VfxprepRuleError):
                v.parse_key(bad)
        with self.assertRaises(v.VfxprepRuleError):
            v.format_key(v.StableKey("T", "P | L", "01:02:03:04"))

    def test_row_round_trip_writes_underscore_as_comma_and_key_last(self) -> None:
        for s in FIXTURE["shots"]:
            with self.subTest(s["name"]):
                row = v.encode_row(s["name"], self.KEY, ("A", "B"))
                self.assertEqual(row[:2], ["A", "B"])
                self.assertNotIn("_", row[2])
                self.assertEqual(row[2], s["name"].replace("_", ","))
                self.assertEqual(row[-1], v.format_key(self.KEY))
                self.assertEqual(v.decode_row(row), (s["name"], self.KEY))

    def test_decode_ignores_extra_cells_before_the_name_and_trims_cells(self) -> None:
        row = [" x ", " A1,COMP,PL01 ", f" {v.format_key(self.KEY)} "]
        self.assertEqual(v.decode_row(row), ("A1_COMP_PL01", self.KEY))

    def test_bad_rows_are_refused(self) -> None:
        good = v.format_key(self.KEY)
        for row in [[], [good], ["", good], ["A1,COMP", ""], ["A1,COMP", "not a key"], ["A1,COMP", good, "extra"],
                    ["A 1,COMP", good], ["A1,,COMP", good]]:
            with self.subTest(row), self.assertRaises(v.VfxprepRuleError):
                v.decode_row(row)

    def test_encode_refuses_a_name_that_holds_a_comma(self) -> None:
        with self.assertRaises(v.VfxprepRuleError):
            v.encode_row("A1_C,D_PL01", self.KEY)


class PurityTests(unittest.TestCase):
    def test_module_imports_only_the_standard_library(self) -> None:
        tree = ast.parse(Path(v.__file__).read_text())
        stdlib = __import__("sys").stdlib_module_names
        for node in ast.walk(tree):
            names = [a.name for a in node.names] if isinstance(node, ast.Import) else (
                [node.module or ""] if isinstance(node, ast.ImportFrom) else [])
            for name in names:
                self.assertIn(name.split(".")[0], stdlib | {"t6"}, name)
                if name.startswith("t6"):
                    self.assertTrue(name.startswith("t6.domain"), name)


if __name__ == "__main__":
    unittest.main()
