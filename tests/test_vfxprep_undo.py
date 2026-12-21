"""vfxprep undo and restore plans (#790): scoped reverse of one apply job, and restore by renaming aside; never a user marker or timeline."""
import copy
import json
import unittest
from typing import Any

from t6.deliverables.vfxprep.plans import PlanRefusal, nest_operations, validate_operations, validate_state
from t6.deliverables.vfxprep.undo import ASIDE, restore_operations, undo_operations
from test_vfxprep_plans import START, STAMP, state, shot
from t6.deliverables.vfxprep.plans import marker_operations

NAME = 'VFX_010_Cleanup_remove-wire_PL01'


def applied_ops() -> list[dict[str, Any]]:
    return marker_operations(state(), [shot()]) + nest_operations(state(), [shot()]) \
        + [{'op': 'timeline.set_start_timecode', 'timeline': 'MAIN', 'timecode': '01:00:05:00'}]


def after_apply() -> dict[str, Any]:
    """The state after `applied_ops` ran."""
    after = copy.deepcopy(state())
    mark, create, stamp, _ = applied_ops()
    after['timelines'][0]['markers']['240'] = {'name': mark['name'], 'note': mark['note'], 'customData': mark['custom_data']}
    after['timelines'][0]['start_timecode'] = '01:00:05:00'
    after['timelines'][0]['tracks']['1'].append({'name': NAME, 'start': START + 240, 'end': START + 288, 'duration': 48, 'left_offset': 0, 'right_offset': 0})
    after['timelines'].append({'name': NAME, 'start_frame': 0, 'start_timecode': '01:00:10:00', 'markers': {'0': {'name': 'T6', 'note': 'x', 'customData': STAMP}}, 'tracks': {}})
    return after


def undone(after: dict[str, Any]) -> dict[str, Any]:
    """The state after the undo operations would run."""
    return copy.deepcopy(state())


class UndoTests(unittest.TestCase):
    def test_reverses_only_what_t6_wrote(self) -> None:
        ops, skipped = undo_operations(after_apply(), applied_ops(), state())
        self.assertEqual(skipped, [])
        self.assertEqual([o['op'] for o in ops], ['timeline.set_start_timecode', 'timeline.delete', 'marker.delete'])
        self.assertEqual(ops[0], {'op': 'timeline.set_start_timecode', 'timeline': 'MAIN', 'timecode': '01:00:00:00'})
        self.assertEqual(ops[1], {'op': 'timeline.delete', 'timeline': NAME, 'stamp': STAMP, 'place': {'track': 1, 'record_frame': START + 240}})
        self.assertEqual((ops[2]['timeline'], ops[2]['frame'], ops[2]['custom_data']), ('MAIN', 240, '{"t6":"%s"}' % shot().id))
        validate_operations(ops)

    def test_a_user_marker_or_user_timeline_is_never_touched(self) -> None:
        after = after_apply()
        after['timelines'][0]['markers']['240']['customData'] = '{"user":1}'  # the user replaced the marker
        after['timelines'][1]['markers']['0']['customData'] = 't6t_' + '9' * 32  # the timeline is no longer this plate
        after['timelines'][0]['markers']['7'] = {'name': 'mine', 'note': '', 'customData': ''}
        ops, skipped = undo_operations(after, applied_ops(), state())
        self.assertEqual([o['op'] for o in ops], ['timeline.set_start_timecode'])
        self.assertEqual(len(skipped), 2)
        self.assertTrue(all('mine' not in json.dumps(o) for o in ops))

    def test_a_start_timecode_changed_since_is_left_alone(self) -> None:
        after = after_apply()
        after['timelines'][0]['start_timecode'] = '02:00:00:00'
        ops, skipped = undo_operations(after, applied_ops(), state())
        self.assertNotIn('timeline.set_start_timecode', [o['op'] for o in ops])
        self.assertTrue(any('start timecode' in s for s in skipped))

    def test_nothing_left_to_undo_is_an_empty_plan(self) -> None:
        self.assertEqual(undo_operations(state(), applied_ops(), state())[0], [])

    def test_renames_are_reversed_in_reverse_order_and_a_swap_survives(self) -> None:
        before = state()
        for n, name in ((1, 'A'), (2, 'B')):
            before['timelines'].append({'name': name, 'start_frame': 0, 'start_timecode': '01:00:10:00', 'markers': {'0': {'customData': 't6t_%032d' % n}}, 'tracks': {}})
        renames = [{'op': 'timeline.rename', 'timeline': 'A', 'name': 't6tmp-1'}, {'op': 'timeline.rename', 'timeline': 'B', 'name': 't6tmp-2'},
                   {'op': 'timeline.rename', 'timeline': 't6tmp-1', 'name': 'B'}, {'op': 'timeline.rename', 'timeline': 't6tmp-2', 'name': 'A'}]
        after = copy.deepcopy(before)
        after['timelines'][1]['name'], after['timelines'][2]['name'] = 'B', 'A'
        ops, skipped = undo_operations(after, renames, before)
        self.assertEqual(skipped, [])
        self.assertEqual([(o['timeline'], o['name']) for o in ops], [('A', 't6tmp-2'), ('B', 't6tmp-1'), ('t6tmp-2', 'B'), ('t6tmp-1', 'A')])
        after['timelines'][1]['name'] = 'C'  # a user timeline now sits where a plate was: the undo asks, it does not guess
        with self.assertRaises(PlanRefusal):
            undo_operations({**after, 'timelines': after['timelines'] + [{'name': 't6tmp-2', 'markers': {}, 'start_timecode': '', 'start_frame': 0, 'tracks': {}}]}, renames, before)

    def test_validate_state_checks_the_undo(self) -> None:
        ops, _ = undo_operations(after_apply(), applied_ops(), state())
        self.assertFalse(validate_state(after_apply(), ops)['ok'])
        self.assertTrue(validate_state(state(), ops)['ok'])


