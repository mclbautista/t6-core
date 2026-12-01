import unittest

from t6.domain.list_rules import ListItemView, ListView, ParsedItem, is_done, parse_items, parse_make, parse_numbers, progress, render_copy, split_code


class ListRulesTests(unittest.TestCase):
    def test_bullets_numbers_and_checkboxes_are_stripped(self) -> None:
        body = '- one\n* two\n• three\n1. four\n2) five\n[ ] six\n[x] seven\n- [X] eight\n3. [x] nine\n\n   \nplain   spaced   text\n-5 dB\n1.5 mm'
        self.assertEqual(parse_items(body), [
            ParsedItem('one', False), ParsedItem('two', False), ParsedItem('three', False), ParsedItem('four', False), ParsedItem('five', False),
            ParsedItem('six', False), ParsedItem('seven', True), ParsedItem('eight', True), ParsedItem('nine', True),
            ParsedItem('plain spaced text', False), ParsedItem('-5 dB', False), ParsedItem('1.5 mm', False)])

    def test_the_first_line_is_the_heading(self) -> None:
        parsed = parse_make('\n  TLR   VFX shots \n- a\n- b')
        self.assertEqual((parsed.heading, [item.text for item in parsed.items]), ('TLR VFX shots', ['a', 'b']))
        self.assertEqual(parse_make('   ').heading, '')

    def test_the_code_is_the_first_word_only_when_it_is_a_deliverable_code(self) -> None:
        self.assertEqual(split_code('tlr VFX shots', ['TLR', 'FTR']), ('TLR', 'VFX shots'))
        self.assertEqual(split_code('TLR', ['TLR']), ('TLR', 'TLR'))
        self.assertEqual(split_code('Colour pass', ['TLR']), (None, 'Colour pass'))

    def test_numbers(self) -> None:
        self.assertEqual(parse_numbers('3 5 7'), [3, 5, 7])
        self.assertEqual(parse_numbers('3-5, 4 9'), [3, 4, 5, 9])
        for bad in ('', 'x', '0', '5-3', '3 -', '1-99999999', '3 - 5', '2.5'):
            self.assertIsNone(parse_numbers(bad), bad)

    def test_a_copy_has_a_header_numbered_items_and_the_footer(self) -> None:
        view = ListView('TLR', 'A <b> & c', (ListItemView(1, 'one <i>', True), ListItemView(2, 'two', False), ListItemView(3, 'gone', False, dropped=True)))
        self.assertEqual(progress(view), (1, 2))
        self.assertFalse(is_done(view))
        text = render_copy(view)
        self.assertEqual(text.splitlines()[0], '<b>TLR · A &lt;b&gt; &amp; c</b> · 1/2')
        self.assertIn('1. ☑ one &lt;i&gt;\n2. ☐ two\n', text)
        self.assertNotIn('gone', text)
        done = ListView('TLR', 'x', (ListItemView(1, 'a', True),))
        self.assertTrue(is_done(done))
        self.assertIn('✅ Done', render_copy(done))
        self.assertFalse(is_done(ListView('TLR', 'x', ())))


if __name__ == '__main__':
    unittest.main()
