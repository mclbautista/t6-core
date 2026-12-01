"""`vfxprep read` (#787, spec #771): the graphics of the saved Premiere project become the shot list, cross-checked and diffed against the last cut.

Preview, then confirm (ADR 0005), behind the `vfxprep_write` grant (`no_grant`). It runs in the main worker, not on a Resolve agent: it reads
files in the Package's turnover folder (`turnover`) and writes `vfx_shots`. The mise gate does not apply: this is the step that makes the
`mise` items true.

1. The preview reads the project file (`*.prproj`) and the XML export from the turnover folder, cross-checks them (and the latest
   `premiere.probe` report of that folder, when there is one) and shows the shots, the stopped graphics and the cut diff. Nothing is written.
2. The confirm copies both files to `<turnover>/read/<UTC time>/` (the copy of the project file is the source of record), reads the copy,
   writes `vfx_shots` and logs the diff on the Package.

A source that disagrees with the project file stops that shot (`stopped`: its place on the track, its code when it has one, the source and the
difference); the shot is neither written nor counted as removed. A difference in the sequence itself (frame rate, name, start timecode,
number of graphics) stops every shot. A shot code found in the previous cut's Package keeps its `t6f_` ID: the row moves to this Package
(the ID is one primary key), and the previous cut's rows are kept in `spec.read.baseline` so the diff can be made again. Plates stay with their
shot. The diff lists `added`, `removed`, `moved` (record start changed), `retimed` (length changed) and `text_changed`.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from fractions import Fraction
from pathlib import Path
from typing import Any

from t6 import verbflow
from t6.ids import EntityKind, T6Id
from t6.person import People
from t6.preview import PreviewTokens
from t6.registry.sqlite import SqliteProjectRegistry, _audit
from t6.resolve.agent_jobs import PROBE, ResolveAgentJobs, _done
from t6.verbs import Outcome, Refused
from t6.vfxprep_premiere import (PROJECT_FILE, Difference, PremiereError, Sequence, compare, frames_timecode, project_sequences, read_project_file, read_xml,
                                 timecode_frames)

KIND = 'vfx_prep'
READ_STATES = ('prepared',)
SHOT_COLUMNS = ('id', 'code', 'category', 'task', 'record_in', 'record_out', 'marker_frame', 'graphic_index', 'state')
FILE_NAME = re.compile(r'[^/\\\x00][^/\\\x00]*')


@dataclass(frozen=True)
class Source:
    name: str
    data: bytes

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.data).hexdigest()


def _category(task: str | None, rules: list[list[str]]) -> str | None:
    if not task:
        return None
    lowered = task.lower()
    for category, _colour, pattern in rules:
        if re.search(pattern, lowered):
            return category
    return 'Other'


def _seconds(tc: str, fps: float) -> Fraction:
    return Fraction(timecode_frames(tc, fps), round(fps))


def _find(turnover: Path, given: str | None, pattern: str, what: str, skip: str = '') -> Path:
    if given is not None:
        if not FILE_NAME.fullmatch(given) or given in ('.', '..'):
            raise PremiereError(f'{what}: {given!r} must be a file name inside the turnover folder')
        path = turnover / given
        if not path.is_file():
            raise PremiereError(f'{what}: {given} is not in {turnover}')
        return path
    found = sorted(path for path in turnover.glob(pattern) if path.is_file() and not (skip and path.name.startswith(skip)))
    if len(found) != 1:
        raise PremiereError(f'{what}: {len(found)} files match {pattern} in {turnover}' + (f' ({", ".join(p.name for p in found)})' if found else '') + '; name one')
    return found[0]


class VfxprepRead:
    def __init__(self, registry: SqliteProjectRegistry, tokens: PreviewTokens, people: People, jobs: ResolveAgentJobs | None = None) -> None:
        self.registry, self.tokens, self.people = registry, tokens, people
        self.jobs = jobs or ResolveAgentJobs(registry)

    def read(self, values: dict[str, Any], *, actor: str, idempotency_key: str | None = None, confirm: str | None = None) -> Outcome:
        """`values`: `package`, `turnover` (absolute folder), and optionally `project_file`, `xml` (file names in it) and `sequence`."""
        package, turnover = values.get('package'), values.get('turnover')
        if not isinstance(package, str) or not package.strip() or not isinstance(turnover, str) or not Path(turnover).is_absolute():
            return Refused(rule='input', reason='A package and an absolute turnover folder are required')
        for name in ('project_file', 'xml', 'sequence'):
            if values.get(name) is not None and (not isinstance(values[name], str) or not values[name].strip()):
                return Refused(rule='input', reason=f'{name} must be a name')
        request = verbflow.begin(self.tokens, 'vfxprep read', actor, values, idempotency_key, confirm)
        if isinstance(request, Refused):
            return request
        refusal = self.people.vfxprep_write_refusal(actor, package)
        if refusal:
            return refusal
        with self.registry._transaction() as db:
            settled = verbflow.settle(db, self.tokens, request, replay_spent=True)
            if settled:
                return settled
            row = db.execute('SELECT kind, state, spec, deliverable_id FROM packages WHERE id = ?', (package,)).fetchone()
            if row is None or row[0] != KIND:
                return Refused(rule='package', reason='No vfx_prep Package with that ID')
            if row[1] not in READ_STATES:
                return Refused(rule='state', reason=f'The Package is {row[1]}; only a prepared Package is read')
            spec = json.loads(row[2])
            folder = Path(turnover)
            if not folder.is_dir():
                return Refused(rule='source', reason=f'{turnover} is not a folder')
            try:
                sources = {'project_file': self._load(_find(folder, values.get('project_file'), '*.prproj', 'project file')),
                           'xml': self._load(_find(folder, values.get('xml'), '*.xml', 'XML', skip='premiere-probe-'))}
                profile = spec.get('show_profile')
                if not isinstance(profile, dict):
                    return Refused(rule='profile', reason='The Package has no show profile snapshot')
                probe = self._probe(db, turnover)
                analysis = self._analyse(db, package, row[3], spec, profile, sources, probe, values.get('sequence'))
            except (PremiereError, OSError) as error:
                return Refused(rule='source', reason=str(error))
            plan = {'package_id': package, 'sources': {key: {'name': source.name, 'sha256': source.sha256} for key, source in sources.items()},
                    'probe': None if probe is None else {key: probe[key] for key in ('job_id', 'host', 'premiere_version')},
                    'sequence': analysis['sequence'], 'against': analysis['against'], 'previous_package': analysis['previous_package'],
                    'shots': analysis['shots'], 'stopped': analysis['stopped'], 'diff': analysis['diff']}
            if request.nonce is None:
                return verbflow.issue(self.tokens, request, plan)[0]
            try:
                copies = self._copy(folder, sources)
            except OSError as error:
                return Refused(rule='copy', reason=f'The files could not be copied: {error}')
            self._write(db, package, actor, spec, analysis, copies, probe)
            return verbflow.finish(db, request, {**plan, 'copies': copies})

    # -- sources ---------------------------------------------------------------------------------------------------------

    @staticmethod
    def _load(path: Path) -> Source:
        return Source(path.name, path.read_bytes())

    def _probe(self, db: Any, turnover: str) -> dict[str, Any] | None:
        for job in reversed(self.jobs.queue.find(PROBE, states=('done',), payload={'turnover': turnover}, db=db)):
            result = _done(job)
            if result is not None:
                return result
        return None

    def _copy(self, folder: Path, sources: dict[str, Source]) -> dict[str, dict[str, str]]:
        stamp = datetime.fromtimestamp(self.registry._clock(), timezone.utc).strftime('%Y%m%dT%H%M%SZ')
        target, number = folder / 'read' / stamp, 1
        while target.exists():  # two reads in one second keep their own copies
            number += 1
            target = folder / 'read' / f'{stamp}-{number}'
        target.mkdir(parents=True)
        copies = {}
        for key, source in sources.items():
            path = target / source.name
            with path.open('xb') as handle:
                handle.write(source.data)
            if hashlib.sha256(path.read_bytes()).hexdigest() != source.sha256:
                raise OSError(f'{path} does not match the original')
            copies[key] = {'path': str(path), 'sha256': source.sha256}
        return copies

    # -- analysis --------------------------------------------------------------------------------------------------------

    def _analyse(self, db: Any, package: str, deliverable: str, spec: dict[str, Any], profile: dict[str, Any], sources: dict[str, Source],
                 probe: dict[str, Any] | None, wanted: str | None) -> dict[str, Any]:
        track, fps = str(profile['graphics_track']), float(profile['frame_rate'])
        names = project_sequences(sources['project_file'].data)
        if wanted is None and len(names) != 1 and probe is not None:
            named = ((probe.get('structure') or {}).get('sequence') or {}).get('name')
            wanted = named if named in names else None
        source = read_project_file(sources['project_file'].data, track, wanted)
        xml = read_xml(sources['xml'].data, track)
        differences = compare(fps, source, xml, probe, track)
        pattern = re.compile(str(profile['shot_code_pattern']))
        base = timecode_frames(source.start_tc, source.fps)
        codes: dict[str, list[int]] = {}
        built: list[dict[str, Any]] = []
        for graphic in source.graphics:
            lines = [line.strip() for line in graphic.text.split('\n')]
            code = lines[0] if lines else ''
            task = ' '.join(line for line in lines[1:] if line) or None
            built.append({'index': graphic.index, 'code': code, 'task': task, 'category': _category(task, profile['category_rules']),
                          'record_in': frames_timecode(base + graphic.start, source.fps), 'record_out': frames_timecode(base + graphic.end, source.fps),
                          'marker_frame': base + graphic.start, 'diffs': [d for d in differences if d.index in (None, graphic.index)]})
            if not pattern.fullmatch(code):
                built[-1]['diffs'].append(Difference(graphic.index, PROJECT_FILE, f'text does not start with a shot code ({pattern.pattern}): {code!r}'))
            else:
                codes.setdefault(code, []).append(graphic.index)
        for code, places in codes.items():
            if len(places) > 1:
                for item in built:
                    if item['code'] == code:
                        item['diffs'].append(Difference(item['index'], PROJECT_FILE, f'shot code {code} is on graphics #{", #".join(map(str, places))}'))
        ready = [item for item in built if not item['diffs']]
        stopped = [{'index': item['index'], 'code': item['code'] or None, 'source': d.source, 'difference': d.difference} for item in built for d in item['diffs']]
        stopped_codes = {item['code'] for item in built if item['diffs'] and item['code']}
        mine = self._rows(db, 'package_id = ?', (package,), fps)
        previous_id, previous = self._previous(db, package, deliverable, spec)
        baseline = (spec.get('read') or {}).get('baseline')
        if baseline is not None:
            reference, against = baseline, 'previous_package'
        elif previous:
            reference, against = previous, 'previous_package'
        elif mine:
            reference, against = [r for r in mine if r['state'] != 'removed'], 'earlier_read'
        else:
            reference, against = [], None
        diff = self._diff(reference, ready, stopped_codes, fps) if against else None
        shots = []
        existing = {r['code']: r for r in mine}
        carried = {r['code']: r for r in previous}
        for item in ready:
            if item['code'] in existing:
                row = existing[item['code']]
                same = all(row[k] == item[k] for k in ('task', 'category', 'record_in', 'record_out', 'marker_frame'))
                action = 'unchanged' if same and row['graphic_index'] == item['index'] and row['state'] != 'removed' else 'updated'
                shots.append({'code': item['code'], 'id': row['id'], 'action': action})
            elif item['code'] in carried:
                shots.append({'code': item['code'], 'id': carried[item['code']]['id'], 'action': 'carried'})
            else:
                shots.append({'code': item['code'], 'id': None, 'action': 'created'})
        gone = [r['code'] for r in mine if r['code'] not in {i['code'] for i in ready} and r['code'] not in stopped_codes and r['state'] != 'removed']
        return {'sequence': {'name': source.name, 'fps': source.fps, 'start_timecode': source.start_tc, 'graphics': len(source.graphics)},
                'against': against, 'previous_package': previous_id, 'shots': shots, 'stopped': stopped, 'diff': diff, 'ready': ready, 'existing': existing,
                'carried': carried, 'gone': gone, 'baseline': None if baseline is not None or not previous else previous, 'fps': fps}

    def _rows(self, db: Any, where: str, args: tuple[Any, ...], fps: float) -> list[dict[str, Any]]:
        return [{**dict(zip(SHOT_COLUMNS, row)), 'fps': fps} for row in db.execute(
            f'SELECT {", ".join(SHOT_COLUMNS)} FROM vfx_shots WHERE {where} ORDER BY record_in, code', args)]

    def _previous(self, db: Any, package: str, deliverable: str, spec: dict[str, Any]) -> tuple[str | None, list[dict[str, Any]]]:
        recorded = (spec.get('read') or {}).get('previous_package')
        found = recorded and db.execute('SELECT id, spec FROM packages WHERE id = ?', (recorded,)).fetchone()
        if not found:
            found = db.execute(
                'SELECT p.id, p.spec FROM packages p JOIN deliverables d ON d.id = p.deliverable_id '
                'WHERE p.kind = ? AND p.id != ? AND d.project_id = (SELECT project_id FROM deliverables WHERE id = ?) '
                'AND p.rowid < (SELECT rowid FROM packages WHERE id = ?) AND EXISTS (SELECT 1 FROM vfx_shots s WHERE s.package_id = p.id) '
                'ORDER BY p.rowid DESC LIMIT 1', (KIND, package, deliverable, package)).fetchone()
        if not found:
            return None, []
        fps = float(((json.loads(found[1]).get('show_profile')) or {}).get('frame_rate') or 0) or 24.0
        return str(found[0]), [r for r in self._rows(db, 'package_id = ?', (found[0],), fps) if r['state'] != 'removed']

    @staticmethod
    def _diff(reference: list[dict[str, Any]], ready: list[dict[str, Any]], stopped: set[str], fps: float) -> dict[str, Any]:
        old = {r['code']: r for r in reference}
        new = {item['code']: item for item in ready}
        out: dict[str, Any] = {'added': [], 'removed': [], 'moved': [], 'retimed': [], 'text_changed': [], 'unchanged': 0}
        for code, item in new.items():
            if code not in old:
                out['added'].append({'code': code, 'record_in': item['record_in'], 'record_out': item['record_out'], 'task': item['task']})
                continue
            before = old[code]
            start_before, start_after = _seconds(before['record_in'], before['fps']), _seconds(item['record_in'], fps)
            length_before = _seconds(before['record_out'], before['fps']) - start_before
            length_after = _seconds(item['record_out'], fps) - start_after
            changed = False
            if start_before != start_after:
                out['moved'].append({'code': code, 'from': before['record_in'], 'to': item['record_in']})
                changed = True
            if length_before != length_after:
                out['retimed'].append({'code': code, 'from': f'{float(length_before):g}s', 'to': f'{float(length_after):g}s'})
                changed = True
            if (before['task'] or '') != (item['task'] or ''):
                out['text_changed'].append({'code': code, 'from': before['task'], 'to': item['task']})
                changed = True
            out['unchanged'] += not changed
        for code, before in old.items():
            if code not in new and code not in stopped:
                out['removed'].append({'code': code, 'record_in': before['record_in'], 'task': before['task']})
        return out

    # -- write -----------------------------------------------------------------------------------------------------------

    def _write(self, db: Any, package: str, actor: str, spec: dict[str, Any], analysis: dict[str, Any], copies: dict[str, Any], probe: dict[str, Any] | None) -> None:
        now = self.registry._clock()
        carried_from = analysis['previous_package']
        moved_out = []
        for item, shot in zip(analysis['ready'], analysis['shots']):
            fields = (item['category'], item['task'], item['record_in'], item['record_out'], item['marker_frame'], item['index'])
            if shot['action'] == 'created':
                shot['id'] = str(T6Id.mint(EntityKind.VFX_SHOT))
                db.execute('INSERT INTO vfx_shots (id, package_id, code, category, task, record_in, record_out, marker_frame, graphic_index, state) '
                           "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'read')", (shot['id'], package, item['code'], *fields))
            elif shot['action'] == 'carried':
                db.execute("UPDATE vfx_shots SET package_id = ?, category = ?, task = ?, record_in = ?, record_out = ?, marker_frame = ?, graphic_index = ?, state = 'read' "
                           'WHERE id = ?', (package, *fields, shot['id']))
                moved_out.append(item['code'])
            elif shot['action'] == 'updated':
                row = analysis['existing'][item['code']]
                again = row['state'] == 'removed' or any(row[k] != item[k] for k in ('task', 'record_in', 'record_out', 'marker_frame'))
                db.execute('UPDATE vfx_shots SET category = ?, task = ?, record_in = ?, record_out = ?, marker_frame = ?, graphic_index = ?, state = ? WHERE id = ?',
                           (*fields, 'read' if again else row['state'], shot['id']))
        for code in analysis['gone']:
            db.execute("UPDATE vfx_shots SET state = 'removed' WHERE package_id = ? AND code = ?", (package, code))
        record = dict(spec.get('read') or {})
        record.update({'at': now, 'sequence': analysis['sequence']['name'], 'copies': copies, 'probe_job': None if probe is None else probe['job_id'],
                       'previous_package': carried_from if carried_from else record.get('previous_package')})
        if analysis['baseline'] is not None:
            record['baseline'] = [{k: r[k] for k in ('id', 'code', 'task', 'record_in', 'record_out', 'fps')} for r in analysis['baseline']]
        db.execute('UPDATE packages SET spec = ? WHERE id = ?', (json.dumps({**spec, 'read': record}), package))
        diff = analysis['diff'] or {}
        counts = ', '.join(f'{len(diff.get(k, ()))} {k.replace("_", " ")}' for k in ('added', 'removed', 'moved', 'retimed', 'text_changed')) if diff else 'no earlier cut'
        _audit(db, package, 'vfxprep_read', actor, now, None, {'shots': [{'code': s['code'], 'id': s['id'], 'action': s['action']} for s in analysis['shots']],
                                                               'stopped': analysis['stopped'], 'diff': analysis['diff'], 'against': analysis['against'], 'copies': copies},
               summary=f'vfxprep read: {len(analysis["shots"])} shots, {len(analysis["stopped"])} stopped; {counts}')
        if moved_out and carried_from:
            _audit(db, carried_from, 'vfxprep_read_carried', actor, now, None, {'to': package, 'codes': moved_out},
                   summary=f'{len(moved_out)} shots keep their t6f_ in the next cut {package}')
