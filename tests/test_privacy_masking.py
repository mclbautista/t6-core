"""Contract tests for reversible masking through the public t6.privacy interface.

The regression cases from mclbautista/t6-notion-reports#67 are carried over here:
placeholder variants (case, spacing, missing brackets), one placeholder shared by
two casings of a name, and placeholders the session never issued.
"""

import dataclasses
import unittest
from typing import Any

from t6.privacy import Leak, Masked, Person, Project, Registry, Session, Unresolved, pseudonymize


def registry() -> Registry:
    return Registry(
        people=[Person("Marco Rossi", aliases=["Marco", "Rossi"], handles=["@marcor"])],
        projects=[Project("Other Show", code="OS1"), Project("Own Show", code="OWN")],
        ids=["123456789"],
    )


@dataclasses.dataclass(frozen=True)
class Change:
    text: str
    quote: str
    line_id: int


@dataclasses.dataclass(frozen=True)
class Reply:
    changes: tuple[Change, ...]
    concerns: list[str]
    notes: dict[str, str]


class PseudonymizeTests(unittest.TestCase):
    def test_returns_masked_text_and_session(self) -> None:
        masked, session = pseudonymize("Marco confirmed Other Show 123456789", registry())
        self.assertIsInstance(masked, Masked)
        self.assertIsInstance(session, Session)
        self.assertEqual(masked.text, "[person 1] confirmed [project 1] [id 1]")

    def test_masked_is_not_a_plain_string(self) -> None:
        masked, _ = pseudonymize("Marco", registry())
        self.assertNotIsInstance(masked, str)

    def test_every_registered_form_is_masked(self) -> None:
        masked, session = pseudonymize("Marco Rossi, Marco, Rossi, @marcor, OS1, Other Show and 123456789", registry())
        self.assertEqual(session.leaks(masked.text), [])
        for raw in ("Marco Rossi", "Marco", "Rossi", "@marcor", "OS1", "Other Show", "123456789"):
            self.assertNotIn(raw.casefold(), masked.text.casefold())

    def test_matching_is_by_whole_word(self) -> None:
        masked, _ = pseudonymize("Marcos and 1234567890 and BOS1", registry())
        self.assertEqual(masked.text, "Marcos and 1234567890 and BOS1")

    def test_matching_ignores_case(self) -> None:
        masked, _ = pseudonymize("marco and OTHER SHOW", registry())
        self.assertEqual(masked.text, "[person 1] and [project 1]")

    def test_names_in_allow_stay_unmasked(self) -> None:
        masked, _ = pseudonymize("Own Show (OWN) with Marco", registry(), allow=["Own Show", "own"])
        self.assertEqual(masked.text, "Own Show (OWN) with [person 1]")

    def test_allowed_longer_name_is_not_masked_by_a_shorter_one(self) -> None:
        reg = Registry(people=[Person("Show")], projects=[Project("Own Show")])
        masked, _ = pseudonymize("Own Show and Show", reg, allow=["Own Show"])
        self.assertEqual(masked.text, "Own Show and [person 1]")

    def test_two_casings_share_one_placeholder(self) -> None:
        masked, session = pseudonymize("Marco said MARCO", registry())
        self.assertEqual(masked.text, "[person 1] said [person 1]")
        self.assertEqual(session.restore("[person 1] and [PERSON 1]"), "Marco and Marco")

    def test_distinct_names_get_numbered_placeholders(self) -> None:
        masked, _ = pseudonymize("Marco and Rossi on Other Show and OS1", registry())
        self.assertEqual(masked.text, "[person 1] and [person 2] on [project 1] and [project 2]")

    def test_session_masks_more_fields_with_the_same_placeholders(self) -> None:
        masked, session = pseudonymize("Marco on Other Show", registry())
        second = session.mask("Other Show and Own Show")
        self.assertIsInstance(second, Masked)
        self.assertEqual(masked.text, "[person 1] on [project 1]")
        self.assertEqual(second.text, "[project 1] and [project 2]")
        self.assertEqual(session.restore("[project 2] after [person 1]"), "Own Show after Marco")


