"""`vfxprep read`: the shot list of one cut and its diff against the previous cut (#787, spec #771).

A main-worker job. The turnover folder is copied through a port, the saved project file is the source of record, and the exported XML and
the latest probe report are cross-checks. Real adapters implement the three source ports; none is written yet. A source that disagrees on a
compared field stops that shot (the shot is not written) and the result names the source, the field and both values. Matching is by shot code,
so a shot found again keeps its `t6f_` and moves to this Package; the previous Package keeps the shots that are gone.
"""
from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from typing import Any, Protocol

from t6.domain.vfxprep_rules import CategoryRule, categorize
from t6.ids import EntityKind, T6Id
from t6.package import gate_refusal
from t6.person import People
from t6.verbs import Done, Outcome, Refused
from t6.vfxprep import VfxprepReads


class SourceError(Exception):
    """A source could not be copied or read."""


@dataclass(frozen=True)
class Graphic:
    shot_code: str
    text: str
    track: str
    record_in: str
    record_out: str


@dataclass(frozen=True)
class CopiedFile:
    path: str
    sha256: str


@dataclass(frozen=True)
class CopiedSources:
    project_file: CopiedFile
    xml: CopiedFile


class TurnoverCopier(Protocol):
    def copy(self, folder: str) -> CopiedSources: ...


class ProjectFileGraphics(Protocol):
    """The source of record: the graphics of the copied project file, in project order."""
    def graphics(self, copy: CopiedFile) -> Sequence[Graphic]: ...

    def frame_rate(self, copy: CopiedFile) -> int:
        """The nominal frame rate of the cut (24 for 23.976); the show profile's frame rate wins when it is set."""
        ...


class XmlGraphics(Protocol):
    def graphics(self, copy: CopiedFile) -> Sequence[Graphic]: ...


class ProbeReport(Protocol):
    def latest(self, package: str) -> Sequence[Graphic] | None:
        """The latest probe report of the Package, or None when there is none."""
        ...


# What each cross-check compares with the project file. The probe report holds no track.
_XML_FIELDS = ('text', 'track', 'record_in', 'record_out')
_PROBE_FIELDS = ('text', 'record_in', 'record_out')


def _frames(timecode: str, rate: int) -> int:
    hours, minutes, seconds, frames = (int(part) for part in timecode.replace(';', ':').split(':'))
    return ((hours * 60 + minutes) * 60 + seconds) * rate + frames


def _disagreements(source: str, fields: Sequence[str], record: dict[str, Graphic], other: Sequence[Graphic]) -> dict[str, dict[str, Any]]:
    """Per shot code: the first disagreement of one cross-check with the project file."""
    found: dict[str, dict[str, Any]] = {}
    by_code = {g.shot_code: g for g in other}
    for code, graphic in record.items():
        theirs = by_code.get(code)
        if theirs is None:
            found[code] = {'shot_code': code, 'source': source, 'field': 'shot_code', 'project_file': code, 'other': None}
            continue
        for field in fields:
            if getattr(graphic, field) != getattr(theirs, field):
                found[code] = {'shot_code': code, 'source': source, 'field': field, 'project_file': getattr(graphic, field), 'other': getattr(theirs, field)}
                break
    for code in by_code.keys() - record.keys():
        found[code] = {'shot_code': code, 'source': source, 'field': 'shot_code', 'project_file': None, 'other': code}
    return found


