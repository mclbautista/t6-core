import unittest
from dataclasses import replace

from t6.domain.list_rules import ListItemView, ListView, MarkerOrigin, ParsedItem, color_counts, is_done, marker_item, match_markers, parse_items, parse_make, parse_numbers, progress, render_copy, split_code, visible_length
from t6.integrations.resolve.markers import frame_timecode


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

    def test_a_long_list_folds_done_items_then_cuts_open_items(self) -> None:
        items = tuple(ListItemView(n, f'item {n}', n <= 18) for n in range(1, 41))
        view = ListView('TLR', 'x', items)
        self.assertEqual(render_copy(view, 10_000), render_copy(view))
        folded = render_copy(view, 480)
        self.assertIn('18 done, see /history\n19. ☐ item 19', folded)
        self.assertNotIn('1. ☑', folded)
        self.assertIn('· 18/40', folded)
        cut = render_copy(view, 350)
        self.assertLessEqual(visible_length(cut), 350)
        self.assertRegex(cut, r'\+\d+ more\n')
        self.assertIn('18 done, see /history', cut)
        self.assertNotIn('item 40', cut)

    def test_links_and_entities_are_counted_as_visible_text(self) -> None:
        self.assertEqual(visible_length('<a href="https://example.com/very/long">ab</a> &amp; <b>c</b>'), 6)

    def test_nothing_passes_telegram_limit(self) -> None:
        items = tuple(ListItemView(n, 'x' * 90, False) for n in range(1, 200))
        view = ListView('TLR', 'n' * 5000, items)
        self.assertLessEqual(visible_length(render_copy(view, 99_999)), 4096)
        self.assertLessEqual(visible_length(render_copy(view, 1)), 4096)
    def test_a_marker_is_named_by_its_name_or_its_note_with_the_timecode(self) -> None:
        origin = MarkerOrigin('t6t_x', 48, 'Cyan', ' Fix   flicker ', 'long note', 1, '01:00:02:00')
        self.assertEqual(marker_item(origin).text, '01:00:02:00 · Fix flicker')
        self.assertEqual(marker_item(replace(origin, name='')).text, '01:00:02:00 · long note')
        self.assertEqual(marker_item(replace(origin, name='', note='', timecode=None)).text, 'Marker')
        self.assertEqual(marker_item(origin).origin, origin)
        self.assertEqual(color_counts(['Red', 'Cyan', 'Cyan', 'Blue', 'Red', 'Cyan']), [('Cyan', 3), ('Red', 2), ('Blue', 1)])

    def test_a_removed_marker_is_struck_through_and_not_counted(self) -> None:
        view = ListView('TLR', 'x', (ListItemView(1, 'a', True), ListItemView(2, 'b <b>', True, removed=True), ListItemView(3, 'c', False, dropped=True), ListItemView(4, 'd', False)))
        self.assertEqual(progress(view), (1, 2))
        self.assertIn('2. ☑ <s>b &lt;b&gt;</s>\n', render_copy(view))
        self.assertNotIn('3.', render_copy(view))

    def test_struck_items_keep_their_links_and_stay_out_of_the_fold_count(self) -> None:
        link = 'https://t.me/b?startapp=T1'
        view = ListView('TLR', 'x', (ListItemView(1, 'a' * 60, True), ListItemView(2, 'gone', True, removed=True, link=link), ListItemView(3, 'c', False)))
        full = render_copy(view)
        self.assertIn(f'2. ☑ <a href="{link}"><s>gone</s></a>\n', full)
        self.assertIn('· 1/2', full)
        folded = render_copy(view, limit=visible_length(full) - 3)
        self.assertIn('1 done, see /history', folded)  # the struck item is not one of the done ones
        self.assertIn('<s>gone</s>', folded)

    def test_markers_match_by_name_then_frame_and_never_by_text(self) -> None:
        # (number, name, frame, removed) against (name, frame) read again
        self.assertEqual(match_markers([(1, 'Fix', 48, False), (2, 'Fix', 240, False)], [('Fix', 240), ('Fix', 48)]), {1: 1, 2: 0})  # same name and frame
        self.assertEqual(match_markers([(1, 'Fix', 48, False)], [('Fix', 96)]), {1: 0})  # moved, same name
        self.assertEqual(match_markers([(1, 'Fix', 48, False), (2, 'Fix', 240, False)], [('Fix', 60), ('Fix', 250)]), {1: 0, 2: 1})  # shared name: nearest frame
        self.assertEqual(match_markers([(1, 'Fix', 48, False)], [('Fixed', 48)]), {1: 0})  # renamed, same frame
        self.assertEqual(match_markers([(1, 'Fix', 48, False)], [('Other', 60)]), {})  # nothing in common
        self.assertEqual(match_markers([(1, '', 48, False)], [('', 60)]), {})  # an unnamed marker that moved is a new marker
        self.assertEqual(match_markers([(1, '', 48, False)], [('', 48)]), {1: 0})
        self.assertEqual(match_markers([(1, 'Fix', 48, True), (2, 'Fix', 48, False)], [('Fix', 48)]), {2: 0})  # a live item before a struck one
        self.assertEqual(match_markers([(1, 'Fix', 48, False)], [('Fix', 48), ('Fix', 52)]), {1: 0})  # the second marker is new

    def test_timecode_of_a_marker_frame(self) -> None:
        self.assertEqual(frame_timecode('01:00:00:00', 36, 24), '01:00:01:12')
        self.assertEqual(frame_timecode('00:59:59:23', 1, 24), '01:00:00:00')
        self.assertEqual(frame_timecode('01:00:00:00', 100, 25), '01:00:04:00')
        self.assertEqual(frame_timecode('01:00:00;00', 1800, 29.97, True), '01:01:00;02')
        self.assertEqual(frame_timecode('01:00:00;00', 17982, 29.97, True), '01:10:00;00')
        self.assertEqual(frame_timecode('01:00:00:00', 1800, 29.97), '01:01:00:00')  # non-drop timeline
        self.assertIsNone(frame_timecode('', 1, 24))


if __name__ == '__main__':
    unittest.main()
