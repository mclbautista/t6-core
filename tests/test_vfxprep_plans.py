"""vfxprep plans and validators (#788): built from the agent's reported state, named refusals for uncovered cases, offsets must be 0."""
import copy
import unittest
from typing import Any

from t6.deliverables.vfxprep.plans import (Clip, Plate, PlanRefusal, Shot, marker_operations, nest_operations, rename_operations, stamp_for, validate_name,
                              validate_state, validate_timecode, video_track)

START = 86400
SHOT = 't6f_' + '1' * 32
STAMP = stamp_for('t6k_x', SHOT, 'PL01')


def state() -> dict[str, Any]:
    return {'project': 'Ep1', 'main': 'MAIN', 'pool': [{'name': 'A001_C002', 'type': 'Video', 'frames': '500', 'resolution': '4096x2160'}],
            'timelines': [{'name': 'MAIN', 'start_frame': START, 'start_timecode': '01:00:00:00', 'markers': {}, 'tracks': {'1': [], '2': []}}]}


def shot(**changes: Any) -> Shot:
    plate = Plate('PL01', STAMP, (Clip('A001_C002', 100, 148),), '4096x2160')
    base = dict(id=SHOT, code='VFX_010', task='remove wire', record_in='01:00:10:00', marker_frame=START + 240, sequence='Ep1_Locked', graphic_index=3,
                track='V1', ocf='A001_C002', src_tc_in='10:00:00:00', src_tc_out='10:00:02:00', plates=(plate,))
    return Shot(**{**base, **changes})


class MarkTests(unittest.TestCase):
    def test_thin_custom_data_note_colour_and_offset(self) -> None:
        (op,) = marker_operations(state(), [shot()])
        self.assertEqual((op['op'], op['timeline'], op['frame'], op['color'], op['name'], op['custom_data']),
                         ('marker.add', 'MAIN', 240, 'Green', 'VFX_010', '{"t6":"%s"}' % SHOT))
        self.assertIn('Category: Cleanup', op['note'])
        self.assertTrue(op['note'].endswith('Premiere Ep1_Locked V1 clip #3'))

    def test_the_show_profiles_rules_decide_category_colour_and_name(self) -> None:
        rules = [['Wirework', 'Orange', 'wire']]
        (op,) = marker_operations(state(), [shot()], rules)
        self.assertEqual(op['color'], 'Orange')
        self.assertIn('Category: Wirework', op['note'])
        create = nest_operations(state(), [shot()], rules)[0]
        self.assertEqual(create['name'], 'VFX_010_Wirework_remove-wire_PL01')

    def test_a_marked_shot_adds_nothing_and_a_foreign_marker_stops(self) -> None:
        (op,) = marker_operations(state(), [shot()])
        marked = state()
        marked['timelines'][0]['markers']['240'] = {'name': op['name'], 'note': op['note'], 'customData': op['custom_data']}
        self.assertEqual(marker_operations(marked, [shot()]), [])
        marked['timelines'][0]['markers']['240']['customData'] = '{"t6":"other"}'
        with self.assertRaises(PlanRefusal) as caught:
            marker_operations(marked, [shot()])
        self.assertEqual(caught.exception.rule, 'marker_taken')

    def test_no_main_timeline_and_frame_before_start_are_named(self) -> None:
        broken = state()
        broken['main'] = 'GONE'
        with self.assertRaises(PlanRefusal) as caught:
            marker_operations(broken, [shot()])
        self.assertEqual(caught.exception.rule, 'no_main_timeline')
        with self.assertRaises(PlanRefusal) as caught:
            marker_operations(state(), [shot(marker_frame=5)])
        self.assertEqual(caught.exception.rule, 'marker_before_start')


