"""vfxprep plans and validators: markers, per-shot timelines, renames (#788, spec #771), against hand-made agent states."""
import copy
import itertools
import unittest
from typing import Any

from t6.domain.vfxprep_rules import CategoryRule, StableKey, encode_row, format_key
from t6.resolve.agent_jobs import OPERATIONS, Refusal, ResolveAgentJobs
from t6.verbs import Refused
from t6.vfxprep_plan import Plan, ResolveState, plan_markers, plan_nests, plan_renames, validate_apply

RULES = [CategoryRule('CLEANUP', ('wire',), 1, 'Green')]
TRACKS = (('V1', 'PL01'), ('V2', 'EL01'))
SHOT = {'id': 't6f_' + 'a' * 32, 'shot_code': 'A010', 'category': 'CLEANUP', 'task': 'remove wire', 'record_in': '01:00:10:00', 'record_out': '01:00:14:00', 'marker_frame': 86640}


def clip(start: str = '01:00:10:00', end: str = '01:00:12:00', src_in: str = '00:00:05:00', src_out: str = '00:00:07:00', w: int = 4096, h: int = 2160) -> dict[str, Any]:
    return {'record_in': start, 'record_out': end, 'source': 'A001C002', 'source_in': src_in, 'source_out': src_out, 'width': w, 'height': h}


def state_dict(**changes: Any) -> dict[str, Any]:
    base: dict[str, Any] = {'main_timeline': 'Cut v12', 'frame_rate': 24, 'start_timecode': '01:00:00:00', 'markers': [], 'timelines': [{'name': 'Cut v12', 'stamp': None}],
                            'tracks': [{'index': 1, 'name': 'PL01', 'clips': [clip(), clip('01:00:12:00', '01:00:14:00', '00:00:20:00', '00:00:22:00'), clip('01:00:20:00', '01:00:22:00')]},
                                       {'index': 2, 'name': 'EL01', 'clips': []}]}
    return {**base, **changes}


def parsed(**changes: Any) -> ResolveState:
    state = ResolveState.from_report({'outcome': 'done', 'result': {'state': state_dict(**changes)}})
    assert isinstance(state, ResolveState)
    return state


def counter() -> Any:
    numbers = itertools.count(1)
    return lambda: f't6t_{next(numbers):032x}'


class StateTests(unittest.TestCase):
    def test_a_plan_is_built_only_from_a_reported_state(self) -> None:
        for report in (None, {'outcome': 'refused'}, {'outcome': 'done', 'result': {}}, {'outcome': 'done', 'result': {'state': {'main_timeline': 'x'}}},
                       {'outcome': 'done', 'result': {'state': state_dict(start_timecode='01:00:00;00')}}):
            refused = ResolveState.from_report(report)
            assert isinstance(refused, Refused)
            self.assertEqual(refused.rule, 'state')


