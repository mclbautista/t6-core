"""Premiere readers for `vfxprep read`: the saved project file, the exported XML and the live probe, and their cross-check (#787, spec #771).

Pure: bytes in, plain data out. No files, no Resolve, no Premiere. The graphics that mark VFX shots sit on one video track of one sequence
(the show profile's `graphics_track`, default V3). Each source gives the same facts about them: the sequence name, frame rate and start
timecode, and per graphic its place on the track (1-based, in record order: the `clip #n` of the marker note), its start and end frame
(from the sequence start, end exclusive) and its text. The first text line is the shot code; the rest is the task.

Sources, in order of trust (the project file is the source of record):

- The saved project file (`.prproj`, gzip or plain XML), read through the subset of elements below. A file that does not fit raises
  `PremiereError`; nothing is guessed. The subset: `Sequence/Name`, `Sequence/TicksPerFrame` (254016000000 ticks per second divided by the
  frame rate), optional `Sequence/StartTimecode` (non-drop `HH:MM:SS:FF`, default `00:00:00:00`) and `Sequence/VideoTrack[@Index]/Clip`
  with `@Start`, `@End` (ticks from the sequence start) and `Text`.
- The XML export (Final Cut Pro XML, `xmeml`): `sequence/name`, `rate/timebase` and `ntsc`, `timecode/string`, and the clip items of
  `media/video/track` number n. A graphic's text is its `parameter` named `Text` or `Source Text`; without one, its `name` stands for the
  first text line.
- The probe report of the live Premiere (`structure` of a `premiere.probe` job): the sequence name, and the clips of the video track
  (`kind` `video`, 0-based `index`): their count and, where a clip gives integer `start` and `end`, those frames.

`compare` returns the differences of the cross-check, each naming the source and what differs.
"""
from __future__ import annotations

import gzip
import io
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import Any

TICKS_PER_SECOND = 254016000000
MAX_BYTES = 256 * 1024 * 1024
_TC = re.compile(r'(\d\d):(\d\d):(\d\d)([:;])(\d\d)')
_TRACK = re.compile(r'V(\d+)')
PROJECT_FILE, XML, PROBE = 'project file', 'XML', 'probe'
TEXT_PARAMETERS = ('text', 'source text')


class PremiereError(ValueError):
    """A source does not fit what it should be, so nothing is read from it."""


@dataclass(frozen=True)
class Graphic:
    index: int
    start: int
    end: int
    text: str


@dataclass(frozen=True)
class Sequence:
    name: str
    fps: float
    start_tc: str
    graphics: tuple[Graphic, ...]


@dataclass(frozen=True)
class Difference:
    """One disagreement: `index` is the graphic's place on the track, None for the whole sequence."""
    index: int | None
    source: str
    difference: str


# -- timecode ----------------------------------------------------------------------------------------------------------------


def timecode_frames(text: str, fps: float) -> int:
    match = _TC.fullmatch(text.strip())
    if not match:
        raise PremiereError(f'{text!r} is not a timecode HH:MM:SS:FF')
    if match.group(4) == ';':
        raise PremiereError(f'{text!r} is drop-frame, which vfxprep does not read')
    hours, minutes, seconds, frames = (int(match.group(i)) for i in (1, 2, 3, 5))
    nominal = round(fps)
    if frames >= nominal:
        raise PremiereError(f'{text!r} has more frames than {nominal} per second')
    return ((hours * 60 + minutes) * 60 + seconds) * nominal + frames


def frames_timecode(frames: int, fps: float) -> str:
    nominal = round(fps)
    seconds, frame = divmod(frames, nominal)
    minutes, second = divmod(seconds, 60)
    hour, minute = divmod(minutes, 60)
    return f'{hour:02d}:{minute:02d}:{second:02d}:{frame:02d}'


# -- parsing -----------------------------------------------------------------------------------------------------------------


def _parse(data: bytes, what: str) -> ET.Element:
    if data[:2] == b'\x1f\x8b':
        try:
            data = gzip.GzipFile(fileobj=io.BytesIO(data)).read(MAX_BYTES + 1)
        except (OSError, EOFError) as error:
            raise PremiereError(f'The {what} is not readable gzip: {error}') from error
    if len(data) > MAX_BYTES:
        raise PremiereError(f'The {what} is larger than {MAX_BYTES // 1024 // 1024} MB')
    head = data[:4096].lower()
    if b'<!doctype' in head or b'<!entity' in head:
        raise PremiereError(f'The {what} has a document type declaration, which is not read')
    try:
        return ET.fromstring(data)
    except ET.ParseError as error:
        raise PremiereError(f'The {what} is not XML: {error}') from error


