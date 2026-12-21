"""#782: vfxprep rules module. Naming, categories, marker note and rename sheet codec, all pure."""

from __future__ import annotations

import json
import unittest
from dataclasses import replace
from pathlib import Path
from typing import Any

from t6.deliverables.vfxprep.rules import (
    Note,
    NoteError,
    SheetError,
    categorize,
    decode_row,
    decode_sheet,
    encode_name,
    encode_sheet,
    format_note,
    parse_note,
    shot_name,
    slug,
)

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "vfxprep_manual_run.json").read_text())
ROWS: list[dict[str, Any]] = FIXTURE["rows"]

OCF = "A001C001_260101AB"


class NamingTests(unittest.TestCase):
    def test_names_match_the_manual_run(self) -> None:
        for row in ROWS:
            with self.subTest(row["expected_name"]):
                got = shot_name(row["shot_id"], row["category"], row["task"], row["track"])
                self.assertEqual(got, row["expected_name"])

    def test_empty_task_lets_the_track_take_the_trailing_slot(self) -> None:
        self.assertEqual(shot_name("SHW_0390", "Cleanup", "", "PL01"), "SHW_0390_Cleanup_PL01")
        self.assertEqual(shot_name("SHW_0390", "Cleanup", None, "PL01"), "SHW_0390_Cleanup_PL01")

    def test_track_is_always_appended(self) -> None:
        self.assertTrue(shot_name("SHW_1", "CG", "x", "EL01").endswith("_EL01"))

    def test_no_category_is_untagged(self) -> None:
        self.assertEqual(shot_name("SHW_1", None, "x", "PL01"), "SHW_1_Untagged_x_PL01")

    def test_slug_keeps_letters_digits_and_hyphens_only(self) -> None:
        self.assertEqual(slug("Body & creature"), "Body-creature")
        self.assertEqual(slug("a,b_c"), "a-b-c")
        self.assertEqual(slug(None), "")
        self.assertEqual(slug("  --  "), "")

    def test_slug_cuts_at_forty_without_a_trailing_hyphen(self) -> None:
        self.assertEqual(len(slug("x" * 60)), 40)
        self.assertFalse(slug("word " * 20).endswith("-"))

    def test_names_never_hold_a_comma_or_a_space(self) -> None:
        name = shot_name("SHW_1", "Body & creature", "a, b; c", "PL01")
        self.assertNotIn(",", name)
        self.assertNotIn(" ", name)


class CategoryTests(unittest.TestCase):
    def test_categories_match_the_manual_run(self) -> None:
        for row in ROWS:
            with self.subTest(row["shot_id"] + row["task"]):
                result = categorize(row["task"])
                self.assertEqual(result.category, row["category"])
                self.assertEqual(result.colour, row["colour"])
                if "matches" in row:
                    self.assertEqual(list(result.matches), row["matches"])

    def test_priority_decides_the_primary_category(self) -> None:
        result = categorize("remove wire, add blood")
        self.assertEqual(result.category, "Body & creature")
        self.assertEqual(list(result.matches), ["Body & creature", "Cleanup"])

    def test_cg_outranks_everything(self) -> None:
        result = categorize("CG bullet and blood")
        self.assertEqual((result.category, result.colour), ("CG", "Purple"))

    def test_no_text_is_untagged_yellow(self) -> None:
        for text in (None, "", "   "):
            result = categorize(text)
            self.assertEqual((result.category, result.colour, result.matches), (None, "Yellow", ()))

    def test_unmatched_text_is_other_cream(self) -> None:
        result = categorize("make it pop")
        self.assertEqual((result.category, result.colour, result.matches), ("Other", "Cream", ()))

    def test_show_rules_replace_the_studio_rules(self) -> None:
        rules = [["Crowd", "Teal", "crowd"], ["Wire", "Orange", "wire"]]
        result = categorize("remove wire in crowd", rules)
        self.assertEqual((result.category, result.colour, result.matches), ("Crowd", "Teal", ("Crowd", "Wire")))
        self.assertEqual(categorize("cg dove", rules).category, "Other")  # a studio rule does not apply to a show with its own rules
        self.assertIsNone(categorize(None, rules).category)

    def test_word_boundaries_hold(self) -> None:
        self.assertEqual(categorize("cgi sky").category, "Other")
        self.assertEqual(categorize("fireplace").category, "Other")


