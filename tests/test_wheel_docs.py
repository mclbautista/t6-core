"""Decision and vocabulary contract for the Resolve wheel (spec #889)."""
from pathlib import Path
import re
import unittest


ROOT = Path(__file__).resolve().parents[1]
TERMS = ('Wheel', 'Slice', 'Sub-wheel', 'Helper', 'Target clips', 'Undo last', 'Layout file')


class WheelDocsTests(unittest.TestCase):
    def test_adr_0002_records_hand_work_scripting_writes(self) -> None:
        text = (ROOT / 'docs' / 'adr' / '0002-consumer-contract.md').read_text()
        self.assertIn('hand-work tool', text)
        self.assertIn('no property allow-list', text)
        self.assertIn('#890', text)
        self.assertIn('spec #889', text)
        self.assertRegex(text, r'[Aa]ccepted 2026-12-06 by the owner')

    def test_context_defines_each_wheel_term_once(self) -> None:
        text = (ROOT / 'CONTEXT.md').read_text()
        for term in TERMS:
            with self.subTest(term=term):
                found = re.findall(r'^- \*\*' + re.escape(term) + r'\*\*: (.+)', text, re.MULTILINE)
                self.assertEqual(len(found), 1, f'{term} needs one canonical definition')
