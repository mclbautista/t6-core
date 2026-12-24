"""Public catalogue, CLI and outcome contracts for studio verbs."""
import argparse
import contextlib
import io
import json
import re
import unittest
from dataclasses import replace
from typing import Any
from unittest.mock import patch
from pydantic import BaseModel

from t6.apps.cli import _build_parser, main
from t6.persons.person import PERMISSIONS, People
from t6.preview import PreviewTokens
from t6.verbs import VERBS, invoke, Verb, add_parsers, Ambiguous, Done, NeedsPerson, Preview, Refused, Outcome, outcome_json
from test_person import MemoryRegistry


class VerbRoleTests(unittest.TestCase):
    def test_every_verb_has_a_role_that_invoke_can_accept(self) -> None:
        """A role no caller can hold refuses everyone, the owner included (#973). Only `invoke`'s check runs: the handler is replaced."""
        registry = MemoryRegistry()
        self.addCleanup(registry.db.close)
        staff = 't6n_' + '1' * 32
        with registry._transaction() as db:
            db.execute("INSERT INTO persons VALUES (?, 'staff', '[]', '[]', NULL, 0, 1)", (staff,))
            db.executemany('INSERT INTO person_permissions VALUES (?, ?)', [(staff, permission) for permission in PERMISSIONS])
        people = People(registry, PreviewTokens('signing'))
        reached = Done(result='reached')
        # `person grant` and `revoke` have no handler call: `invoke` sends them to `person_permission`.
        with patch('t6.verbs.person_permission', return_value=reached):
            for verb in VERBS:
                if verb.noun == 'change':  # the API answers these itself, before `invoke`, with its own active-Person check
                    continue
                with self.subTest(noun=verb.noun, verb=verb.verb, role=verb.role):
                    entry = replace(verb, handler=lambda inputs, open_notion: reached)
                    outcomes = [invoke(entry, verb.input_model.model_construct(), actor=actor, people=people, open_notion=lambda _: None)
                                for actor in (staff, 'gateway')]
                    self.assertIn(reached, outcomes, outcomes)