class RestoreTests(unittest.TestCase):
    POINT = {'drp': '/T/backups/x_vfxprep_nest/Ep1.drp', 'drt': '/T/backups/x_vfxprep_nest/Ep1.drt', 'otio': '/T/backups/x_vfxprep_nest/Ep1.otio'}

    def test_renames_aside_then_imports_then_expects_the_backed_up_state(self) -> None:
        before = state()
        ops = restore_operations(after_apply(), before, self.POINT, 41)
        self.assertEqual([o['op'] for o in ops], ['timeline.rename', 'timeline.import'])
        self.assertEqual((ops[0]['timeline'], ops[0]['name']), ('MAIN', ASIDE + '41-MAIN'))
        self.assertEqual(ops[1], {'op': 'timeline.import', 'file': self.POINT['drt'], 'names': ['MAIN'], 'main': 'MAIN',
                                  'expect': [{'name': 'MAIN', 'start_timecode': '01:00:00:00', 'markers': []}]})
        validate_operations(ops)

    def test_it_never_deletes_and_leaves_timelines_it_does_not_know(self) -> None:
        ops = restore_operations(after_apply(), state(), self.POINT, 41)
        self.assertNotIn('timeline.delete', [o['op'] for o in ops])
        self.assertNotIn(NAME, json.dumps([o for o in ops if o['op'] == 'timeline.rename']))

    def test_a_missing_timeline_is_imported_without_a_rename(self) -> None:
        gone = after_apply()
        gone['timelines'] = [t for t in gone['timelines'] if t['name'] != 'MAIN']
        gone['main'] = NAME
        ops = restore_operations(gone, state(), self.POINT, 41)
        self.assertEqual([o['op'] for o in ops], ['timeline.import'])

    def test_refusals_are_named(self) -> None:
        for rule, args in (('no_restore_point', (after_apply(), state(), {'drp': 'x'}, 1)), ('nothing_to_restore', (after_apply(), {**state(), 'timelines': []}, self.POINT, 1)),
                           ('name_taken', ({**after_apply(), 'timelines': after_apply()['timelines'] + [{'name': ASIDE + '1-MAIN', 'markers': {}}]}, state(), self.POINT, 1))):
            with self.subTest(rule), self.assertRaises(PlanRefusal) as caught:
                restore_operations(*args)
            self.assertEqual(caught.exception.rule, rule)

    def test_validate_state_checks_the_restore(self) -> None:
        ops = restore_operations(after_apply(), state(), self.POINT, 41)
        restored = state()
        restored['timelines'].append({**copy.deepcopy(after_apply()['timelines'][0]), 'name': ASIDE + '41-MAIN'})
        self.assertTrue(validate_state(restored, ops)['ok'])
        restored['timelines'][0]['start_timecode'] = '01:00:01:00'
        self.assertFalse(validate_state(restored, ops)['ok'])


if __name__ == '__main__':
    unittest.main()
