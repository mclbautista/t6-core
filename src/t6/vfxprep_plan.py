"""vfxprep plans and validators: markers, per-shot timelines and renames (#788, spec #771).

Pure: no Resolve, no database. Every builder reads the state the Resolve agent reported (the result of a `resolve.plan` job) and the
shots and plates of the Package; a name alone is never enough to find a marker, a clip or a timeline. A case no rule covers stops the
plan with a named refusal (`Refused`), listing every stop, and nothing is guessed. A plan is a list of operations for `enqueue_apply`
(`t6.resolve.agent_jobs.OPERATIONS`) plus what the validators expect the agent to report after the apply.

The state the agent reports (t6's own protocol; the real agent is a later ticket and must send exactly this):
    {'main_timeline': str, 'frame_rate': int, 'start_timecode': 'HH:MM:SS:FF',
     'markers': [{'frame': int, 'note': str, 'custom_data': str}],              # frame counts from the timeline's start
     'timelines': [{'name': str, 'stamp': str | None}],
     'tracks': [{'index': int, 'name': str, 'clips': [{'record_in', 'record_out', 'source', 'source_in', 'source_out', 'width', 'height'}]}]}
and after an apply, in the apply result: {'timelines': [{'stamp', 'name', 'start_timecode'}], 'placements': [{'stamp', 'left_offset', 'right_offset'}]}.
Timecodes are non-drop `HH:MM:SS:FF`; a drop-frame timecode stops the plan.
"""
from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from t6.domain.vfxprep_rules import CategoryRule, MarkerNote, StableKey, VfxprepRuleError, decode_row, format_key, format_note, shot_name
from t6.ids import EntityKind, T6Id
from t6.verbs import Refused

_TC = re.compile(r'(\d\d):(\d\d):(\d\d):(\d\d)')
TEMP_PREFIX = 't6tmp_'


@dataclass
class Plan:
    operations: list[dict[str, Any]] = field(default_factory=list)
    expected: dict[str, dict[str, Any]] = field(default_factory=dict)  # by timeline stamp: what the validators check after the apply
    plates: list[dict[str, Any]] = field(default_factory=list)  # the `vfx_plates` rows a nest creates (the verb writes them after a good apply)
    skipped: list[str] = field(default_factory=list)


class _Stops:
    def __init__(self) -> None:
        self.found: list[tuple[str, str]] = []

    def add(self, rule: str, reason: str) -> None:
        self.found.append((rule, reason))

    def refusal(self) -> Refused | None:
        return Refused(rule=self.found[0][0], reason='; '.join(r for _, r in self.found)) if self.found else None


def _frames(timecode: str, rate: int) -> int:
    match = _TC.fullmatch(timecode)
    if not match:
        raise VfxprepRuleError(f'{timecode!r} is not a non-drop timecode HH:MM:SS:FF')
    h, m, s, f = (int(p) for p in match.groups())
    if f >= rate:
        raise VfxprepRuleError(f'{timecode!r} has more frames than the {rate} fps rate')
    return ((h * 60 + m) * 60 + s) * rate + f


def _timecode(frames: int, rate: int) -> str:
    seconds, f = divmod(frames, rate)
    return f'{seconds // 3600:02d}:{seconds // 60 % 60:02d}:{seconds % 60:02d}:{f:02d}'


@dataclass(frozen=True)
class Clip:
    record_in: str
    record_out: str
    source: str
    source_in: str
    source_out: str
    width: int
    height: int


@dataclass(frozen=True)
class Track:
    index: int
    name: str
    clips: tuple[Clip, ...]


@dataclass(frozen=True)
class Marker:
    frame: int
    note: str
    custom_data: str


@dataclass(frozen=True)
class ResolveState:
    main_timeline: str
    frame_rate: int
    start_timecode: str
    markers: tuple[Marker, ...]
    timelines: tuple[tuple[str, str | None], ...]  # (name, stamp)
    tracks: tuple[Track, ...]

    @classmethod
    def from_report(cls, reported: Mapping[str, Any] | None) -> ResolveState | Refused:
        """The state of a finished `resolve.plan` job (`ResolveAgentJobs.result`); a missing or malformed report is refused, never repaired."""
        state = reported.get('result', {}).get('state') if isinstance(reported, Mapping) and reported.get('outcome') == 'done' else None
        if not isinstance(state, dict):
            return Refused(rule='state', reason='The plan job has not reported a Resolve state')
        try:
            rate = int(state['frame_rate'])
            _frames(state['start_timecode'], rate)
            return cls(str(state['main_timeline']), rate, state['start_timecode'],
                       tuple(Marker(int(m['frame']), str(m['note']), str(m['custom_data'])) for m in state['markers']),
                       tuple((str(t['name']), t['stamp'] if isinstance(t['stamp'], str) else None) for t in state['timelines']),
                       tuple(Track(int(t['index']), str(t['name']), tuple(Clip(**{k: c[k] for k in Clip.__dataclass_fields__}) for c in t['clips'])) for t in state['tracks']))
        except (KeyError, TypeError, ValueError, VfxprepRuleError) as error:
            return Refused(rule='state', reason=f'The reported Resolve state is malformed: {error!r}')