class RestoreTests(unittest.TestCase):
    def setUp(self) -> None:
        _, self.session = pseudonymize("Waiting for Marco", registry())

    def test_placeholder_variants_restore_the_original(self) -> None:
        variants = [
            "[person 1]", "[Person 1]", "[PERSON 1]", "[person  1]",
            "person 1", "[person 1 ]", "[ person1 ]", "[ PERSON 1 ]",
        ]
        for token in variants:
            with self.subTest(token=token):
                self.assertEqual(self.session.restore(f"Waiting for {token}"), "Waiting for Marco")

    def test_placeholder_the_session_did_not_issue_raises_unresolved(self) -> None:
        with self.assertRaises(Unresolved) as caught:
            self.session.restore("Waiting for [person 1] and [person 8]")
        self.assertEqual(caught.exception.tokens, (("", "[person 8]"),))

    def test_unissued_placeholder_is_not_restored_to_another_name(self) -> None:
        _, session = pseudonymize("Marco and 123456789", registry())
        with self.assertRaises(Unresolved) as caught:
            session.restore("[id 1] and [id 2]")
        self.assertEqual(caught.exception.tokens, (("", "[id 2]"),))

    def test_text_without_placeholders_is_unchanged(self) -> None:
        self.assertEqual(self.session.restore("QC pending"), "QC pending")

    def test_restore_fields_keeps_unissued_strings_and_lists_their_paths(self) -> None:
        reply = {"changes": [{"text": "[person 1] away"}, {"text": "[person 8] away"}, {"text": "[person 9] and [person 8]"}],
                 "note": "[person 1]", "count": 3}
        restored, unresolved = self.session.restore_fields(reply)
        self.assertEqual(restored, {"changes": [{"text": "Marco away"}, {"text": "[person 8] away"},
                                                {"text": "[person 9] and [person 8]"}], "note": "Marco", "count": 3})
        self.assertEqual(unresolved, ["changes[1].text", "changes[2].text"])
        self.assertEqual(self.session.restore_fields("clean")[1], [])

    def test_walks_an_output_model_and_keeps_its_type(self) -> None:
        reply = Reply(
            changes=(Change("Pending [PERSON 1]", "Pending [person  1]", 1),),
            concerns=["person 1 is away"],
            notes={"who": "[ person1 ]"},
        )
        restored = self.session.restore(reply)
        self.assertEqual(
            restored,
            Reply(
                changes=(Change("Pending Marco", "Pending Marco", 1),),
                concerns=["Marco is away"],
                notes={"who": "Marco"},
            ),
        )

    def test_unresolved_reports_every_path_and_restores_nothing(self) -> None:
        reply = Reply(
            changes=(Change("Pending [person 8]", "QC pending", 1),),
            concerns=["[person 1]", "[project 3] late"],
            notes={},
        )
        with self.assertRaises(Unresolved) as caught:
            self.session.restore(reply)
        self.assertEqual(
            caught.exception.tokens,
            (("changes[0].text", "[person 8]"), ("concerns[1]", "[project 3]")),
        )

    def test_walks_pydantic_style_models(self) -> None:
        class Model:
            model_fields: dict[str, Any] = {"who": None, "count": None}

            def __init__(self, who: str, count: int) -> None:
                self.who, self.count = who, count

            def model_copy(self, *, update: dict[str, Any]) -> "Model":
                return Model(update.get("who", self.who), update.get("count", self.count))

        restored = self.session.restore(Model("[PERSON 1 ]", 3))
        self.assertEqual((restored.who, restored.count), ("Marco", 3))

    def test_restores_ids_it_issued(self) -> None:
        _, session = pseudonymize("ping 123456789", registry())
        self.assertEqual(session.restore("ping [ID 1]"), "ping 123456789")


