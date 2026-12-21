"""vfxprep plans: the exact operations for `mark`, `nest` and `rename`, and the validators that check them (spec #771, #788).

Pure: no I/O, no Resolve. Every plan is built from the state a Resolve agent reported (`resolve.plan` job report, see
`t6.integrations.resolve.agent_jobs`), never from names alone: a plate is found by its `t6t_` stamp (the customData of the marker at
the timeline's first frame), a marker by its customData, a clip by its pool entry. A case no rule covers raises
`PlanRefusal` with a named rule, so the verb stops and asks instead of guessing.

The operations are the agent's fixed vocabulary (resolve-automation `operations.py`): `marker.add`,
`timeline.set_start_timecode`, `timeline.create_nested`. `timeline.rename` is `{"op": "timeline.rename", "timeline": <current name>, "name": <new name>}`; `timeline.create_nested` carries the required
`"resolution": {"width", "height"}` (resolve-automation dc0b431), and the agent's state has `"resolution": "WxH"` per timeline.

State shape (agent `read_state`): `{project, main, timelines: [{name, start_frame, start_timecode, markers: {offset: {name,
note, customData, ...}}, tracks: {index: [{name, start, end, duration, left_offset, right_offset}]}}], pool: [{name, type,
frames, resolution}]}`. Marker keys are offsets from the timeline start; `Shot.marker_frame` is the absolute record frame.
"""
from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from t6.ids import EntityKind, T6Id
from t6.deliverables.vfxprep.rules import Note, NoteError, categorize, format_note, shot_name, slug

SPARE = 1
"""A nested timeline placed whole plays one frame shorter than its content (measured fact): the plan adds one source frame."""
STAMP_FRAME = 0
TRACKS = {'PL': 1, 'EL': 2}
"""Studio SOP: `PL01` is on V1, `EL01` on V2. A track name outside it is an uncovered case."""
TMP_PREFIX = 't6tmp-'
_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,119}')
_TIMECODE = re.compile(r'\d\d:\d\d:\d\d[:;]\d\d')
_RESOLUTION = re.compile(r'([1-9]\d{0,5})x([1-9]\d{0,5})')
_STATE = Mapping[str, Any]
Operation = dict[str, Any]


class PlanRefusal(Exception):
    """A rule met a case it does not cover; `rule` names it. The verb turns it into `Refused(rule, reason)`."""

    def __init__(self, rule: str, reason: str) -> None:
        super().__init__(reason)
        self.rule, self.reason = rule, reason


@dataclass(frozen=True)
class Clip:
    source: str
    start_frame: int
    end_frame: int
    """Source frames, end exclusive, as the Premiere read gave them (without the spare frame)."""


@dataclass(frozen=True)
class Plate:
    track_name: str
    stamp: str
    clips: tuple[Clip, ...]
    resolution: str | None = None
    track: int | None = None
    """The video track index the plate sits on (V<n>); None takes the studio default for its name (`video_track`)."""


@dataclass(frozen=True)
class Shot:
    id: str
    code: str
    task: str | None
    record_in: str
    marker_frame: int
    sequence: str
    graphic_index: int
    track: str
    ocf: str | None = None
    src_tc_in: str | None = None
    src_tc_out: str | None = None
    clamped: bool = False
    plates: tuple[Plate, ...] = ()


def stamp_for(package: str, shot_id: str, track_name: str) -> str:
    """The `t6t_` stamp of a plate: fixed by package, shot and track, so a repeated plan shows the same stamp."""
    digest = hashlib.sha256(f'{package}|{shot_id}|{track_name}'.encode()).hexdigest()[:32]
    return str(T6Id(EntityKind.TIMELINE, 't6t_' + digest))


def video_track(track_name: str) -> int:
    match = re.fullmatch(r'([A-Z]{2})\d\d', track_name)
    if not match or match.group(1) not in TRACKS:
        raise PlanRefusal('track_unmapped', f'Track {track_name!r} is not PL01 (V1) or EL01 (V2); say which video track it sits on')
    return TRACKS[match.group(1)]


# Validators.