def plan_markers(shots: Sequence[Mapping[str, Any]], state: ResolveState, rules: Sequence[CategoryRule]) -> Plan | Refused:
    """One thin marker per shot: customData `{"t6": id}` and the human note. A marker found by that ID is left as it is; a user's marker is never touched."""
    plan, stops = Plan(), _Stops()
    by_id: dict[str, Marker] = {}
    for marker in state.markers:
        try:
            data = json.loads(marker.custom_data)
        except ValueError:
            continue
        if isinstance(data, dict) and isinstance(data.get('t6'), str):
            by_id.setdefault(data['t6'], marker)
    first = _frames(state.start_timecode, state.frame_rate)
    colours = {r.category: r.colour for r in rules}
    for shot in shots:
        code, frame = shot['shot_code'], shot['marker_frame'] - first
        found = by_id.get(shot['id'])
        if found:
            if found.frame == frame:
                plan.skipped.append(code)
            else:
                stops.add('marker_moved', f'{code}: its marker is at frame {found.frame}, the cut says {frame}')
            continue
        if frame < 0:
            stops.add('marker_range', f'{code}: record-in is before the main timeline starts')
            continue
        if any(m.frame == frame for m in state.markers):
            stops.add('marker_conflict', f'{code}: frame {frame} already holds a marker that is not this shot\'s')
            continue
        try:
            note = format_note(MarkerNote(shot['shot_code'], shot['category'], shot['task']))
        except VfxprepRuleError as error:
            stops.add('note', f'{code}: {error}')
            continue
        plan.operations.append({'op': 'marker.add', 'frame': frame, 'colour': colours.get(shot['category']), 'note': note, 'custom_data': {'t6': shot['id']}})
    return stops.refusal() or plan


def plan_nests(shots: Sequence[Mapping[str, Any]], state: ResolveState, track_names: Sequence[tuple[str, str]], existing_keys: Sequence[str] = (),
               mint: Callable[[], str] = lambda: str(T6Id.mint(EntityKind.TIMELINE))) -> Plan | Refused:
    """One timeline per plate: the clips of one track under one marker, at their source resolution. `track_names` is the profile's (`V1`, `PL01`)."""
    plan, stops, rate = Plan(), _Stops(), state.frame_rate
    taken = {name for name, _ in state.timelines}
    for shot in shots:
        code = shot['shot_code']
        try:
            lo, hi = _frames(shot['record_in'], rate), _frames(shot['record_out'], rate)
        except VfxprepRuleError as error:
            stops.add('timecode', f'{code}: {error}')
            continue
        for video, name in track_names:
            track = next((t for t in state.tracks if f'V{t.index}' == video), None)
            if track is None or track.name != name:
                stops.add('track_name', f'{code}: track {video} is {track.name if track else "missing"}, the profile says {name}')
                continue
            try:
                under = []
                for clip in track.clips:
                    start, end = _frames(clip.record_in, rate), _frames(clip.record_out, rate)
                    if end <= lo or start >= hi:
                        continue
                    if start < lo or end > hi:
                        raise VfxprepRuleError(f'{clip.source} runs across the marker range')
                    under.append(clip)
                if not under:
                    continue  # no plate on this track for this shot
                if len({(c.width, c.height) for c in under}) != 1 or not all(c.width > 0 and c.height > 0 for c in under):
                    raise VfxprepRuleError('its clips have no single source resolution')
                key = format_key(StableKey(state.main_timeline, track.name, under[0].record_in))
                if key in existing_keys:
                    plan.skipped.append(key)
                    continue
                label = shot_name(code, shot['category'], shot['task'], track.name)
                if label in taken:
                    raise VfxprepRuleError(f'a timeline named {label} already exists')
                clips = [{'source': c.source, 'source_in': c.source_in, 'source_out': c.source_out} for c in under]
                clips[-1]['source_out'] = _timecode(_frames(under[-1].source_out, rate) + 1, rate)  # one spare source frame
            except VfxprepRuleError as error:
                stops.add('plate', f'{code} {name}: {error}')
                continue
            taken.add(label)
            stamp, resolution = mint(), f'{under[0].width}x{under[0].height}'
            plan.operations += [{'op': 'timeline.create', 'stamp': stamp, 'name': label, 'width': under[0].width, 'height': under[0].height,
                                 'start_timecode': under[0].record_in, 'clips': clips},
                                {'op': 'timeline.place', 'stamp': stamp, 'track': track.index, 'record_in': under[0].record_in}]
            plan.expected[stamp] = {'name': label, 'start_timecode': under[0].record_in, 'placed': True}
            plan.plates.append({'timeline_id': stamp, 'shot_id': shot['id'], 'track_name': track.name, 'timeline_name': label,
                                'source_clips': json.dumps([c.source for c in under]), 'source_in': under[0].source_in, 'source_out': under[-1].source_out,
                                'resolution': resolution, 'stable_key': key})
    return stops.refusal() or plan


