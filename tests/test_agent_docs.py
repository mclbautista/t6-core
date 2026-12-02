"""Decision and vocabulary contract for the T6 agent (#857, spec #856)."""
from pathlib import Path
import re
import unittest


ROOT = Path(__file__).resolve().parents[1]
ADR = ROOT / 'docs' / 'adr' / '0002-consumer-contract.md'


def rule_10(text: str) -> str:
    start = text.index('10. **Resolve**')
    return text[start:text.index('## Consequences', start)]


class Rule10Tests(unittest.TestCase):
    def test_rule_10_reads_as_accepted(self) -> None:
        text = ADR.read_text()
        self.assertNotRegex(text, r'(?i)proposed')
        self.assertNotIn('awaiting owner acceptance', text)

    def test_any_fleet_agent_writes_through_verbs_confirm_and_restore_point(self) -> None:
        rule = re.sub(r'\s+', ' ', rule_10(ADR.read_text()))
        self.assertIn('Any fleet agent may write Resolve', rule)
        self.assertIn('registered verbs', rule)
        self.assertIn("person's Confirm", rule)
        self.assertIn('restore point', rule)

    def test_the_resolve_worker_is_no_longer_the_only_writer(self) -> None:
        rule = rule_10(ADR.read_text())
        self.assertNotIn('Only the Resolve worker writes', rule)
        self.assertNotIn('only holder of Resolve scripting access', rule)

    def test_hand_writes_through_resolves_mcp_are_the_persons_own(self) -> None:
        rule = re.sub(r'\s+', ' ', rule_10(ADR.read_text()))
        self.assertIn("Resolve's built-in MCP", rule)
        self.assertIn("the person's own, outside T6", rule)

    def test_red_lines_stay_absolute(self) -> None:
        rule = re.sub(r'\s+', ' ', rule_10(ADR.read_text()))
        self.assertIn('red lines stay absolute', rule)
        for line in ('Never change or delete a user marker or a user\'s timeline without the owner\'s confirm.',
                     'Never delete a Resolve project or database.',
                     'Never call `ArchiveProject`.',
                     "Never write the project server's PostgreSQL directly."):
            with self.subTest(line=line):
                self.assertIn(line, rule)


class AgentGlossaryTests(unittest.TestCase):
    ANSWERS = {
        'Agent': ('`t6 agent run`', '`agent list`'),
        'Adapter': ('`agent list`',),
        'Ready kinds': ('`agent list`',),
        'Heartbeat': ('`agent list`',),
        'Pause': ('`t6 agent pause`', '`t6 agent resume`'),
    }

    def test_each_agent_term_has_one_definition_answered_by_a_verb_or_command(self) -> None:
        text = (ROOT / 'CONTEXT.md').read_text()
        for term, answers in self.ANSWERS.items():
            with self.subTest(term=term):
                definitions = re.findall(r'^- \*\*' + re.escape(term) + r'\*\*: (.+(?:\n  .+)*)',
                                         text, re.MULTILINE)
                self.assertEqual(len(definitions), 1, f'{term} needs one canonical definition')
                for answer in answers:
                    self.assertIn(answer, definitions[0])

    def test_resolve_agent_api_moves_to_v1_agent(self) -> None:
        text = (ROOT / 'CONTEXT.md').read_text()
        entry = re.search(r'^- \*\*Resolve agent API\*\*: (.+(?:\n  .+)*)', text, re.MULTILINE)
        self.assertIsNotNone(entry)
        assert entry is not None
        self.assertIn('`/v1/agent/*`', entry.group(1))
        self.assertIn('`/v1/resolve/agent/*` alias was removed', entry.group(1))

    def test_resolve_worker_retires(self) -> None:
        text = (ROOT / 'CONTEXT.md').read_text()
        entry = re.search(r'^- \*\*Resolve worker\*\*: (.+(?:\n  .+)*)', text, re.MULTILINE)
        self.assertIsNotNone(entry)
        assert entry is not None
        self.assertIn('retired', entry.group(1))
        self.assertNotIn('amendment proposed', entry.group(1))


if __name__ == '__main__':
    unittest.main()