def validate_name(name: object) -> str:
    """A timeline name: letters, digits, `_` and `-`, no comma, not empty. Returns it; raises PlanRefusal."""
    if not isinstance(name, str) or not _NAME.fullmatch(name):
        raise PlanRefusal('bad_name', f'{name!r} is not a valid timeline name (letters, digits, "_" and "-" only)')
    return name


def validate_timecode(timecode: object) -> str:
    if not isinstance(timecode, str) or not _TIMECODE.fullmatch(timecode):
        raise PlanRefusal('bad_timecode', f'{timecode!r} is not a timecode HH:MM:SS:FF')
    return timecode


def parse_resolution(value: object) -> dict[str, int]:
    """A pool `"WxH"` string as the agent's `{"width": int, "height": int}`; raises PlanRefusal (`bad_resolution`)."""
    match = _RESOLUTION.fullmatch(value) if isinstance(value, str) else None
    if not match:
        raise PlanRefusal('bad_resolution', f'{value!r} is not a resolution WxH')
    return {'width': int(match.group(1)), 'height': int(match.group(2))}


def is_t6_tag(custom_data: object) -> bool:
    """A T6 marker tag: a `t6t_` stamp, or JSON with a `t6` key. Nothing else is T6's to delete."""
    if not isinstance(custom_data, str):
        return False
    if custom_data.startswith('t6t_'):
        return True
    try:
        parsed = json.loads(custom_data)
    except ValueError:
        return False
    return isinstance(parsed, dict) and 't6' in parsed


def validate_operations(operations: Sequence[Mapping[str, Any]]) -> None:
    """Check names and start timecodes in the operations before they are sent."""
    for op in operations:
        kind = op.get('op')
        if kind == 'timeline.create_nested':
            validate_name(op.get('name'))
            validate_timecode(op.get('start_timecode'))
            resolution = op.get('resolution')
            if not isinstance(resolution, Mapping) or set(resolution) != {'width', 'height'} \
                    or any(not isinstance(v, int) or isinstance(v, bool) or v < 1 for v in resolution.values()):
                raise PlanRefusal('bad_resolution', f'{resolution!r} is not {{"width": int, "height": int}}')
        elif kind == 'timeline.set_start_timecode':
            validate_timecode(op.get('timecode'))
        elif kind == 'timeline.rename':
            validate_name(op.get('name'))
        elif kind in ('marker.add', 'marker.delete'):
            if not isinstance(op.get('frame'), int) or op['frame'] < 0:
                raise PlanRefusal('bad_frame', f'marker frame {op.get("frame")!r} is not an offset of 0 or more')
            if kind == 'marker.delete' and not is_t6_tag(op.get('custom_data')):
                raise PlanRefusal('not_t6_marker', 'A marker is deleted only by its T6 tag')
        elif kind == 'timeline.delete':
            if not isinstance(op.get('stamp'), str) or not op['stamp'].startswith('t6t_'):
                raise PlanRefusal('bad_stamp', 'A timeline is deleted only by its t6t_ stamp')
        elif kind == 'timeline.import':
            if not isinstance(op.get('file'), str) or not op['file'].strip() or not isinstance(op.get('names'), list) or not op['names']:
                raise PlanRefusal('bad_import', 'An import needs a file and the timeline names')
        else:
            raise PlanRefusal('unknown_op', f'{kind!r} is not an operation of the Resolve agent')


def find_timeline(state: _STATE, name: str) -> dict[str, Any] | None:
    return next((t for t in state['timelines'] if t['name'] == name), None)


