"""Resolve timeline markers as a reader shows them: the read half of the Resolve worker's `resolve.markers` job (#751, spec #739).

Values, the timecode rules and `timeline_markers`, which turns one scripting timeline into those values (the legacy worker's
`ScriptingTimelines` and the T6 agent's `resolve.markers` job, #870, share it); no database. The read never writes: the stamp marker stays the only
thing T6 writes in Resolve (ADR 0002, rule 10), so nothing here adds, changes or deletes a marker.

A timeline is found by its stamp (the `t6t_` custom data of the first-frame marker), never by name. `frame` is the marker's
frame id as Resolve gives it, counted from the timeline's first frame. `(name, frame)` is what a later sync matches a
marker by (#752): the name first, then the frame when a name is shared or empty. `timecode` is the record timecode of
the marker, `start timecode + frame`, in the timeline's frame rate.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Protocol

__all__ = [
    "MarkerFailure",
    "MarkerReader",
    "ResolveMarker",
    "TimelineMarkers",
    "frame_timecode",
    "timeline_markers",
]


@dataclass(frozen=True, slots=True, kw_only=True)
class ResolveMarker:
    """One marker of a timeline, as read. `color` is Resolve's name for it ("Cyan", "Red"); `name` and `note` may be empty."""

    frame: int
    color: str
    name: str
    note: str
    duration: int
    timecode: str


@dataclass(frozen=True, slots=True, kw_only=True)
class TimelineMarkers:
    """The markers of one stamped timeline, in frame order, without the stamp marker itself."""

    uuid: str
    name: str
    stamp: str
    markers: tuple[ResolveMarker, ...]


class MarkerReader(Protocol):
    def markers(self, resolve_project: str, stamp: str) -> TimelineMarkers | MarkerFailure:
        """The markers of the timeline carrying `stamp` in the Resolve project `<database>/<folder>/<project>`, or why not."""
        ...


@dataclass(frozen=True, slots=True)
class MarkerFailure:
    reason: str


_TIMECODE = re.compile(r"^(\d{1,2})[:;](\d{2})[:;](\d{2})[:;](\d{2})$")


def frame_timecode(start: str, frame: int, fps: float, drop_frame: bool = False) -> str | None:
    """`start` (`HH:MM:SS:FF`) plus `frame` frames at `fps`, as a timecode (`;` before the frames when drop frame), or None
    when `start` is not a timecode. Drop frame is applied for 29.97 and 59.94 only (it has no meaning at other rates)."""
    parsed = _TIMECODE.match(start.strip())
    nominal = round(fps)
    if parsed is None or nominal <= 0 or frame < 0:
        return None
    hours, minutes, seconds, frames = (int(part) for part in parsed.groups())
    drop = 2 if nominal == 30 else 4 if nominal == 60 else 0
    dropping = drop_frame and drop > 0
    count = ((hours * 60 + minutes) * 60 + seconds) * nominal + frames
    if dropping:
        total_minutes = hours * 60 + minutes
        count -= drop * (total_minutes - total_minutes // 10)
    count += frame
    if dropping:
        per_ten = nominal * 600 - drop * 9
        per_minute = nominal * 60 - drop
        tens, rest = divmod(count, per_ten)
        count += 9 * drop * tens + (drop * ((rest - drop) // per_minute) if rest >= drop else 0)
    seconds_total, frames = divmod(count, nominal)
    minutes_total, seconds = divmod(seconds_total, 60)
    hours, minutes = divmod(minutes_total, 60)
    return f"{hours % 24:02d}:{minutes:02d}:{seconds:02d}{';' if dropping else ':'}{frames:02d}"


def timeline_markers(scripted: Any, stamp: str) -> TimelineMarkers:
    """The markers of the scripting timeline `scripted`, which carries `stamp`, in frame order, without the stamp marker. Reads only."""
    start = str(scripted.GetStartTimecode() or "")
    try:
        fps = float(scripted.GetSetting("timelineFrameRate") or 0)
    except (TypeError, ValueError):
        fps = 0.0
    drop = str(scripted.GetSetting("timelineDropFrameTimecode") or "") == "1"
    found = scripted.GetMarkers() or {}
    return TimelineMarkers(uuid=scripted.GetUniqueId(), name=scripted.GetName(), stamp=stamp, markers=tuple(
        ResolveMarker(frame=int(frame), color=str(data.get("color") or ""), name=str(data.get("name") or ""), note=str(data.get("note") or ""),
                      duration=int(data.get("duration") or 1), timecode=frame_timecode(start, int(frame), fps, drop) or "")
        for frame, data in sorted(found.items(), key=lambda item: int(item[0]))
        if not (int(frame) == 0 and data.get("customData") == stamp)))  # the stamp marker is T6's, not a note of the editor