class MarkerTests(unittest.TestCase):
    def test_adds_a_thin_marker_with_the_note_relative_to_the_timeline_start(self) -> None:
        plan = plan_markers([SHOT], parsed(), RULES)
        assert isinstance(plan, Plan)
        self.assertEqual(plan.operations, [{'op': 'marker.add', 'frame': 240, 'colour': 'Green', 'note': 'remove wire | CLEANUP | A010', 'custom_data': {'t6': SHOT['id']}}])

    def test_a_marker_found_by_id_is_left_alone_whatever_its_note_says(self) -> None:
        marker = {'frame': 240, 'note': 'the editor reworded this', 'custom_data': '{"t6": "%s"}' % SHOT['id']}
        plan = plan_markers([SHOT], parsed(markers=[marker]), RULES)
        assert isinstance(plan, Plan)
        self.assertEqual((plan.operations, plan.skipped), ([], ['A010']))

    def test_a_note_that_looks_right_but_has_no_id_is_a_conflict(self) -> None:
        marker = {'frame': 240, 'note': 'remove wire | CLEANUP | A010', 'custom_data': ''}
        refused = plan_markers([SHOT], parsed(markers=[marker]), RULES)
        assert isinstance(refused, Refused)
        self.assertEqual(refused.rule, 'marker_conflict')

    def test_the_marker_at_another_frame_stops_and_asks(self) -> None:
        marker = {'frame': 100, 'note': 'x', 'custom_data': '{"t6": "%s"}' % SHOT['id']}
        refused = plan_markers([SHOT], parsed(markers=[marker]), RULES)
        assert isinstance(refused, Refused)
        self.assertEqual(refused.rule, 'marker_moved')

    def test_a_note_the_parser_would_refuse_is_not_written(self) -> None:
        refused = plan_markers([{**SHOT, 'task': 'two\nlines'}], parsed(), RULES)
        assert isinstance(refused, Refused)
        self.assertEqual(refused.rule, 'note')

    def test_every_stop_is_listed_and_nothing_is_planned(self) -> None:
        other = {**SHOT, 'id': 't6f_' + 'b' * 32, 'shot_code': 'A020', 'marker_frame': 86400 - 5}
        refused = plan_markers([SHOT, other], parsed(markers=[{'frame': 240, 'note': 'mine', 'custom_data': ''}]), RULES)
        assert isinstance(refused, Refused)
        self.assertEqual(refused.rule, 'marker_conflict')
        self.assertIn('record-in is before', refused.reason)


class NestTests(unittest.TestCase):
    def nest(self, state: ResolveState | None = None, shot: dict[str, Any] = SHOT, keys: tuple[str, ...] = ()) -> Plan | Refused:
        return plan_nests([shot], state or parsed(), TRACKS, keys, mint=counter())

    def test_one_timeline_per_plate_with_source_resolution_start_timecode_and_a_spare_frame(self) -> None:
        plan = self.nest()
        assert isinstance(plan, Plan)
        stamp = 't6t_' + '0' * 31 + '1'
        self.assertEqual(plan.operations, [
            {'op': 'timeline.create', 'stamp': stamp, 'name': 'A010_CLEANUP_remove-wire_PL01', 'width': 4096, 'height': 2160, 'start_timecode': '01:00:10:00',
             'clips': [{'source': 'A001C002', 'source_in': '00:00:05:00', 'source_out': '00:00:07:00'}, {'source': 'A001C002', 'source_in': '00:00:20:00', 'source_out': '00:00:22:01'}]},
            {'op': 'timeline.place', 'stamp': stamp, 'track': 1, 'record_in': '01:00:10:00'}])
        self.assertEqual(plan.plates[0]['stable_key'], 'Cut v12 | PL01 | 01:00:10:00')
        self.assertEqual((plan.plates[0]['resolution'], plan.expected[stamp]['start_timecode']), ('4096x2160', '01:00:10:00'))
        self.assertTrue(set(o['op'] for o in plan.operations) <= OPERATIONS)

    def test_the_track_name_is_always_last_and_an_empty_task_is_left_out(self) -> None:
        plan = self.nest(shot={**SHOT, 'task': ''})
        assert isinstance(plan, Plan)
        self.assertEqual(plan.operations[0]['name'], 'A010_CLEANUP_PL01')

    def test_a_plate_that_exists_is_skipped(self) -> None:
        plan = self.nest(keys=('Cut v12 | PL01 | 01:00:10:00',))
        assert isinstance(plan, Plan)
        self.assertEqual((plan.operations, plan.skipped), ([], ['Cut v12 | PL01 | 01:00:10:00']))

    def test_a_second_plate_track_makes_a_second_timeline(self) -> None:
        tracks = state_dict()['tracks']
        tracks[1]['clips'] = [clip(w=1920, h=1080)]
        plan = self.nest(parsed(tracks=tracks))
        assert isinstance(plan, Plan)
        self.assertEqual([o['name'] for o in plan.operations if o['op'] == 'timeline.create'], ['A010_CLEANUP_remove-wire_PL01', 'A010_CLEANUP_remove-wire_EL01'])

    def cases(self) -> list[tuple[str, dict[str, Any]]]:
        straddle = state_dict()['tracks']
        straddle[0]['clips'][1] = clip('01:00:12:00', '01:00:16:00')
        mixed = state_dict()['tracks']
        mixed[0]['clips'][1]['width'] = 1920
        renamed = state_dict()['tracks']
        renamed[0]['name'] = 'V1'
        return [('plate', {'tracks': straddle}), ('plate', {'tracks': mixed}), ('track_name', {'tracks': renamed}),
                ('plate', {'timelines': [{'name': 'A010_CLEANUP_remove-wire_PL01', 'stamp': None}]}), ('state', {'start_timecode': '01:00:00;00'})]

    def test_an_uncovered_case_stops_and_asks(self) -> None:
        for rule, changes in self.cases():
            if rule == 'state':
                continue
            with self.subTest(rule=rule, changes=list(changes)):
                refused = self.nest(parsed(**changes))
                assert isinstance(refused, Refused)
                self.assertEqual(refused.rule, rule)

    def test_a_drop_frame_cut_is_not_planned(self) -> None:
        refused = self.nest(shot={**SHOT, 'record_in': '01:00:10;00'})
        assert isinstance(refused, Refused)
        self.assertEqual(refused.rule, 'timecode')