def validate_state(state: _STATE, operations: Sequence[Mapping[str, Any]], main_is_current: bool = True) -> dict[str, Any]:
    """Check a re-read `state` against the operations: markers, names, start timecodes, and for each placement left and right offsets 0
    and the duration (sum of clip lengths less the spare frame). `{ok, checks}`; a placement with any non-zero offset fails."""
    checks: list[dict[str, Any]] = [{'check': 'main timeline current', 'ok': main_is_current}]
    for n, op in enumerate(operations):
        kind = op['op']
        if kind == 'marker.add':
            marker = ((find_timeline(state, op['timeline']) or {'markers': {}})['markers']).get(str(op['frame']))
            ok = bool(marker) and marker['name'] == op['name'] and marker['note'] == op['note'] and marker.get('customData', '') == op['custom_data']
            checks.append({'op': n, 'check': 'marker', 'ok': ok})
        elif kind == 'timeline.set_start_timecode':
            timeline = find_timeline(state, op['timeline'])
            checks.append({'op': n, 'check': 'start timecode', 'ok': timeline is not None and timeline['start_timecode'] == op['timecode']})
        elif kind == 'timeline.rename':
            later = [o for o in operations[n + 1:] if o['op'] == 'timeline.import' and op['timeline'] in o['names']
                     or o['op'] in ('timeline.rename', 'timeline.create_nested') and op['timeline'] in (o.get('name'),)]
            checks.append({'op': n, 'check': 'renamed', 'ok': find_timeline(state, op['name']) is not None and (bool(later) or find_timeline(state, op['timeline']) is None)})
        elif kind == 'marker.delete':
            held = ((find_timeline(state, op['timeline']) or {'markers': {}})['markers']).get(str(op['frame']))
            checks.append({'op': n, 'check': 'marker deleted', 'ok': held is None or held.get('customData', '') != op['custom_data']})
        elif kind == 'timeline.delete':
            gone = find_timeline(state, op['timeline']) is None
            place = op.get('place')
            items = [] if not place else [i for i in ((find_timeline(state, state['main']) or {'tracks': {}})['tracks']).get(str(place['track']), [])
                                          if i['name'] == op['timeline'] and i['start'] == place['record_frame']]
            checks.append({'op': n, 'check': 'timeline deleted', 'ok': gone and not items})
        elif kind == 'timeline.import':
            for want in op['expect']:
                timeline = find_timeline(state, want['name'])
                checks.append({'op': n, 'check': f'imported {want["name"]}', 'ok': timeline is not None and timeline['start_timecode'] == want['start_timecode']
                               and sorted(int(k) for k in timeline['markers']) == want['markers']})
            checks.append({'op': n, 'check': 'main timeline', 'ok': state.get('main') == op['main']})
        else:
            timeline = find_timeline(state, op['name'])
            checks.append({'op': n, 'check': 'nested name and start timecode', 'ok': timeline is not None and timeline['start_timecode'] == op['start_timecode']})
            if timeline is not None and 'resolution' in timeline:  # the agent reports it per timeline as "WxH"
                resolution = op['resolution']
                checks.append({'op': n, 'check': 'nested resolution', 'ok': timeline['resolution'] == f'{resolution["width"]}x{resolution["height"]}'})
            items = [i for i in ((find_timeline(state, state['main']) or {'tracks': {}})['tracks']).get(str(op['place']['track']), [])
                     if i['name'] == op['name'] and i['start'] == op['place']['record_frame']]
            item = items[0] if len(items) == 1 else None
            checks.append({'op': n, 'check': 'placement offsets 0 and 0', 'ok': item is not None and item['left_offset'] == 0 and item['right_offset'] == 0})
            expected = sum(c['end_frame'] - c['start_frame'] for c in op['clips']) - SPARE
            checks.append({'op': n, 'check': 'placement duration', 'ok': item is not None and item['duration'] == expected})
    return {'ok': all(c['ok'] for c in checks), 'checks': checks}


# Plans.

def _main(state: _STATE) -> dict[str, Any]:
    main = find_timeline(state, state.get('main', '')) if isinstance(state.get('timelines'), list) else None
    if main is None:
        raise PlanRefusal('no_main_timeline', 'The reported state has no main timeline')
    return main


def _custom(marker: Mapping[str, Any]) -> str:
    return str(marker.get('customData') or '')


