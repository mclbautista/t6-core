"""vfxprep `undo` and `restore` plans (spec #771, #790). Pure: no I/O, no Resolve.

`undo` is the scoped reverse of ONE finished apply job. It removes only what that job wrote and T6 can still prove is its own:
a marker whose customData is the job's T6 tag (thin `{"t6": ...}` or a `t6t_` stamp), a timeline whose frame-0 marker is the job's stamp,
a start timecode still at the value the job set. Anything else (a user marker, a user timeline, a value someone changed since) is left
alone and named in `skipped`. It never deletes by name alone.

`restore` never deletes. It renames the current timelines aside (`t6aside-<job>-<name>`), imports the backed-up timelines
(the `.drt` of the job's restore point) and says what the state must look like afterwards (`expect`), which `validate_state` checks.

Agent operations beyond the fixed vocabulary of resolve-automation (`marker.add`, `timeline.set_start_timecode`, `timeline.rename`,
`timeline.create_nested`) that these plans need, and that the agent does not have yet (reported on #790):

    {"op": "marker.delete", "timeline": name, "frame": int, "custom_data": str}
        Delete the marker at offset `frame` only if its customData equals `custom_data`; refuse otherwise.
    {"op": "timeline.delete", "timeline": name, "stamp": "t6t_...", "place": {"track": int, "record_frame": int} | null}
        Refuse unless the timeline's frame-0 marker customData equals `stamp`. If `place` is set, first remove the main-timeline item named
        `timeline` at that track and record frame; then delete the timeline. Never the main timeline.
    {"op": "timeline.import", "file": path of the .drt, "names": [str], "main": name,
     "expect": [{"name": str, "start_timecode": str, "markers": [offset, ...]}]}
        Import the timelines `names` from the .drt (the names must be free), make `main` the main timeline again; refuse if an imported
        timeline's start timecode or marker offsets differ from `expect`.
"""
from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

from t6.vfxprep_plans import Operation, PlanRefusal, validate_operations
from t6.vfxprep_rules import slug

ASIDE = 't6aside-'
STAMP_FRAME = 0
_STATE = Mapping[str, Any]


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


def _find(state: _STATE, name: str) -> Mapping[str, Any] | None:
    return next((t for t in state.get('timelines', []) if t.get('name') == name), None)


def _stamp_of(timeline: Mapping[str, Any]) -> str:
    return str((timeline.get('markers', {}).get(str(STAMP_FRAME)) or {}).get('customData') or '')


def undo_operations(state: _STATE, applied: Sequence[Mapping[str, Any]], before: _STATE) -> tuple[list[Operation], list[str]]:
    """Operations that reverse `applied` (an apply job's operations) against the current `state`; `before` is the state that job's plan
    read. Returns `(operations, skipped)`; the operations are in reverse order. Raises PlanRefusal `undo_name_taken` when a rename cannot go back."""
    created = {str(op['name']) for op in applied if op['op'] == 'timeline.create_nested'}
    stamps = {str(op['timeline']): str(op['custom_data']) for op in applied
              if op['op'] == 'marker.add' and op['timeline'] in created and op['frame'] == STAMP_FRAME and str(op['custom_data']).startswith('t6t_')}
    names = {str(t['name']): t for t in state.get('timelines', [])}  # follows renames as they are reversed
    main = str(state.get('main', ''))
    operations: list[Operation] = []
    skipped: list[str] = []
    for op in reversed(applied):
        kind = op['op']
        if kind == 'marker.add':
            if op['timeline'] in created:
                continue  # leaves with its timeline
            tag, timeline = str(op['custom_data']), names.get(str(op['timeline']))
            held = None if timeline is None else timeline.get('markers', {}).get(str(op['frame']))
            if not is_t6_tag(tag):
                skipped.append(f'{op["name"]}: its tag is not a T6 tag, so it is not deleted')
            elif held is None or str(held.get('customData') or '') != tag:
                skipped.append(f'{op["name"]}: no marker with its T6 tag at frame {op["frame"]} on {op["timeline"]}')
            else:
                operations.append({'op': 'marker.delete', 'timeline': op['timeline'], 'frame': op['frame'], 'custom_data': tag})
        elif kind == 'timeline.create_nested':
            name, stamp = str(op['name']), stamps.get(str(op['name']), '')
            timeline = names.get(name)
            if not stamp or timeline is None or _stamp_of(timeline) != stamp or name == main:
                skipped.append(f'{name}: no timeline of that name carries this plate\'s stamp, so it is not deleted')
                continue
            place = op['place']
            placed = [i for i in names.get(main, {}).get('tracks', {}).get(str(place['track']), []) if i['name'] == name and i['start'] == place['record_frame']]
            operations.append({'op': 'timeline.delete', 'timeline': name, 'stamp': stamp,
                               'place': {'track': place['track'], 'record_frame': place['record_frame']} if placed else None})
            del names[name]
        elif kind == 'timeline.set_start_timecode':
            name = str(op['timeline'])
            timeline, earlier = names.get(name), _find(before, name)
            if name in created:
                continue
            if timeline is None or earlier is None:
                skipped.append(f'{name}: the timeline or its earlier start timecode is not known')
            elif timeline['start_timecode'] != op['timecode']:
                skipped.append(f'{name}: start timecode is {timeline["start_timecode"]} now, not the one this job set; left alone')
            elif earlier['start_timecode'] != op['timecode']:
                operations.append({'op': 'timeline.set_start_timecode', 'timeline': name, 'timecode': earlier['start_timecode']})
        elif kind == 'timeline.rename':
            source, target = str(op['name']), str(op['timeline'])
            timeline = names.get(source)
            if timeline is None or not _stamp_of(timeline).startswith('t6t_'):
                skipped.append(f'{source}: no T6 plate has this name now, so {target} is not restored')
            elif target in names:
                raise PlanRefusal('undo_name_taken', f'Cannot rename {source} back to {target}: a timeline of that name exists')
            else:
                operations.append({'op': 'timeline.rename', 'timeline': source, 'name': target})
                names[target] = names.pop(source)
    validate_operations(operations)
    return operations, skipped


def restore_operations(state: _STATE, before: _STATE, restore_point: Mapping[str, Any], job: int) -> list[Operation]:
    """Rename aside every current timeline that the backup also holds, then import the backed-up timelines. `before` is the state the
    job's plan read, which is what the restore point holds. Timelines T6 does not know are untouched; nothing is deleted."""
    drt = restore_point.get('drt')
    if not isinstance(drt, str) or not drt.strip():
        raise PlanRefusal('no_restore_point', 'The job has no .drt in its restore point')
    backed = [t for t in before.get('timelines', [])]
    if not backed:
        raise PlanRefusal('nothing_to_restore', 'The state the backup was taken from has no timelines')
    current = {str(t['name']) for t in state.get('timelines', [])}
    operations: list[Operation] = []
    taken = set(current)
    for timeline in backed:
        name = str(timeline['name'])
        if name not in current:
            continue
        aside = f'{ASIDE}{job}-{slug(name, 60) or "timeline"}'
        if aside in taken:
            raise PlanRefusal('name_taken', f'A timeline already has the name {aside}')
        taken.add(aside)
        operations.append({'op': 'timeline.rename', 'timeline': name, 'name': aside})
    operations.append({'op': 'timeline.import', 'file': drt, 'names': [str(t['name']) for t in backed], 'main': str(before.get('main', '')),
                       'expect': [{'name': str(t['name']), 'start_timecode': str(t['start_timecode']), 'markers': sorted(int(k) for k in t.get('markers', {}))} for t in backed]})
    validate_operations(operations)
    return operations
