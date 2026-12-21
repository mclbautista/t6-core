"""What a finished vfxprep apply job leaves in the t6 database (spec #771, #788).

`ResolveAgentJobs.report` calls `record_applied` in the transaction that ends an apply job, only when the job's validation passed. The
apply payload names the Package and the verb. Nothing is recorded for a job that failed or did not validate.

- `mark`: each shot whose marker was written moves from `read` to `marked`.
- `nest`: each plate that was nested gets a `timelines` row (the `t6t_` stamp it carries, already written to its first frame) and a `vfx_plates`
  row (shot, track, name, source clips, resolution, stable key `main timeline | track name | record-in timecode`); its shot becomes `nested`.
  `timelines.resolve_media_id` needs the Project's `resolve-project` Media location (the one whose ref is the Resolve project, else the only
  active one). Without it nothing is recorded and the Package's activity says so (`vfxprep_plates_unrecorded`): link the Resolve project
  and run `vfxprep read`/`nest` again; the registry owns Media locations (ADR 0001), so this module never makes one.
- `rename`: each recorded plate takes its new timeline name.
- `undo`: a deleted plate leaves `vfx_plates` and `timelines`; a shot left with no plate goes back to `marked`; a deleted marker sends
  its shot back to `read`.

`restore` records nothing: it renames and imports whole timelines, so the plates it brings back are the ones already recorded and the ones
it renamed aside are not T6's. Run `vfxprep status` against Resolve after a restore.
"""
from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from t6.projects.registry.sqlite import _audit
from t6.deliverables.vfxprep.plans import STAMP_FRAME, stamp_for
from t6.deliverables.vfxprep.stored import package_profile, package_spec

VERBS = ('vfxprep_mark', 'vfxprep_nest', 'vfxprep_rename', 'vfxprep_undo')


def record_applied(db: Any, payload: Mapping[str, Any], main: str | None, actor: str, now: float) -> None:
    """Record the finished, validated apply job with `payload` (the plan's `main` timeline name is `main`)."""
    verb, package = payload.get('verb'), payload.get('package')
    operations = [op for op in payload.get('operations', ()) if isinstance(op, dict)]
    if verb not in VERBS or not isinstance(package, str) or db.execute('SELECT 1 FROM packages WHERE id = ?', (package,)).fetchone() is None:
        return
    if verb == 'vfxprep_mark':
        _marked(db, package, operations)
    elif verb == 'vfxprep_nest':
        _nested(db, package, payload, operations, main, actor, now)
    elif verb == 'vfxprep_rename':
        for op in operations:  # two phases: in order, the temporary name carries the plate to its final one
            db.execute('UPDATE vfx_plates SET timeline_name = ? WHERE timeline_name = ? AND shot_id IN (SELECT id FROM vfx_shots WHERE package_id = ?)',
                       (op['name'], op['timeline'], package))
    else:
        _undone(db, package, operations)


def _tagged(operations: list[dict[str, Any]], kind: str) -> list[str]:
    """The shot IDs of the thin `{"t6": id}` markers of the operations `kind`."""
    found = []
    for op in operations:
        if op['op'] == kind:
            try:
                parsed = json.loads(str(op['custom_data']))
            except ValueError:
                continue
            if isinstance(parsed, dict) and isinstance(parsed.get('t6'), str):
                found.append(parsed['t6'])
    return found


def _set_state(db: Any, package: str, shots: list[str], state: str, only_from: tuple[str, ...]) -> None:
    for shot in shots:
        db.execute(f"UPDATE vfx_shots SET state = ? WHERE id = ? AND package_id = ? AND state IN ({','.join('?' * len(only_from))})", (state, shot, package, *only_from))


def _marked(db: Any, package: str, operations: list[dict[str, Any]]) -> None:
    _set_state(db, package, _tagged(operations, 'marker.add'), 'marked', ('read',))