class LeakTests(unittest.TestCase):
    def test_finds_raw_registry_name_in_output_model(self) -> None:
        _, session = pseudonymize("Marco on Other Show", registry())
        reply = Reply(
            changes=(Change("Pending [person 1]", "Rossi said so", 1),),
            concerns=["other show slipped"],
            notes={},
        )
        self.assertEqual(
            session.leaks(reply),
            [Leak("changes[0].quote", "Rossi"), Leak("concerns[0]", "other show")],
        )

    def test_clean_output_has_no_leaks(self) -> None:
        _, session = pseudonymize("Marco", registry())
        self.assertEqual(session.leaks(["[person 1] is away", "QC pending"]), [])

    def test_allowed_names_are_not_leaks(self) -> None:
        _, session = pseudonymize("Own Show", registry(), allow=["Own Show"])
        self.assertEqual(session.leaks("Own Show is on track"), [])


class TrieMatcherEquivalenceTests(unittest.TestCase):
    def test_trie_matcher_matches_naive_alternation_across_presets_and_edge_cases(self) -> None:
        import re
        from t6.privacy.masking import (
            FIXED_TEXT,
            NAMES,
            STRICT,
            MaskOptions,
            _DETECTED_IDS,
            _Matcher,
            _source,
            _terms,
            _key,
        )

        reg = Registry(
            people=(
                Person("Will Smith", aliases=("Will", "W. Smith"), handles=("@wsmith",)),
                Person("Marco Rossi", aliases=("Marco",), handles=("@mrossi",)),
                Person("Acme", aliases=("Acme Studios", "Acme Studios Asia")),
            ),
            projects=(
                Project("Alpha", code="TWO"),
                Project("Alpha Beta", code="AB"),
                Project("Home", code="HM"),
                Project("Café Noir", code="CN"),
            ),
            ids=("1234567", "1234567-99", "PROJ-42"),
        )
        samples = (
            "Will met Will Smith and will call @wsmith (not foo@wsmith) about Alpha Beta and Alpha.",
            "Acme Studios Asia delivered to Acme Studios and Acme with code TWO vs two.",
            "Ping @mrossi or mrossi on CAFÉ   NOIR, Home, PROJ-42, 1234567, 1234567.89, and 1234567-99.",
            "https://notion.so/1234567890abcdef1234567890abcdef and @unknown_handle",
        )
        for options in (MaskOptions(), NAMES, STRICT, FIXED_TEXT):
            terms = tuple(_terms(reg, options))
            ordered = sorted(terms, key=lambda t: len(_key(t.name)), reverse=True)
            naive_sources = [_source(t, options) for t in ordered]
            if options.ids:
                naive_sources.insert(0, f"(?P<detected>(?i:{_DETECTED_IDS}))")
            naive_pat = re.compile("|".join(naive_sources))
            trie_matcher = _Matcher(terms, options, detect_ids=options.ids)
            assert trie_matcher.pattern is not None
            for sample in samples:
                with self.subTest(options=options, sample=sample):
                    naive_spans = [(m.start(), m.end(), m.group(0)) for m in naive_pat.finditer(sample)]
                    trie_spans = [(m.start(), m.end(), m.group(0)) for m in trie_matcher.finditer(sample)]
                    self.assertEqual(trie_spans, naive_spans)

    def test_mask_reply_scales_for_large_project_list_and_reuses_compiled_matcher(self) -> None:
        import time
        from t6.privacy.masking import MaskOptions, mask_reply

        reg = Registry(
            people=[Person(f"Producer {i:03d}") for i in range(150)],
            projects=[Project(f"Feature Film {i:03d}", f"P{i:04d}") for i in range(250)],
        )
        payload = {
            "projects": [
                {
                    "t6_id": f"t6p_{i:032x}",
                    "page_id": f"00000000-0000-0000-0000-{i:012x}",
                    "name": f"Feature Film {i:03d}",
                    "project_code": f"P{i:04d}",
                    "pm_notes": f"Waiting on Producer {i % 150:03d} for Feature Film {i:03d}.",
                }
                for i in range(392)
            ]
        }
        first = Session(reg, options=MaskOptions())
        started = time.process_time()
        second = Session(reg, options=MaskOptions())
        masked = mask_reply(second, payload)
        elapsed = time.process_time() - started
        self.assertIs(first._matcher, second._matcher)
        self.assertIs(second._matcher, second._finder)
        self.assertEqual(masked["projects"][0]["name"], "[project 1]")
        self.assertLess(elapsed, 0.5)