def plan_renames(rows: Sequence[Sequence[str]], plates: Sequence[Mapping[str, Any]], state: ResolveState) -> Plan | Refused:
    """Rename plates from sheet rows, matched by the stable key only, in two phases (temporary names first) so swapped names cannot collide."""
    plan, stops = Plan(), _Stops()
    by_key = {p['stable_key']: p for p in plates}
    current = {stamp: name for name, stamp in state.timelines if stamp}
    seen: dict[str, str] = {}
    changes: list[tuple[str, str, str]] = []  # (stamp, from, to)
    for number, cells in enumerate(rows, 1):
        try:
            name, key = decode_row(cells)
            text = format_key(key)
        except VfxprepRuleError as error:
            stops.add('row', f'row {number}: {error}')
            continue
        plate = by_key.get(text)
        if plate is None:
            stops.add('unknown_key', f'row {number}: no plate has the stable key {text!r}')
        elif text in seen:
            stops.add('duplicate_key', f'row {number}: the stable key {text!r} is already used by row {seen[text]}')
        elif plate['timeline_id'] not in current:
            stops.add('timeline_missing', f'row {number}: Resolve has no timeline stamped {plate["timeline_id"]}')
        else:
            seen[text] = str(number)
            if current[plate['timeline_id']] == name:
                plan.skipped.append(text)
            else:
                changes.append((plate['timeline_id'], current[plate['timeline_id']], name))
    renaming = {stamp for stamp, _, _ in changes}
    outside = {name for stamp, name in current.items() if stamp not in renaming} | {name for name, stamp in state.timelines if not stamp}
    finals = [to for _, _, to in changes]
    for stamp, _, to in changes:
        if to in outside:
            stops.add('name_taken', f'{to} is the name of another timeline')
        if finals.count(to) > 1:
            stops.add('duplicate_name', f'{to} is the new name of more than one plate')
    if stops.found:
        return stops.refusal() or plan
    plan.operations = [{'op': 'timeline.rename', 'stamp': stamp, 'from': old, 'to': TEMP_PREFIX + stamp} for stamp, old, _ in changes]
    plan.operations += [{'op': 'timeline.rename', 'stamp': stamp, 'from': TEMP_PREFIX + stamp, 'to': to} for stamp, _, to in changes]
    plan.expected = {stamp: {'name': to, 'start_timecode': None, 'placed': False} for stamp, _, to in changes}
    return plan


def validate_apply(plan: Plan, result: Mapping[str, Any]) -> Refused | None:
    """Check what the agent reported after an apply: names, start timecodes and placements with left and right offset 0."""
    stops = _Stops()
    timelines = {t.get('stamp'): t for t in result.get('timelines', []) if isinstance(t, Mapping)}
    placements = {p.get('stamp'): p for p in result.get('placements', []) if isinstance(p, Mapping)}
    for stamp, want in plan.expected.items():
        got = timelines.get(stamp)
        if got is None:
            stops.add('validate_missing', f'{stamp}: the agent did not report the timeline')
            continue
        if got.get('name') != want['name']:
            stops.add('validate_name', f'{stamp}: named {got.get("name")!r}, expected {want["name"]!r}')
        if want['start_timecode'] is not None and got.get('start_timecode') != want['start_timecode']:
            stops.add('validate_start_timecode', f'{want["name"]}: starts at {got.get("start_timecode")!r}, expected {want["start_timecode"]!r}')
        if want['placed']:
            placed = placements.get(stamp)
            if placed is None or placed.get('left_offset') != 0 or placed.get('right_offset') != 0:
                stops.add('validate_placement', f'{want["name"]}: placement offsets are {None if placed is None else (placed.get("left_offset"), placed.get("right_offset"))}, expected (0, 0)')
    return stops.refusal()