def marker_operations(state: _STATE, shots: Sequence[Shot], rules: Sequence[Sequence[str]] | None = None) -> list[Operation]:
    """One `marker.add` per shot on the main timeline: thin customData `{"t6": id}`, the human note, the category colour. `rules` are the show profile's
    category rules (None: studio defaults).
    A shot already carrying its marker adds nothing; a frame held by anything else stops the plan."""
    main = _main(state)
    operations: list[Operation] = []
    for shot in shots:
        offset = shot.marker_frame - int(main['start_frame'])
        if offset < 0:
            raise PlanRefusal('marker_before_start', f'{shot.code}: record frame {shot.marker_frame} is before the main timeline start')
        category = categorize(shot.task, rules)
        try:
            note = format_note(Note(description=(shot.task or '').strip() or None, category=category.category, ocf=shot.ocf, src_tc_in=shot.src_tc_in,
                                    src_tc_out=shot.src_tc_out, clamped=shot.clamped, has_ocf_line=True, sequence=shot.sequence, track=shot.track,
                                    clip_index=shot.graphic_index))
        except NoteError as error:
            raise PlanRefusal('bad_note', f'{shot.code}: {error}') from error
        operation = {'op': 'marker.add', 'timeline': main['name'], 'frame': offset, 'color': category.colour, 'name': shot.code, 'note': note,
                     'duration': 1, 'custom_data': json.dumps({'t6': shot.id}, separators=(',', ':'))}
        held = main['markers'].get(str(offset))
        if held is None:
            operations.append(operation)
        elif _custom(held) != operation['custom_data']:
            raise PlanRefusal('marker_taken', f'{shot.code}: the main timeline has another marker at frame {offset}')
        elif held.get('name') != shot.code or held.get('note') != note:
            raise PlanRefusal('marker_differs', f'{shot.code}: its marker text differs from the note T6 would write; fix or clear it first')
    validate_operations(operations)
    return operations


def _pool_clip(state: _STATE, source: str) -> dict[str, Any]:
    found = [c for c in state.get('pool', []) if c['name'] == source]
    if not found:
        raise PlanRefusal('source_not_in_pool', f'Source clip {source!r} is not in the media pool')
    if len(found) > 1:
        raise PlanRefusal('source_ambiguous', f'Source clip {source!r} is in the media pool more than once')
    entry: dict[str, Any] = found[0]
    return entry


def nest_operations(state: _STATE, shots: Sequence[Shot], rules: Sequence[Sequence[str]] | None = None) -> list[Operation]:
    """Per plate: `timeline.create_nested` (`resolution` from the plate, else the clips' pool resolution, which must agree; clips at source frames plus one spare frame at the end, start timecode = record-in, placed whole on
    its track at the record-in frame, over its own source clips) and a `marker.add` of the `t6t_` stamp on the nested timeline's first frame. The name always ends with the
    track name. A plate already nested (its stamp is on a timeline of that name) adds nothing; anything else in the way stops the plan."""
    main = _main(state)
    operations: list[Operation] = []
    names: set[str] = set()
    for shot in shots:
        validate_timecode(shot.record_in)
        category = categorize(shot.task, rules).category
        for plate in shot.plates:
            try:
                T6Id.parse(plate.stamp, EntityKind.TIMELINE)
            except ValueError as error:
                raise PlanRefusal('bad_stamp', f'{shot.code} {plate.track_name}: the stamp is not a t6t_ Timeline ID') from error
            track = plate.track if plate.track is not None else video_track(plate.track_name)
            name = validate_name(shot_name(shot.code, category, shot.task, plate.track_name))
            if not name.endswith('_' + slug(plate.track_name)):
                raise PlanRefusal('bad_name', f'{name}: the track name is not appended')
            if name in names:
                raise PlanRefusal('name_taken', f'Two plates would be named {name}')
            names.add(name)
            existing = find_timeline(state, name)
            if existing is not None:
                if _custom(existing['markers'].get(str(STAMP_FRAME), {})) == plate.stamp:
                    continue
                raise PlanRefusal('name_taken', f'A timeline named {name} already exists and is not this plate')
            if not plate.clips:
                raise PlanRefusal('no_clips', f'{shot.code} {plate.track_name}: the plate has no clips')
            clips: list[dict[str, Any]] = []
            for position, clip in enumerate(plate.clips):
                entry = _pool_clip(state, clip.source)
                if plate.resolution and entry.get('resolution') != plate.resolution:
                    raise PlanRefusal('resolution_mismatch', f'{clip.source}: the pool says {entry.get("resolution")}, the plate says {plate.resolution}')
                end = clip.end_frame + (SPARE if position == len(plate.clips) - 1 else 0)
                try:
                    frames = int(str(entry.get('frames')))
                except ValueError:
                    frames = None
                if not 0 <= clip.start_frame < clip.end_frame:
                    raise PlanRefusal('bad_range', f'{clip.source}: empty or negative source range')
                if frames is not None and end > frames:
                    raise PlanRefusal('no_spare_frame', f'{clip.source}: no source frame left after {clip.end_frame} for the spare frame ({frames} frames)')
                clips.append({'source': clip.source, 'start_frame': clip.start_frame, 'end_frame': end})
            resolutions = {str(_pool_clip(state, c.source).get('resolution')) for c in plate.clips}
            if len(resolutions) > 1:
                raise PlanRefusal('plate_resolution_differs', f'{shot.code} {plate.track_name}: its clips have different resolutions ({", ".join(sorted(resolutions))})')
            resolution = parse_resolution(plate.resolution or resolutions.pop())
            length = sum(c['end_frame'] - c['start_frame'] for c in clips) - SPARE
            sources = {clip.source for clip in plate.clips}
            for item in main['tracks'].get(str(track), []):
                if item['name'] in sources:
                    continue  # the plate's own source clips: the nested timeline takes their place
                if item['start'] < shot.marker_frame + length and shot.marker_frame < item['end']:
                    raise PlanRefusal('placement_overlap', f'{name}: V{track} already holds {item["name"]!r} at that record frame')
            operations.append({'op': 'timeline.create_nested', 'name': name, 'start_timecode': shot.record_in, 'resolution': resolution, 'clips': clips,
                               'place': {'track': track, 'record_frame': shot.marker_frame}})
            operations.append({'op': 'marker.add', 'timeline': name, 'frame': STAMP_FRAME, 'color': 'Blue', 'name': 'T6', 'note': 'T6 Timeline stamp',
                               'duration': 1, 'custom_data': plate.stamp})
    validate_operations(operations)
    return operations