class NestTests(unittest.TestCase):
    def test_nested_timeline_has_spare_frame_start_timecode_stamp_and_track_suffix(self) -> None:
        create, stamp = nest_operations(state(), [shot()])
        self.assertEqual(create, {'op': 'timeline.create_nested', 'name': 'VFX_010_Cleanup_remove-wire_PL01', 'start_timecode': '01:00:10:00',
                                  'resolution': {'width': 4096, 'height': 2160}, 'clips': [{'source': 'A001_C002', 'start_frame': 100, 'end_frame': 149}], 'place': {'track': 1, 'record_frame': START + 240}})
        self.assertEqual((stamp['op'], stamp['timeline'], stamp['frame'], stamp['custom_data']), ('marker.add', create['name'], 0, STAMP))

    def test_resolution_comes_from_the_plate_else_the_pool_and_clips_must_agree(self) -> None:
        bare = shot(plates=(Plate('PL01', STAMP, (Clip('A001_C002', 100, 148),)),))
        self.assertEqual(nest_operations(state(), [bare])[0]['resolution'], {'width': 4096, 'height': 2160})
        two = state()
        two['pool'].append({'name': 'A001_C003', 'type': 'Video', 'frames': '500', 'resolution': '1920x1080'})
        mixed = shot(plates=(Plate('PL01', STAMP, (Clip('A001_C002', 100, 148), Clip('A001_C003', 0, 10))),))
        with self.assertRaises(PlanRefusal) as caught:
            nest_operations(two, [mixed])
        self.assertEqual(caught.exception.rule, 'plate_resolution_differs')
        odd = state()
        odd['pool'][0]['resolution'] = '4K'
        with self.assertRaises(PlanRefusal) as caught:
            nest_operations(odd, [bare])
        self.assertEqual(caught.exception.rule, 'bad_resolution')

    def test_refusals_name_the_uncovered_case(self) -> None:
        cases: list[tuple[str, Any, Any]] = [
            ('source_not_in_pool', lambda s: s['pool'].clear(), shot()),
            ('source_ambiguous', lambda s: s['pool'].append(dict(s['pool'][0])), shot()),
            ('resolution_mismatch', lambda s: s['pool'][0].update(resolution='1920x1080'), shot()),
            ('no_spare_frame', lambda s: s['pool'][0].update(frames='148'), shot()),
            ('track_unmapped', lambda s: None, shot(plates=(Plate('FX01', STAMP, (Clip('A001_C002', 0, 10),)),))),
            ('no_clips', lambda s: None, shot(plates=(Plate('PL01', STAMP, ()),))),
            ('bad_timecode', lambda s: None, shot(record_in='10s')),
            ('placement_overlap', lambda s: s['timelines'][0]['tracks']['1'].append({'name': 'x', 'start': START + 200, 'end': START + 300}), shot()),
        ]
        for rule, change, spec in cases:
            with self.subTest(rule):
                broken = state()
                change(broken)
                with self.assertRaises(PlanRefusal) as caught:
                    nest_operations(broken, [spec])
                self.assertEqual(caught.exception.rule, rule)

    def test_existing_name_is_taken_unless_it_is_this_plate(self) -> None:
        create, _ = nest_operations(state(), [shot()])
        there = state()
        there['timelines'].append({'name': create['name'], 'start_frame': 0, 'start_timecode': '01:00:10:00', 'markers': {}, 'tracks': {}})
        with self.assertRaises(PlanRefusal) as caught:
            nest_operations(there, [shot()])
        self.assertEqual(caught.exception.rule, 'name_taken')
        there['timelines'][1]['markers']['0'] = {'customData': STAMP}
        self.assertEqual(nest_operations(there, [shot()]), [])