def _graphics_track(track: str) -> int:
    match = _TRACK.fullmatch(track)
    if not match:
        raise PremiereError(f'{track!r} is not a video track such as V3')
    return int(match.group(1))


def _text(element: ET.Element | None, what: str) -> str:
    if element is None or not (element.text or '').strip():
        raise PremiereError(f'{what} is missing')
    return (element.text or '').strip()


def _clean(text: str) -> str:
    """The graphic text as lines without trailing blanks; line ends and outer blank lines do not count."""
    lines = [line.rstrip() for line in text.replace('\r\n', '\n').replace('\r', '\n').split('\n')]
    return '\n'.join(lines).strip('\n')


def project_sequences(data: bytes) -> list[str]:
    """The names of the sequences in a project file."""
    return [_text(sequence.find('Name'), 'Sequence/Name') for sequence in _parse(data, 'project file').iter('Sequence')]


def read_project_file(data: bytes, track: str, sequence: str | None = None) -> Sequence:
    """The graphics on `track` of `sequence` (the only sequence when None). Raises PremiereError for a file that does not fit."""
    root = _parse(data, 'project file')
    found = list(root.iter('Sequence'))
    names = [_text(item.find('Name'), 'Sequence/Name') for item in found]
    if sequence is None:
        if len(found) != 1:
            raise PremiereError(f'The project file has {len(found)} sequences ({", ".join(names) or "none"}); name one')
        chosen = found[0]
    else:
        if names.count(sequence) != 1:
            raise PremiereError(f'The project file has no single sequence named {sequence!r} (found: {", ".join(names) or "none"})')
        chosen = found[names.index(sequence)]
    ticks = _text(chosen.find('TicksPerFrame'), 'Sequence/TicksPerFrame')
    if not ticks.isdigit() or int(ticks) < 1 or TICKS_PER_SECOND % int(ticks):
        raise PremiereError(f'Sequence/TicksPerFrame {ticks!r} is not a frame length')
    per_frame = int(ticks)
    fps = TICKS_PER_SECOND / per_frame
    start_tc = (chosen.findtext('StartTimecode') or '00:00:00:00').strip()
    timecode_frames(start_tc, fps)
    index = _graphics_track(track)
    tracks = [item for item in chosen.findall('VideoTrack') if item.get('Index') == str(index)]
    if len(tracks) > 1:
        raise PremiereError(f'The sequence has {len(tracks)} video tracks V{index}')
    clips = []
    for clip in tracks[0].findall('Clip') if tracks else ():
        bounds = []
        for attribute in ('Start', 'End'):
            value = clip.get(attribute) or ''
            if not value.isdigit() or int(value) % per_frame:
                raise PremiereError(f'Clip {attribute} {value!r} is not a whole number of frames')
            bounds.append(int(value) // per_frame)
        if bounds[1] <= bounds[0]:
            raise PremiereError(f'A clip on V{index} ends at frame {bounds[1]}, not after its start {bounds[0]}')
        clips.append((bounds[0], bounds[1], _clean(clip.findtext('Text') or '')))
    return Sequence(names[found.index(chosen)], fps, start_tc, _indexed(clips))


def _indexed(clips: list[tuple[int, int, str]]) -> tuple[Graphic, ...]:
    clips = sorted(clips, key=lambda clip: (clip[0], clip[1]))
    return tuple(Graphic(number, start, end, text) for number, (start, end, text) in enumerate(clips, 1))


def read_xml(data: bytes, track: str, sequence: str | None = None) -> Sequence:
    """The same facts from an `xmeml` export. `sequence` picks one when the export holds several."""
    root = _parse(data, 'XML')
    if root.tag != 'xmeml':
        raise PremiereError('The XML is not a Final Cut Pro XML (xmeml) export')
    found = list(root.iter('sequence'))
    named = [item for item in found if sequence is None or (item.findtext('name') or '').strip() == sequence]
    if len(named) != 1:
        raise PremiereError(f'The XML has {len(found)} sequences and {len(named)} of them match; it must give exactly one')
    chosen = named[0]
    rate = chosen.find('rate')
    timebase = (rate.findtext('timebase') or '').strip() if rate is not None else ''
    if not timebase.isdigit() or int(timebase) < 1:
        raise PremiereError('The XML sequence has no rate/timebase')
    fps = int(timebase) * (1000 / 1001 if (rate.findtext('ntsc') or '').strip().upper() == 'TRUE' else 1)  # type: ignore[union-attr]
    start_tc = (chosen.findtext('timecode/string') or '00:00:00:00').strip()
    timecode_frames(start_tc, fps)
    tracks = chosen.findall('media/video/track')
    number = _graphics_track(track)
    clips = []
    if number <= len(tracks):
        for item in tracks[number - 1]:
            if item.tag not in ('clipitem', 'generatoritem'):
                continue
            start, end = ((item.findtext(name) or '').strip() for name in ('start', 'end'))
            if not start.isdigit() or not end.isdigit():
                continue  # a transition or an item with no place on the track
            clips.append((int(start), int(end), _xml_text(item)))
    return Sequence((chosen.findtext('name') or '').strip(), fps, start_tc, _indexed(clips))


def _xml_text(item: ET.Element) -> str:
    for parameter in item.iter('parameter'):
        if (parameter.findtext('name') or '').strip().lower() in TEXT_PARAMETERS and parameter.find('value') is not None:
            return _clean(parameter.findtext('value') or '')
    return _clean(item.findtext('name') or '')


# -- cross-check -------------------------------------------------------------------------------------------------------------


def _same_rate(a: float, b: float) -> bool:
    return abs(a - b) < 0.01


def _words(text: str) -> str:
    return ' '.join(text.split())


def compare(profile_fps: float, source: Sequence, xml: Sequence, probe: dict[str, Any] | None, track: str) -> list[Difference]:
    """Every disagreement of the project file with the show profile, the XML and the probe report. Empty means the sources agree."""
    found: list[Difference] = []
    if not _same_rate(source.fps, profile_fps):
        found.append(Difference(None, PROJECT_FILE, f'frame rate: show profile {profile_fps:g}, project file {source.fps:g}'))
    if not _same_rate(xml.fps, source.fps):
        found.append(Difference(None, XML, f'frame rate: project file {source.fps:g}, XML {xml.fps:g}'))
    if xml.name != source.name:
        found.append(Difference(None, XML, f'sequence name: project file {source.name!r}, XML {xml.name!r}'))
    if xml.start_tc != source.start_tc:
        found.append(Difference(None, XML, f'start timecode: project file {source.start_tc}, XML {xml.start_tc}'))
    if len(xml.graphics) != len(source.graphics):
        found.append(Difference(None, XML, f'graphics on {track}: project file {len(source.graphics)}, XML {len(xml.graphics)}'))
    else:
        for mine, theirs in zip(source.graphics, xml.graphics):
            found.extend(_graphic(mine, theirs, XML, first_line_only=_first_line_only(theirs, mine)))
    if probe is not None:
        found.extend(_probe(source, track, probe))
    return found


def _first_line_only(theirs: Graphic, mine: Graphic) -> bool:
    """An XML graphic with no text parameter carries only the first line (its name): compare only that."""
    return '\n' not in theirs.text and '\n' in mine.text


def _graphic(mine: Graphic, theirs: Graphic, source: str, *, first_line_only: bool = False) -> list[Difference]:
    out = []
    if (mine.start, mine.end) != (theirs.start, theirs.end):
        out.append(Difference(mine.index, source, f'timing: project file {mine.start}-{mine.end}, {source} {theirs.start}-{theirs.end}'))
    expected = mine.text.split('\n', 1)[0] if first_line_only else mine.text
    if _words(expected) != _words(theirs.text):
        out.append(Difference(mine.index, source, f'text: project file {expected!r}, {source} {theirs.text!r}'))
    return out


def _probe(source: Sequence, track: str, probe: dict[str, Any]) -> list[Difference]:
    structure = probe.get('structure')
    if not isinstance(structure, dict):
        return [Difference(None, PROBE, 'the report has no structure')]
    found: list[Difference] = []
    named = (structure.get('sequence') or {}).get('name') if isinstance(structure.get('sequence'), dict) else None
    if named != source.name:
        found.append(Difference(None, PROBE, f'sequence name: project file {source.name!r}, probe {named!r}'))
    wanted = _graphics_track(track) - 1
    tracks = [t for t in structure.get('tracks') or () if isinstance(t, dict) and t.get('kind') == 'video' and t.get('index') == wanted]
    clips = [c for c in (tracks[0].get('clips') or ()) if isinstance(c, dict)] if tracks else []
    if len(clips) != len(source.graphics):
        found.append(Difference(None, PROBE, f'graphics on {track}: project file {len(source.graphics)}, probe {len(clips)}'))
        return found
    ordered = sorted(clips, key=lambda c: c['start'] if isinstance(c.get('start'), int) else 0)
    for mine, clip in zip(source.graphics, ordered):
        start, end = clip.get('start'), clip.get('end')
        if isinstance(start, int) and isinstance(end, int) and (start, end) != (mine.start, mine.end):
            found.append(Difference(mine.index, PROBE, f'timing: project file {mine.start}-{mine.end}, probe {start}-{end}'))
    return found