def rename_operations(state: _STATE, plates: Sequence[Mapping[str, str]], names: Mapping[str, str]) -> list[Operation]:
    """Two-phase renames, by stable key only. `plates` are the T6 rows (`stamp`, `stable_key`); `names` is the decoded sheet `{stable_key: name}`.
    Each plate is found in the state by its stamp. Phase 1 gives every renamed timeline a temporary name, phase 2 the final one, so names may swap."""
    main = _main(state)
    by_key = {p['stable_key']: p for p in plates}
    unknown = sorted(set(names) - set(by_key))
    if unknown:
        raise PlanRefusal('unknown_stable_key', 'The sheet names no plate for: ' + ', '.join(unknown))
    final: dict[str, str] = {}
    moves: list[tuple[str, str, str]] = []  # current, temporary, final
    for key, new in names.items():
        validate_name(new)
        plate = by_key[key]
        parts = [part.strip() for part in key.split('|')]
        if len(parts) == 3 and parts[0] != main['name']:
            raise PlanRefusal('main_changed', f'{key}: the main timeline is now {main["name"]!r}')
        found = [t for t in state['timelines'] if _custom(t['markers'].get(str(STAMP_FRAME), {})) == plate['stamp']]
        if not found:
            raise PlanRefusal('plate_not_found', f'{key}: no timeline carries the stamp {plate["stamp"]}')
        if len(found) > 1:
            raise PlanRefusal('stamp_ambiguous', f'{key}: more than one timeline carries the stamp {plate["stamp"]}')
        current = found[0]['name']
        if current != new:
            if new in final.values():
                raise PlanRefusal('name_taken', f'Two plates would be named {new}')
            final[current] = new
            moves.append((current, TMP_PREFIX + plate['stamp'][4:20], new))
    taken = {t['name'] for t in state['timelines']} - set(final)
    clash = sorted(set(final.values()) & taken)
    if clash:
        raise PlanRefusal('name_taken', 'A timeline already has the name: ' + ', '.join(clash))
    operations = [{'op': 'timeline.rename', 'timeline': current, 'name': temporary} for current, temporary, _ in moves]
    operations += [{'op': 'timeline.rename', 'timeline': temporary, 'name': new} for _, temporary, new in moves]
    validate_operations(operations)
    return operations
