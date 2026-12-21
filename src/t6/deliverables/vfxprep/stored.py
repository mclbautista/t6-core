"""The shots `vfxprep read` stored, as the plans of `mark` and `nest` take them (spec #771, #788).

`mark` and `nest` take no shot list from the caller: the shots are the `vfx_shots` rows of the Package (`read` wrote them), without the
removed ones, in record order. A shot stopped by `read` was never written, so it is never here. Only a real `t6f_` ID of the Package
is marked. A plate is a video track of the show profile (`track_names`, default PL01 on V1 and EL01 on V2) holding clips under the
shot's marker range in the main timeline of the state a finished `resolve.plan` job reported; its source range is the part of each clip
inside the range, from the clip's left offset, and its resolution is the source's (the plan reads it from the media pool).
"""
from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from t6.ids import EntityKind, T6Id
from t6.deliverables.vfxprep.plans import Clip, Plate, PlanRefusal, Shot, stamp_for
from t6.deliverables.vfxprep.premiere import PremiereError, timecode_frames
from t6.deliverables.vfxprep.rules.profile import DEFAULT_CATEGORY_RULES, DEFAULT_FRAME_RATE, DEFAULT_GRAPHICS_TRACK, DEFAULT_TRACK_NAMES


KIND = 'vfx_prep'


def vfx_prep_package(db: Any, package: object, columns: str) -> tuple[Any, ...] | None:
    """`columns` (a literal list of `packages` columns) of the Package `package`, None unless it exists and is a `vfx_prep` Package."""
    row = db.execute(f'SELECT {columns} FROM packages WHERE id = ? AND kind = ?', (package, KIND)).fetchone()
    return None if row is None else tuple(row)


def package_profile(spec: Mapping[str, Any]) -> dict[str, Any]:
    """The show profile snapshot of a Package spec, with the studio default for a missing field."""
    snapshot = spec.get('show_profile') or {}
    return {'graphics_track': snapshot.get('graphics_track') or DEFAULT_GRAPHICS_TRACK, 'track_names': snapshot.get('track_names') or dict(DEFAULT_TRACK_NAMES),
            'frame_rate': snapshot.get('frame_rate') or DEFAULT_FRAME_RATE,
            'category_rules': snapshot.get('category_rules') or DEFAULT_CATEGORY_RULES}


def package_spec(db: Any, package: str) -> dict[str, Any]:
    row = db.execute('SELECT spec FROM packages WHERE id = ?', (package,)).fetchone()
    spec = json.loads(row[0]) if row else {}
    return spec if isinstance(spec, dict) else {}


def _plates(main: Mapping[str, Any], package: str, shot_id: str, first: int, end: int, track_names: Mapping[str, str]) -> tuple[Plate, ...]:
    plates = []
    for track, name in sorted(track_names.items(), key=lambda pair: int(pair[0][1:])):
        index = int(track[1:])
        items = sorted((i for i in main.get('tracks', {}).get(str(index), []) if i['start'] < end and first < i['end']), key=lambda i: i['start'])
        if items:
            clips = tuple(Clip(i['name'], i['left_offset'] + max(0, first - i['start']), i['left_offset'] + min(i['end'], end) - i['start']) for i in items)
            plates.append(Plate(name, stamp_for(package, shot_id, name), clips, None, index))
    return tuple(plates)


def stored_shots(db: Any, package: str, state: Mapping[str, Any], *, plates: bool) -> list[Shot]:
    """The Package's stored shots as `Shot`s; with `plates`, each with its plates read from the reported `state`. Raises PlanRefusal
    (`no_shots`, `bad_shot_id`, `shot_incomplete`, `no_clips`)."""
    spec = package_spec(db, package)
    profile = package_profile(spec)
    sequence = (spec.get('read') or {}).get('sequence')
    rows = db.execute("SELECT id, code, task, record_in, record_out, marker_frame, graphic_index FROM vfx_shots WHERE package_id = ? AND state != 'removed' "
                      'ORDER BY marker_frame, code', (package,)).fetchall()
    if not rows or not sequence:
        raise PlanRefusal('no_shots', 'No shots are stored for this Package; run `vfxprep read` first')
    main = next((t for t in state.get('timelines', []) if t.get('name') == state.get('main')), None) if plates else None
    if plates and main is None:
        raise PlanRefusal('no_main_timeline', 'The reported state has no main timeline')
    shots = []
    for shot_id, code, task, record_in, record_out, marker_frame, index in rows:
        try:
            T6Id.parse(shot_id, EntityKind.VFX_SHOT)
        except ValueError as error:
            raise PlanRefusal('bad_shot_id', f'{code}: {shot_id!r} is not a t6f_ shot ID') from error
        if record_in is None or record_out is None or marker_frame is None or index is None:
            raise PlanRefusal('shot_incomplete', f'{code}: the stored shot has no record range; run `vfxprep read` again')
        built: tuple[Plate, ...] = ()
        if main is not None:
            try:
                length = timecode_frames(record_out, float(profile['frame_rate'])) - timecode_frames(record_in, float(profile['frame_rate']))
            except PremiereError as error:
                raise PlanRefusal('bad_timecode', f'{code}: {error}') from error
            built = _plates(main, package, shot_id, marker_frame, marker_frame + length, profile['track_names'])
            if not built:
                raise PlanRefusal('no_clips', f'{code}: no clips on {", ".join(sorted(profile["track_names"]))} under its marker range')
        shots.append(Shot(shot_id, code, task, record_in, marker_frame, str(sequence), index, str(profile['graphics_track']), plates=built))
    return shots