class RenameTests(unittest.TestCase):
    KEY_A, KEY_B = 'Cut v12 | PL01 | 01:00:10:00', 'Cut v12 | PL01 | 01:00:20:00'
    PLATES = [{'timeline_id': 't6t_a', 'stable_key': KEY_A}, {'timeline_id': 't6t_b', 'stable_key': KEY_B}]

    def state(self) -> ResolveState:
        return parsed(timelines=[{'name': 'Cut v12', 'stamp': None}, {'name': 'old_a', 'stamp': 't6t_a'}, {'name': 'old_b', 'stamp': 't6t_b'}, {'name': 'Scratch', 'stamp': None}])

    @staticmethod
    def row(name: str, key: str) -> list[str]:
        parts = key.split(' | ')
        return encode_row(name, StableKey(*parts), ['x'])

    def test_renames_in_two_phases_by_stable_key_only(self) -> None:
        plan = plan_renames([self.row('A010_X_PL01', self.KEY_A), self.row('B010_X_PL01', self.KEY_B)], self.PLATES, self.state())
        assert isinstance(plan, Plan)
        self.assertEqual([(o['from'], o['to']) for o in plan.operations],
                         [('old_a', 't6tmp_t6t_a'), ('old_b', 't6tmp_t6t_b'), ('t6tmp_t6t_a', 'A010_X_PL01'), ('t6tmp_t6t_b', 'B010_X_PL01')])
        self.assertTrue(set(o['op'] for o in plan.operations) <= OPERATIONS)

    def test_two_plates_may_swap_names(self) -> None:
        plan = plan_renames([self.row('old_b', self.KEY_A), self.row('old_a', self.KEY_B)], self.PLATES, self.state())
        assert isinstance(plan, Plan)
        self.assertEqual(len(plan.operations), 4)

    def test_an_unchanged_name_is_skipped(self) -> None:
        plan = plan_renames([self.row('old_a', self.KEY_A)], self.PLATES, self.state())
        assert isinstance(plan, Plan)
        self.assertEqual((plan.operations, plan.skipped), ([], [self.KEY_A]))

    def test_stops(self) -> None:
        unknown = self.row('N_X', 'Cut v12 | PL01 | 01:00:99:00')
        cases = [('unknown_key', [unknown]), ('duplicate_key', [self.row('N_X', self.KEY_A), self.row('N_Y', self.KEY_A)]),
                 ('name_taken', [self.row('Scratch', self.KEY_A)]), ('duplicate_name', [self.row('N_X', self.KEY_A), self.row('N_X', self.KEY_B)]),
                 ('row', [['a name', 'not a key']]), ('timeline_missing', [self.row('N_X', self.KEY_A)])]
        for rule, rows in cases:
            state = self.state()
            if rule == 'timeline_missing':
                state = parsed(timelines=[{'name': 'old_b', 'stamp': 't6t_b'}])
            with self.subTest(rule=rule):
                refused = plan_renames(rows, self.PLATES, state)
                assert isinstance(refused, Refused)
                self.assertEqual(refused.rule, rule)

    def test_a_name_alone_never_matches(self) -> None:
        refused = plan_renames([self.row('N_X', 'Other cut | PL01 | 01:00:10:00')], self.PLATES, self.state())
        assert isinstance(refused, Refused)
        self.assertEqual(refused.rule, 'unknown_key')