def _media(db: Any, project: str, resolve_project: str) -> str | None:
    found = db.execute("SELECT id, ref FROM media_locations WHERE owner_id = ? AND kind = 'resolve-project' AND active = 1 ORDER BY id", (project,)).fetchall()
    exact = [row[0] for row in found if row[1] == resolve_project]
    return exact[0] if exact else found[0][0] if len(found) == 1 else None


def _nested(db: Any, package: str, payload: Mapping[str, Any], operations: list[dict[str, Any]], main: str | None, actor: str, now: float) -> None:
    created = [op for op in operations if op['op'] == 'timeline.create_nested']
    if not created:
        return
    project = db.execute('SELECT project_id FROM deliverables WHERE id = (SELECT deliverable_id FROM packages WHERE id = ?)', (package,)).fetchone()
    media = None if project is None else _media(db, project[0], str(payload.get('resolve_project')))
    if media is None:
        _audit(db, package, 'vfxprep_plates_unrecorded', actor, now, None, {'timelines': ', '.join(str(op['name']) for op in created)},
               summary=f'vfxprep nest: {len(created)} plates made in Resolve but not recorded (no resolve-project Media location for this Project)')
        return
    names = package_profile(package_spec(db, package))['track_names'].values()
    shots = {row[0]: row[1] for row in db.execute("SELECT id, record_in FROM vfx_shots WHERE package_id = ? AND state != 'removed'", (package,))}
    by_stamp = {stamp_for(package, shot, name): (shot, name, record_in) for shot, record_in in shots.items() for name in names}
    recorded: list[str] = []
    for op in created:
        stamp = next((str(m['custom_data']) for m in operations if m['op'] == 'marker.add' and m['timeline'] == op['name'] and m['frame'] == STAMP_FRAME), None)
        found = by_stamp.get(stamp or '')
        if found is None:
            continue
        shot, track_name, record_in = found
        resolution = op['resolution']
        db.execute('INSERT INTO timelines (id, project_id, resolve_media_id, label) VALUES (?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET label = excluded.label',
                   (stamp, project[0], media, op['name']))
        db.execute('INSERT INTO vfx_plates (timeline_id, shot_id, track_name, timeline_name, source_clips, resolution, stable_key) VALUES (?, ?, ?, ?, ?, ?, ?) '
                   'ON CONFLICT(timeline_id) DO UPDATE SET shot_id = excluded.shot_id, track_name = excluded.track_name, timeline_name = excluded.timeline_name, '
                   'source_clips = excluded.source_clips, resolution = excluded.resolution, stable_key = excluded.stable_key',
                   (stamp, shot, track_name, op['name'], json.dumps([c['source'] for c in op['clips']], separators=(',', ':')),
                    f'{resolution["width"]}x{resolution["height"]}', f'{main} | {track_name} | {record_in}'))
        db.execute("UPDATE vfx_shots SET state = 'nested' WHERE id = ?", (shot,))
        recorded.append(str(stamp))
    _audit(db, package, 'vfxprep_plates', actor, now, None, {'plates': ', '.join(recorded)}, summary=f'vfxprep nest: {len(recorded)} plates recorded')


def _undone(db: Any, package: str, operations: list[dict[str, Any]]) -> None:
    for op in operations:
        if op['op'] == 'timeline.delete':
            shot = db.execute('SELECT shot_id FROM vfx_plates WHERE timeline_id = ?', (op['stamp'],)).fetchone()
            db.execute('DELETE FROM vfx_plates WHERE timeline_id = ? AND shot_id IN (SELECT id FROM vfx_shots WHERE package_id = ?)', (op['stamp'], package))
            db.execute('DELETE FROM timelines WHERE id = ? AND NOT EXISTS (SELECT 1 FROM vfx_plates WHERE timeline_id = ?)', (op['stamp'], op['stamp']))
            if shot and not db.execute('SELECT 1 FROM vfx_plates WHERE shot_id = ?', (shot[0],)).fetchone():
                _set_state(db, package, [shot[0]], 'marked', ('nested',))
    _set_state(db, package, _tagged(operations, 'marker.delete'), 'read', ('marked',))