class NumericProjectTimestampTests(unittest.TestCase):
    """Regression tests for mclbautista/t6-core#927."""

    def test_numeric_project_codes_and_names_preserve_iso_dates_and_timestamps(self) -> None:
        from t6.privacy.masking import MaskOptions

        reg = Registry(
            people=[Person("Elena Vance", aliases=["Elena"])],
            projects=[
                Project("Alpha", code="45"),
                Project("Beta", code="09"),
                Project("Gamma", code="29"),
                Project("Delta", code="08"),
                Project("123", code="S3"),
            ],
        )
        session = Session(reg, options=MaskOptions())
        timestamps = (
            "2025-09-29",
            "2025-09-29T03:45:00Z",
            "2025-09-29T03:45:00.123+00:00",
            "2025-09-29T03:45:12.123456+08:00",
            "2025-09-29 03:45:00Z",
        )
        for ts in timestamps:
            with self.subTest(ts=ts):
                self.assertEqual(session.mask(ts).text, ts)
                self.assertEqual(session.leaks(ts), [])

        mixed = "Elena updated 2025-09-29T03:45:00.123+08:00 for code 45, project 123, and Alpha"
        masked = session.mask(mixed).text
        self.assertEqual(
            masked,
            "[person 1] updated 2025-09-29T03:45:00.123+08:00 for code [project 1], project [project 2], and [project 3]",
        )
        self.assertEqual(session.leaks(masked), [])
        self.assertEqual(
            [leak.name for leak in session.leaks("code 45 and 123 on 2025-09-29")],
            ["45", "123"],
        )

    def test_invalid_dates_and_slugs_with_numeric_project_codes_are_still_masked(self) -> None:
        from t6.privacy.masking import MaskOptions

        reg = Registry(
            projects=[
                Project("Alpha", code="45"),
                Project("Beta", code="09"),
                Project("Gamma", code="99"),
            ]
        )
        session = Session(reg, options=MaskOptions())
        self.assertEqual(session.mask("2025-99-99").text, "2025-[project 1]-[project 1]")
        self.assertEqual(session.mask("2025-09-29-45").text, "2025-[project 2]-29-[project 3]")

    def test_mask_reply_validates_person_list_output_with_numeric_project_codes(self) -> None:
        import datetime as dt
        from t6.privacy.masking import MaskOptions, mask_reply
        from t6.verbs import PersonListOutput

        reg = Registry(
            people=[Person("Elena Vance", aliases=["Elena"])],
            projects=[
                Project("Alpha", code="45"),
                Project("Beta", code="09"),
                Project("123", code="S3"),
            ],
        )
        payload = {
            "people": [
                {
                    "page_id": "00000000-0000-0000-0000-000000000001",
                    "name": "Elena Vance",
                    "aliases": ["Elena", "Code 45 contact for 123"],
                    "last_edited": "2025-09-29T03:45:00Z",
                },
                {
                    "page_id": "00000000-0000-0000-0000-000000000002",
                    "name": "Jordan Lee",
                    "aliases": ["Project 123 lead"],
                    "last_edited": "2025-09-29T03:45:00.123+00:00",
                },
            ]
        }
        masked = mask_reply(Session(reg, options=MaskOptions()), payload)
        validated = PersonListOutput.model_validate(masked)
        self.assertEqual(
            validated.people[0].last_edited,
            dt.datetime(2025, 9, 29, 3, 45, 0, tzinfo=dt.timezone.utc),
        )
        self.assertEqual(
            validated.people[1].last_edited,
            dt.datetime(2025, 9, 29, 3, 45, 0, 123000, tzinfo=dt.timezone.utc),
        )
        self.assertEqual(validated.people[0].name, "[person 1]")
        self.assertEqual(
            validated.people[0].aliases,
            ("[person 2]", "Code [project 1] contact for [project 2]"),
        )
        self.assertEqual(validated.people[1].aliases, ("Project [project 2] lead",))


if __name__ == "__main__":
    unittest.main()