class VerbTests(unittest.TestCase):
    def test_catalogue_matches_registered_cli_help(self) -> None:
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(main(["commands", "--json"]), 0)
        catalogue = json.loads(output.getvalue())
        pairs = {(entry["noun"], entry["verb"]) for entry in catalogue}
        parser = _build_parser()

        def help_text(args: list[str]) -> str:
            text = io.StringIO()
            with contextlib.redirect_stdout(text), self.assertRaises(SystemExit):
                parser.parse_args([*args, "--help"])
            return text.getvalue()

        root = help_text([])
        aliases = {alias.split()[-1] for entry in catalogue for alias in entry["aliases"]}
        aliases.add("update")  # internal parser that "camera enrich" routes to; the old name itself fails (#231)
        # `t6 agent run | pause | resume | status` (#860) are local commands on the Mac, not API verbs, sharing the
        # `agent` noun with the `agent list` / `agent usage` verbs (#859).
        local = {("agent", verb) for verb in ("run", "pause", "resume", "status")}
        self.assertFalse(local & pairs)
        from_help: set[tuple[str, str]] = set()
        local_in_help: set[tuple[str, str]] = set()
        for noun in {noun for noun, _ in pairs}:
            self.assertRegex(root, rf"\b{re.escape(noun.split()[0])}\b")
            noun_pairs = {(n, verb) for n, verb in pairs if n == noun}
            if (noun, "") in noun_pairs:
                from_help.add((noun, ""))
                continue
            match = re.search(r"\{([^{}]+)\}", help_text(noun.split()))
            self.assertIsNotNone(match)
            assert match is not None
            for verb in match.group(1).split(","):
                if (noun, verb) in local:
                    local_in_help.add((noun, verb))
                    continue
                nested = [v for n, v in noun_pairs if v.startswith(verb + " ")]
                if (noun, verb) in noun_pairs:
                    from_help.add((noun, verb))
                if nested:
                    from_help.update((noun, v) for v in nested)
                elif verb not in aliases or (noun, verb) in pairs:
                    from_help.add((noun, verb))
        self.assertEqual(from_help, pairs)
        self.assertEqual(local_in_help, local)

        for noun, verb in pairs:
            output = io.StringIO()
            with contextlib.redirect_stdout(output), self.assertRaises(SystemExit) as exit:
                parser.parse_args([*noun.split(), *verb.split(), "--help"] if verb else [*noun.split(), "--help"])
            self.assertEqual(exit.exception.code, 0)

    def test_write_and_formatter_catalogue_outputs_are_described(self) -> None:
        from t6.verbs import VERBS
        for entry in VERBS:
            if entry.noun == 'person' and entry.verb in ('add', 'rebind', 'set-telegram', 'shift', 'classify', 'master-brief', 'grant', 'revoke') or (entry.noun, entry.verb) in (('jo', 'format'), ('camera', 'enrich')):
                with self.subTest(verb=(entry.noun, entry.verb)):
                    schema = entry.output_model.model_json_schema()
                    self.assertEqual(schema.get('type'), 'object')
                    self.assertTrue(schema.get('properties'))

    def test_activity_finds_all_rotations_and_reports_ambiguity(self) -> None:
        import os
        import tempfile
        from pathlib import Path
        from t6.projects.registry import Rotation, SqliteProjectRegistry
        from t6.verbs import ActivityInput, project_activity

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "registry"
            registry = SqliteProjectRegistry(path)
            registry.register(actor="test", idempotency_key="out", code="ABC", rotation=Rotation.OUT)
            with patch.dict(os.environ, {"T6_REGISTRY_DB": str(path)}):
                self.assertIsInstance(project_activity(ActivityInput(project="ABC"), lambda: None), Done)
                registry.register(actor="test", idempotency_key="unclassified", code="ABC", rotation=Rotation.UNCLASSIFIED)
                self.assertIsInstance(project_activity(ActivityInput(project="ABC"), lambda: None), Ambiguous)

    def test_optional_boolean_and_list_arguments(self) -> None:
        class Input(BaseModel):
            name: str | None = None
            enabled: bool = False
            tags: list[str] = []

        entry = Verb("example", "run", "example", (), Input, Input, "reader", "", lambda *_: Done(result=None))
        parser = argparse.ArgumentParser()
        with patch("t6.verbs.VERBS", (entry,)):
            add_parsers(parser.add_subparsers(dest="command", required=True))
        args = parser.parse_args(["example", "run", "--name", "hi", "--enabled", "false", "--tags", "a", "b"])
        self.assertEqual((args.name, args.enabled, args.tags), ("hi", False, ["a", "b"]))
        self.assertIsNone(parser.parse_args(["example", "run"]).name)

    def test_outcomes_have_documented_codes_and_json_shapes(self) -> None:
        examples: list[tuple[Outcome, int, dict[str, Any]]] = [
            (Done(result={"id": "1"}), 0, {"outcome": "done", "result": {"id": "1"}}),
            (Preview(plan={"step": "check"}, token="abc"), 0, {"outcome": "preview", "plan": {"step": "check"}, "token": "abc"}),
            (NeedsPerson(reason="choose"), 3, {"outcome": "needs_person", "reason": "choose"}),
            (Refused(rule="permission", reason="denied"), 2, {"outcome": "refused", "rule": "permission", "reason": "denied"}),
            (Ambiguous(candidates=["a", "b"]), 4, {"outcome": "ambiguous", "candidates": ["a", "b"]}),
        ]
        for outcome, code, shape in examples:
            with self.subTest(outcome=outcome.outcome):
                self.assertEqual(outcome_json(outcome), (code, shape))
                json.dumps(shape)


if __name__ == "__main__":
    unittest.main()