class NoteTests(unittest.TestCase):
    CASES = {
        "full": f"Cinema lights\nCategory: Cleanup\nOCF: {OCF} | Src TC In 19:19:44:09 Out 19:19:52:03\nPremiere SEQ V15 clip #0",
        "no text": f"OCF: {OCF} | Src TC In 21:02:44:00 Out 21:02:47:16\nPremiere SEQ V15 clip #1",
        "clamped": "x\nCategory: CG\nOCF: A1 | Src TC In 01:00:00:00 Out 01:00:01:00 (clip ends early)\nPremiere S V15 clip #9",
        "no ocf line": "Cleanup text\nCategory: Cleanup\nPremiere SEQ V15 clip #3",
        "none under": "cg mosquito\nCategory: CG\nOCF: none under this graphic\nPremiere SEQ V15 clip #282",
        "text that looks like fields": (
            "OCF: fake | Src TC In 00:00:00:00 Out 00:00:00:01\nCategory: Cleanup\n"
            "OCF: REAL | Src TC In 02:00:00:00 Out 02:00:00:10\nPremiere S V15 clip #5"
        ),
        "multi line": "line one\nline two\nCategory: Comp\nOCF: Z | Src TC In 03:00:00:00 Out 03:00:00:05\nPremiere S V15 clip #6",
    }

    def test_every_case_round_trips(self) -> None:
        for name, text in self.CASES.items():
            with self.subTest(name):
                note = parse_note(text)
                self.assertEqual(format_note(note), text)
                self.assertEqual(parse_note(format_note(note)), note)

    def test_fields_are_read_from_the_end(self) -> None:
        note = parse_note(self.CASES["text that looks like fields"])
        self.assertEqual(note.ocf, "REAL")
        self.assertEqual(note.src_tc_in, "02:00:00:00")
        self.assertEqual(note.category, "Cleanup")
        self.assertTrue((note.description or "").startswith("OCF: fake"))
        self.assertEqual((note.sequence, note.track, note.clip_index), ("S", "V15", 5))

    def test_clamped_and_none_under(self) -> None:
        self.assertTrue(parse_note(self.CASES["clamped"]).clamped)
        under = parse_note(self.CASES["none under"])
        self.assertIsNone(under.ocf)
        self.assertTrue(under.has_ocf_line)
        self.assertFalse(parse_note(self.CASES["no ocf line"]).has_ocf_line)

    def test_note_with_no_description_has_none(self) -> None:
        note = parse_note(self.CASES["no text"])
        self.assertIsNone(note.description)
        self.assertIsNone(note.category)

    def test_bad_notes_are_refused(self) -> None:
        bad: dict[str, Any] = {
            "empty": "",
            "none": None,
            "not text": 5,
            "no premiere line": "no premiere line",
            "premiere line not last": "Premiere S V15 clip #1\nextra",
            "description without category": "text\nPremiere S V15 clip #1",
            "bad timecode": "Category: A\nOCF: A | Src TC In 1:00:00:00 Out 01:00:00:01\nPremiere S V15 clip #1",
            "bad clip index": "Premiere S V15 clip #x",
            "negative clip index": "Premiere S V15 clip #-1",
            "track not V<n>": "Premiere S A1 clip #1",
            "trailing space": "Premiere S V15 clip #1 ",
            "windows line ends": "Category: A\r\nPremiere S V15 clip #1",
            "category line only": "Category: A",
        }
        for name, text in bad.items():
            with self.subTest(name), self.assertRaises(NoteError):
                parse_note(text)

    def test_format_refuses_what_it_could_not_read_back(self) -> None:
        no_category = Note(
            description="x", category=None, ocf=None, src_tc_in=None, src_tc_out=None, clamped=False,
            has_ocf_line=False, sequence="S", track="V15", clip_index=1,
        )
        with self.assertRaises(NoteError):
            format_note(no_category)
        with self.assertRaises(NoteError):
            format_note(replace(no_category, description=None, src_tc_in="01:00:00:00"))