def read_cut(people: People, package: str, folder: str, *, actor: str, copier: TurnoverCopier, project_file: ProjectFileGraphics,
             xml: XmlGraphics, probe: ProbeReport) -> Outcome:
    """Read the cut of a `vfx_prep` Package into `vfx_shots` and diff it against the previous cut's Package."""
    reads = VfxprepReads(people.registry)
    found = reads.get(package)
    if not found:
        return Refused(rule='package', reason='vfx_prep Package not found')
    if refusal := people.vfxprep_write_refusal(actor, package):
        return refusal
    if refusal := gate_refusal(found['checklist'], 'pipeline'):
        return refusal
    if reads.shots(package):
        return Refused(rule='state', reason='This Package already has its shots read')
    try:
        copied = copier.copy(folder)
        graphics = list(project_file.graphics(copied.project_file))
        xml_graphics = xml.graphics(copied.xml)
        probe_graphics = probe.latest(package)
    except SourceError as error:
        return Refused(rule='source', reason=str(error))
    stopped: dict[str, dict[str, Any]] = {}
    record: dict[str, Graphic] = {}
    for graphic in graphics:
        if graphic.shot_code in record:
            stopped[graphic.shot_code] = {'shot_code': graphic.shot_code, 'source': 'project_file', 'field': 'shot_code', 'project_file': graphic.shot_code, 'other': graphic.shot_code}
        record.setdefault(graphic.shot_code, graphic)
    checks = [('xml', _XML_FIELDS, xml_graphics)] + ([('probe', _PROBE_FIELDS, probe_graphics)] if probe_graphics is not None else [])
    for source, fields, other in checks:
        for code, disagreement in _disagreements(source, fields, record, other).items():
            stopped.setdefault(code, disagreement)
    for code in stopped.keys() - record.keys():
        record.pop(code, None)
    profile = found['spec'].get('profile', {})
    rate = round(float(profile['frame_rate'])) if profile.get('frame_rate') else project_file.frame_rate(copied.project_file)
    rules = [CategoryRule(r['category'], tuple(r['words']), r['priority'], r['colour']) for r in profile.get('category_rules', [])]
    default = CategoryRule(profile.get('default_category', 'VFX'), (), 0, '')
    index = {g.shot_code: i for i, g in enumerate(graphics)}
    ok = {code: g for code, g in record.items() if code not in stopped}
    with people.registry._transaction() as db:
        now = people.registry._clock()
        previous = db.execute("SELECT id FROM packages WHERE kind = 'vfx_prep' AND deliverable_id = ? AND rowid < (SELECT rowid FROM packages WHERE id = ?) "
                              "ORDER BY rowid DESC LIMIT 1", (found['deliverable_id'], package)).fetchone()
        old = {row[1]: row for row in db.execute('SELECT id, shot_code, task, record_in, record_out FROM vfx_shots WHERE package_id = ?', (previous[0],)).fetchall()} if previous else {}
        diff: dict[str, list[Any]] = {k: [] for k in ('added', 'removed', 'moved', 'retimed', 'text_changed')}
        ids: dict[str, str] = {}
        for code, graphic in ok.items():
            category = categorize(graphic.text, rules, default).category
            start = _frames(graphic.record_in, rate)
            row = old.get(code)
            if row:
                ids[code] = row[0]
                length, old_length = _frames(graphic.record_out, rate) - start, _frames(row[4], rate) - _frames(row[3], rate)
                if length != old_length:
                    diff['retimed'].append(code)
                elif graphic.record_in != row[3]:
                    diff['moved'].append(code)
                if graphic.text != row[2]:
                    diff['text_changed'].append(code)
                db.execute('UPDATE vfx_shots SET package_id = ?, category = ?, task = ?, record_in = ?, record_out = ?, marker_frame = ?, graphic_index = ?, state = ? WHERE id = ?',
                           (package, category, graphic.text, graphic.record_in, graphic.record_out, start, index[code], 'read', row[0]))
            else:
                ids[code] = str(T6Id.mint(EntityKind.VFX_SHOT))
                diff['added'].append(code)
                db.execute('INSERT INTO vfx_shots (id, package_id, shot_code, category, task, record_in, record_out, marker_frame, graphic_index, state) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                           (ids[code], package, code, category, graphic.text, graphic.record_in, graphic.record_out, start, index[code], 'read'))
                db.execute('INSERT INTO vfx_shot_codes (shot_id, shot_code, at, actor) VALUES (?, ?, ?, ?)', (ids[code], code, now, actor))
        diff['removed'] = sorted(code for code in old if code not in ok and code not in stopped)
        result = {'package': package, 'previous': previous[0] if previous else None, 'shots': ids, 'stopped': list(stopped.values()), 'diff': diff,
                  'copied': {'project_file': asdict(copied.project_file), 'xml': asdict(copied.xml)}, 'probe': probe_graphics is not None}
        summary = (f'Read {len(ids)} shots, {len(stopped)} stopped; added {len(diff["added"])}, removed {len(diff["removed"])}, moved {len(diff["moved"])}, '
                   f'retimed {len(diff["retimed"])}, text changed {len(diff["text_changed"])}; project file {copied.project_file.path} sha256 {copied.project_file.sha256}, '
                   f'xml {copied.xml.path} sha256 {copied.xml.sha256}')
        cursor = db.execute('INSERT INTO audit (project_id, action, actor, at, before, after) VALUES (?, ?, ?, ?, ?, ?)', (package, 'vfxprep_read', actor, now, json.dumps(None), json.dumps(result)))
        db.execute('INSERT INTO activity (project_id, subject_id, at, actor, action, summary, audit_id) VALUES (?, ?, ?, ?, ?, ?, ?)',
                   (found['project_id'], package, now, actor, 'vfxprep_read', summary, cursor.lastrowid))
    return Done(result=result)