class ValidatorTests(unittest.TestCase):
    def planned(self) -> tuple[Plan, str]:
        plan = plan_nests([SHOT], parsed(), TRACKS, mint=counter())
        assert isinstance(plan, Plan)
        return plan, next(iter(plan.expected))

    def result(self, stamp: str, **changes: Any) -> dict[str, Any]:
        good = {'timelines': [{'stamp': stamp, 'name': 'A010_CLEANUP_remove-wire_PL01', 'start_timecode': '01:00:10:00'}],
                'placements': [{'stamp': stamp, 'left_offset': 0, 'right_offset': 0}]}
        return {**good, **changes}

    def test_a_good_apply_passes(self) -> None:
        plan, stamp = self.planned()
        self.assertIsNone(validate_apply(plan, self.result(stamp)))

    def test_any_non_zero_offset_fails_the_placement(self) -> None:
        plan, stamp = self.planned()
        for left, right in ((1, 0), (0, -1), (0, 2)):
            refused = validate_apply(plan, self.result(stamp, placements=[{'stamp': stamp, 'left_offset': left, 'right_offset': right}]))
            assert isinstance(refused, Refused)
            self.assertEqual(refused.rule, 'validate_placement')
        refused = validate_apply(plan, self.result(stamp, placements=[]))
        assert isinstance(refused, Refused)

    def test_a_wrong_name_or_start_timecode_fails(self) -> None:
        plan, stamp = self.planned()
        good = self.result(stamp)
        wrong = copy.deepcopy(good)
        wrong['timelines'][0].update(name='other', start_timecode='01:00:00:00')
        refused = validate_apply(plan, wrong)
        assert isinstance(refused, Refused)
        self.assertEqual(refused.rule, 'validate_name')
        self.assertIn('start', refused.reason)
        missing = validate_apply(plan, {'timelines': [], 'placements': good['placements']})
        assert isinstance(missing, Refused)
        self.assertEqual(missing.rule, 'validate_missing')

    def test_a_rename_is_checked_by_name_only(self) -> None:
        plan = plan_renames([encode_row('N_X', StableKey('Cut v12', 'PL01', '01:00:10:00'))], [{'timeline_id': 't6t_a', 'stable_key': 'Cut v12 | PL01 | 01:00:10:00'}],
                            parsed(timelines=[{'name': 'old', 'stamp': 't6t_a'}]))
        assert isinstance(plan, Plan)
        self.assertIsNone(validate_apply(plan, {'timelines': [{'stamp': 't6t_a', 'name': 'N_X'}]}))
        self.assertIsNotNone(validate_apply(plan, {'timelines': [{'stamp': 't6t_a', 'name': 'old'}]}))


class OperationRegistryTests(unittest.TestCase):
    def test_an_apply_with_an_unregistered_operation_is_refused(self) -> None:
        from test_resolve_agent import Flow
        flow = Flow(self)
        plan_id, _ = flow.plan()
        job = flow.jobs.claim('resolve-agent:mini')
        assert job
        flow.jobs.report(plan_id, job.token, {'resolve_version': '1', 'state': {}}, 'resolve-agent:mini')
        with flow.registry._transaction() as db, self.assertRaises(Refusal) as caught:
            flow.jobs.enqueue_apply(db, plan_job=plan_id, operations=[{'op': 'project.delete'}], key='x')
        self.assertEqual(caught.exception.rule, 'operation')
        self.assertIsInstance(flow.jobs, ResolveAgentJobs)