class RenameTests(unittest.TestCase):
    def setUp(self) -> None:
        self.state = state()
        for n, name in ((1, 'A'), (2, 'B')):
            self.state['timelines'].append({'name': name, 'start_frame': 0, 'start_timecode': '01:00:10:00', 'markers': {'0': {'customData': 't6t_%032d' % n}}, 'tracks': {}})
        self.plates = [{'stamp': 't6t_%032d' % n, 'stable_key': f'MAIN | PL0{n} | 01:00:10:00'} for n in (1, 2)]

    def test_two_phase_by_stable_key_and_a_swap_is_allowed(self) -> None:
        ops = rename_operations(self.state, self.plates, {'MAIN | PL01 | 01:00:10:00': 'B', 'MAIN | PL02 | 01:00:10:00': 'A'})
        self.assertEqual([(o['timeline'], o['name'][:6]) for o in ops[:2]], [('A', 't6tmp-'), ('B', 't6tmp-')])
        self.assertEqual([o['name'] for o in ops[2:]], ['B', 'A'])
        self.assertEqual([o['timeline'] for o in ops[2:]], [o['name'] for o in ops[:2]])

    def test_uncovered_cases_are_named(self) -> None:
        key = 'MAIN | PL01 | 01:00:10:00'
        cases = [('unknown_stable_key', {'nope': 'X'}), ('bad_name', {key: 'a,b'}), ('name_taken', {key: 'MAIN'}), ('main_changed', {'OTHER | PL01 | 01:00:10:00': 'X'})]
        for rule, names in cases:
            with self.subTest(rule):
                plates = self.plates if rule != 'main_changed' else [{**self.plates[0], 'stable_key': 'OTHER | PL01 | 01:00:10:00'}]
                with self.assertRaises(PlanRefusal) as caught:
                    rename_operations(self.state, plates, names)
                self.assertEqual(caught.exception.rule, rule)

    def test_unchanged_names_make_no_operations_and_a_missing_stamp_stops(self) -> None:
        self.assertEqual(rename_operations(self.state, self.plates, {'MAIN | PL01 | 01:00:10:00': 'A'}), [])
        self.state['timelines'][1]['markers'] = {}
        with self.assertRaises(PlanRefusal) as caught:
            rename_operations(self.state, self.plates, {'MAIN | PL01 | 01:00:10:00': 'Z'})
        self.assertEqual(caught.exception.rule, 'plate_not_found')


class ValidatorTests(unittest.TestCase):
    def applied(self, left: int = 0, right: int = 0, duration: int = 48) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        ops = nest_operations(state(), [shot()])
        after = copy.deepcopy(state())
        after['timelines'].append({'name': ops[0]['name'], 'start_frame': 0, 'start_timecode': '01:00:10:00', 'markers': {'0': {'name': 'T6', 'note': 'T6 Timeline stamp', 'customData': STAMP}}, 'tracks': {}})
        after['timelines'][0]['tracks']['1'].append({'name': ops[0]['name'], 'start': START + 240, 'end': START + 288, 'duration': duration, 'left_offset': left, 'right_offset': right})
        return after, ops

    def test_clean_placement_passes(self) -> None:
        after, ops = self.applied()
        self.assertTrue(validate_state(after, ops)['ok'])

    def test_reported_resolution_is_checked_when_present(self) -> None:
        after, ops = self.applied()
        after['timelines'][1]['resolution'] = '4096x2160'
        self.assertTrue(validate_state(after, ops)['ok'])
        after['timelines'][1]['resolution'] = '1920x1080'
        self.assertFalse(validate_state(after, ops)['ok'])

    def test_any_non_zero_offset_or_wrong_duration_fails(self) -> None:
        for left, right, duration in ((1, 0, 48), (0, 1, 48), (0, 0, 49)):
            with self.subTest((left, right, duration)):
                after, ops = self.applied(left, right, duration)
                self.assertFalse(validate_state(after, ops)['ok'])

    def test_names_and_timecodes(self) -> None:
        for bad in ('', 'a,b', 'a b', '_x', 5):
            with self.assertRaises(PlanRefusal):
                validate_name(bad)
        with self.assertRaises(PlanRefusal):
            validate_timecode('1:00:00')
        self.assertEqual(video_track('EL01'), 2)


if __name__ == '__main__':
    unittest.main()