STABLE_A = "SHW FTR v2|PL01|01:29:40:22"
STABLE_B = "SHW FTR v2|PL01|01:30:39:16"
KEY_C = "SHW FTR v2|EL01|01:37:54:13"


class SheetTests(unittest.TestCase):
    PAIRS = [
        ("SHW_0360_Body-creature_VEINS_PL01", STABLE_A),
        ("SHW_0390_Untagged_PL01", STABLE_B),
        ("SHW_0610_Replacement_LEG-Replacement_EL01", KEY_C),
    ]

    def test_underscore_is_written_as_comma(self) -> None:
        self.assertEqual(encode_name("SHW_0360_VEINS_PL01"), "SHW,0360,VEINS,PL01")

    def test_name_with_a_comma_cannot_be_encoded(self) -> None:
        with self.assertRaises(SheetError):
            encode_name("a,b")

    def test_sheet_round_trips(self) -> None:
        text = encode_sheet(self.PAIRS)
        self.assertEqual(text.splitlines()[0], "name,stable_key")
        self.assertIn('"SHW,0360,Body-creature,VEINS,PL01"', text.splitlines()[1])
        self.assertEqual(decode_sheet(text), {key: name for name, key in self.PAIRS})

    def test_split_cell_form_reads_the_same(self) -> None:
        text = "name,stable_key\n" + "\n".join(f"{n.replace('_', ',')},{k}" for n, k in self.PAIRS) + "\n"
        self.assertEqual(decode_sheet(text), {key: name for name, key in self.PAIRS})

    def test_last_cell_is_the_key(self) -> None:
        self.assertEqual(decode_row(["SHW", "0390", "Untagged2", "PL01", STABLE_B]), ("SHW_0390_Untagged2_PL01", STABLE_B))
        self.assertEqual(decode_row(["SHW,0390,Untagged,PL01", STABLE_B]), ("SHW_0390_Untagged_PL01", STABLE_B))

    def test_edited_rows_are_read_with_the_bom_and_blank_lines(self) -> None:
        text = f'﻿name,stable_key\n"SHW,0360,Body-creature,VEINS,PL01",{STABLE_A}\n\n,,\nSHW,0390,Untagged2,PL01,{STABLE_B}\n'
        self.assertEqual(
            decode_sheet(text),
            {STABLE_A: "SHW_0360_Body-creature_VEINS_PL01", STABLE_B: "SHW_0390_Untagged2_PL01"},
        )

    def test_key_with_spaces_is_kept_exact(self) -> None:
        self.assertEqual(decode_sheet(encode_sheet([("A_B", "main tl|PL01|01:00:00:00")])), {"main tl|PL01|01:00:00:00": "A_B"})

    def test_bad_sheets_are_refused(self) -> None:
        bad = {
            "row with one cell": "name,stable_key\nonly\n",
            "duplicate key": f"name,stable_key\nA,B,{STABLE_A}\nC,D,{STABLE_A}\n",
            "empty name": f"name,stable_key\n ,{STABLE_A}\n",
            "empty key": "name,stable_key\nA,B, \n",
            "wrong header": f"nom,cle\nA,{STABLE_A}\n",
            "no header": "",
        }
        for name, text in bad.items():
            with self.subTest(name), self.assertRaises(SheetError):
                decode_sheet(text)

    def test_encode_refuses_duplicate_keys(self) -> None:
        with self.assertRaises(SheetError):
            encode_sheet([("A", STABLE_A), ("B", STABLE_A)])


if __name__ == "__main__":
    unittest.main()
