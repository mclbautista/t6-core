"""Fake DaVinci Resolve scripting API for the agent's tests (moved from resolve-automation, #860). No test needs Resolve installed.

    host = FakeResolve()                 # one Resolve application with one open project
    resolve = host.scriptapp("Resolve")  # one connection; call again for a second connection
    host.running = False                 # Resolve closed: scriptapp returns None, as DaVinciResolveScript does

It models only what the measured facts need (resolve-automation README "Rules that cost time", docs/Frozen learnings 2026-11-25.md,
spec #771). Method names, argument shapes and silent-failure behaviour follow the real API as the resolve-automation scripts use it.

Measured facts, and where each lives here:
 1. Two connections cannot mix objects: every wrapper carries its connection;
    MediaPool.AppendToTimeline returns None when given a foreign object.
 2. Item handles go stale when another timeline becomes current: getters return None.
 3. SetStartTimecode leaves its timeline current (changes the current timeline).
 4. A placement binds to the nested timeline's timecode range when made: a later
    SetStartTimecode leaves the placement offline (see FakeResolve.offline_items).
 5. A nested timeline placed whole plays one frame shorter than its content, so a spare
    source frame gives offsets left 0 and right 0.
 6. AppendToTimeline endFrame is exclusive for source clips.
 7. CreateCompoundClip uses the timeline resolution and its pool clip survives
    DeleteTimelines.
 8. One marker per frame; markers are keyed by int offsets from the timeline start.
 9. A timeline's own resolution: make_nested_units.py (real run, validated) set
    useCustomSettings "1" first, then timelineResolutionWidth/Height. Timeline.SetName is used
    by apply_rename_sheet.py (shadow-tested on copies); the main timeline's placements
    follow the new name (resolve-automation docs/Premiere V15 graphics to Resolve markers.md, run 11).
10. A read-only session (docs/research/resolve-marker-custom-data.md, results 2026-12-03): GetCurrentDatabase returns None,
    GetMarkerCustomData returns None while GetMarkers still holds the custom data, and SaveProject never returns
    (FakeResolve.read_only; the fake raises instead of hanging).

Not modelled (raises FakeResolveError rather than guess): MediaPool.ImportTimelineFromFile (no measurement of it exists: which names
the imported timelines get, whether markers and start timecode survive, which timeline becomes current), setting a timeline resolution
without useCustomSettings "1" first, SetName to a taken or empty name, explicit startFrame/endFrame on a nested timeline, audio,
overlapping placements, foreign objects in calls other than AppendToTimeline, drop-frame timecode, how a second scripting client
(such as Resolve's MCP) makes calls fail, and "media offline" in the API (the real API cannot report it; the fake exposes it only
through FakeResolve.offline_items).
"""
from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, TypeVar


class FakeResolveError(Exception):
    """The test asked for something the fake does not model, or broke a fake invariant."""


def _timebase(fps: float) -> int:
    return round(fps)


def tc_to_frames(tc: str, fps: float = 24.0) -> int:
    h, m, s, f = (int(x) for x in tc.split(":"))
    base = _timebase(fps)
    return ((h * 60 + m) * 60 + s) * base + f


def frames_to_tc(frames: int, fps: float = 24.0) -> str:
    base = _timebase(fps)
    s, f = divmod(frames, base)
    m, s = divmod(s, 60)
    h, m = divmod(m, 60)
    return "%02d:%02d:%02d:%02d" % (h, m, s, f)


# ---------------------------------------------------------------- state (shared, no connection)

@dataclass(eq=False)
class _Clip:
    """A media pool clip: a source file, a timeline-as-clip, or a compound clip."""
    name: str
    kind: str                       # "source" | "timeline" | "compound"
    frames: int = 0                 # source / compound length
    fps: float = 24.0
    width: int = 1920
    height: int = 1080
    timeline: "_Timeline | None" = None

    def nested(self) -> "_Timeline":
        if self.timeline is None:
            raise FakeResolveError("clip %r is not a timeline" % self.name)
        return self.timeline


@dataclass(eq=False)
class _Item:
    track: int
    offset: int                     # record position, frames from the timeline start
    duration: int
    clip: _Clip
    left: int = 0                   # LeftOffset
    right: int = 0                  # RightOffset
    bound_start: int | None = None  # nested only: nested.start_frame when the placement was made
    track_type: str = "video"       # "audio" items live in _Timeline.audio, not in tracks
    composite: int = 0              # CompositeMode (0 is Normal)
    selected: bool = False          # in Timeline.GetSelectedClips (#891)
    uuid: str = ""                  # GetUniqueId, made on first ask (#892)


@dataclass(eq=False)
class _Timeline:
    name: str
    fps: float
    width: int
    height: int
    start_frame: int
    custom_settings: bool = False   # useCustomSettings
    tracks: dict[int, list[_Item]] = field(default_factory=lambda: {1: []})
    markers: dict[int, dict[str, Any]] = field(default_factory=dict)
    clip: _Clip | None = None       # its media pool entry
    uuid: str = ""                  # GetUniqueId
    audio: list[_Item] = field(default_factory=list)   # audio items, not otherwise modelled (#891)
    playhead: int = 0               # frames from the timeline start (#891)

    def content_length(self) -> int:
        return max((i.offset + i.duration for t in self.tracks.values() for i in t), default=0)


@dataclass(eq=False)
class _Folder:
    name: str
    clips: list[_Clip] = field(default_factory=list)
    subfolders: list["_Folder"] = field(default_factory=list)


@dataclass(eq=False)
class _Project:
    name: str
    fps: float
    width: int
    height: int
    root: _Folder = field(default_factory=lambda: _Folder("Master"))
    current_folder: _Folder | None = None
    timelines: list[_Timeline] = field(default_factory=list)
    current: _Timeline | None = None


# ---------------------------------------------------------------- the fake application

class FakeResolve:
    """One Resolve application with one open project. Tests drive it through
    scriptapp() exactly as scripts do, and use the helpers here to arrange and check."""

    def __init__(self, project_name: str = "FAKE", fps: float = 23.976, width: int = 1920,
                 height: int = 1080, main_timeline: str | None = "MAIN",
                 main_start_tc: str = "01:00:00:00"):
        self.project = _Project(project_name, fps, width, height)
        self.project.current_folder = self.project.root
        self._connections = 0
        self._conn_objects: dict[int, Resolve] = {}
        self.epoch = 0                          # bumps each time the current timeline changes
        self.version = "19.1.0.0013"            # GetVersionString
        self.exports_fail = False               # test switch: ExportProject / Timeline.Export return False
        self.running = True                     # test switch: False is Resolve closed (scriptapp returns None)
        self.project_open = True                # test switch: False is no open project (GetCurrentProject returns None)
        self.read_only = False                  # test switch: the project is open read-only (#579 results 2026-12-03, below)
        self.project_unique_id: str | None = "fake-project-uuid"  # Project.GetUniqueId; None is a Resolve whose project has no unique ID
        self.saves = 0                          # how many times ProjectManager.SaveProject saved
        self.scripting_off = False              # test switch: Resolve runs but scripting does not answer (not set to Local): scriptapp returns None (#891)
        self.scripting_broken = False           # test switch: DaVinciResolveScript cannot be imported: scriptapp raises RuntimeError (#891)
        self.busy_connections = 0               # test switch: the next N connections block on every call, as when another scripting client holds Resolve (#891)
        self.unblocked = False                  # set True to release blocked calls
        self.drop_marker_data = False           # test switch: AddMarker / UpdateMarkerCustomData answer True but keep no customData (a read-back mismatch)
        self._uuids = 0
        if main_timeline:
            self._make_timeline(main_timeline, main_start_tc)
            self.project.current = self.project.timelines[0]

    # test-side helpers -------------------------------------------------
    def scriptapp(self, name: str = "Resolve") -> "Resolve | None":
        if name != "Resolve":
            raise FakeResolveError("only scriptapp('Resolve') is modelled")
        if self.scripting_broken:
            raise RuntimeError("DaVinciResolveScript cannot be imported")
        if not self.running or self.scripting_off:
            return None
        self._connections += 1
        if self.busy_connections:
            self.busy_connections -= 1
            return _Busy(self)  # type: ignore[return-value]
        r = Resolve(self, _Connection(self._connections))
        self._conn_objects[r._conn.id] = r
        return r

    @property
    def process_running(self) -> bool:
        """Whether the Resolve process runs (what `pgrep -x Resolve` answers)."""
        return self.running or self.scripting_off

    def add_audio_item(self, offset: int, duration: int, clip: _Clip | None = None) -> "_Item":
        """An audio item on the current timeline, for tests of selections that hold more than video."""
        tl = self._d_current()
        item = _Item(1, offset, duration, clip or tl.clip or _Clip("audio", "source", duration), track_type="audio")
        tl.audio.append(item)
        return item

    def select(self, *items: Any) -> None:
        """Make exactly these items (`_Item`, or the wrappers a scriptapp connection returned) the selection of the current timeline."""
        data = [getattr(i, "_d", i) for i in items]
        tl = self._d_current()
        for i in [*(i for t in tl.tracks.values() for i in t), *tl.audio]:
            i.selected = i in data

    def set_playhead(self, frame: int) -> None:
        """Put the playhead of the current timeline `frame` frames from its start."""
        self._d_current().playhead = frame

    def _d_current(self) -> _Timeline:
        if self.project.current is None:
            raise FakeResolveError("no current timeline")
        return self.project.current

    def connect(self) -> "Resolve":
        """A connection for a test that needs one (Resolve running)."""
        resolve = self.scriptapp()
        if resolve is None:
            raise FakeResolveError("Resolve is closed")
        return resolve

    def add_source_clip(self, name: str, frames: int, width: int = 5792, height: int = 3056,
                        fps: float | None = None, folder: _Folder | None = None) -> _Clip:
        clip = _Clip(name, "source", frames, fps or self.project.fps, width, height)
        (folder or self.project.root).clips.append(clip)
        return clip

    def offline_items(self, timeline_name: str) -> list[tuple[int, int]]:
        """(track, absolute record frame) of nested placements whose timecode binding no
        longer matches their nested timeline. The real API cannot report this."""
        tl = self._timeline_named(timeline_name)
        return [(i.track, tl.start_frame + i.offset)
                for t in tl.tracks.values() for i in t
                if i.clip.kind == "timeline" and i.bound_start != i.clip.nested().start_frame]

    def clip_names(self) -> list[str]:
        out: list[str] = []

        def walk(f: _Folder) -> None:
            out.extend(c.name for c in f.clips)
            for s in f.subfolders:
                walk(s)
        walk(self.project.root)
        return out

    def current_name(self) -> str | None:
        return self.project.current.name if self.project.current else None

    # internals ---------------------------------------------------------
    def _timeline_named(self, name: str) -> _Timeline:
        return next(t for t in self.project.timelines if t.name == name)

    def _make_timeline(self, name: str, start_tc: str) -> _Timeline:
        p = self.project
        self._uuids += 1
        tl = _Timeline(name, p.fps, p.width, p.height, tc_to_frames(start_tc, p.fps), uuid="fake-uuid-%d" % self._uuids)
        tl.clip = _Clip(name, "timeline", fps=p.fps, width=p.width, height=p.height, timeline=tl)
        p.timelines.append(tl)
        (p.current_folder or p.root).clips.append(tl.clip)
        return tl

    def _set_current(self, tl: _Timeline | None) -> None:
        if self.project.current is not tl:
            self.project.current = tl
            self.epoch += 1


@dataclass(frozen=True)
class _Connection:
    id: int


class _Busy:
    """A connection while another scripting client holds Resolve: every call blocks until the host's `unblocked` is True (#891)."""

    def __init__(self, host: FakeResolve) -> None:
        self._host = host

    def __getattr__(self, name: str) -> Callable[..., Any]:
        def blocked(*args: Any, **kwargs: Any) -> Any:
            while not self._host.unblocked:
                time.sleep(0.01)
            raise FakeResolveError("released while busy")
        return blocked


class _Wrapper:
    """Base of every API object: carries the host and the connection that made it."""
    def __init__(self, host: FakeResolve, conn: _Connection):
        self._host, self._conn = host, conn

    @property
    def _r(self) -> "Resolve":
        """The Resolve object of this wrapper's connection (owns the wrapper cache)."""
        return self._host._conn_objects[self._conn.id]

    def _foreign(self, *objs: Any) -> bool:
        return any(isinstance(o, _Wrapper) and o._conn != self._conn for o in objs)

    def _require_same(self, *objs: Any) -> None:
        if self._foreign(*objs):
            raise FakeResolveError("object from another scriptapp connection (outside the measured behaviour)")


class _Cached(_Wrapper):
    """Wrappers are cached per (connection, data) so `a is b` holds within one connection."""

    def __init__(self, host: FakeResolve, conn: _Connection, data: Any):
        super().__init__(host, conn)
        self._d = data


W = TypeVar("W", bound=_Wrapper)


class Resolve(_Wrapper):
    def __init__(self, host: FakeResolve, conn: _Connection):
        super().__init__(host, conn)
        self._wrappers: dict[tuple[int, int], _Wrapper] = {}

    def _w(self, cls: Callable[[FakeResolve, _Connection, Any], W], data: Any) -> W:
        if cls is _TimelineItem:            # handles are fresh on every fetch (they go stale)
            return cls(self._host, self._conn, data)
        key = (id(cls), id(data))
        if key not in self._wrappers:
            self._wrappers[key] = cls(self._host, self._conn, data)
        found: Any = self._wrappers[key]
        return found  # type: ignore[no-any-return]

    EXPORT_DRT = "EXPORT_DRT"
    EXPORT_OTIO = "EXPORT_OTIO"

    def GetVersionString(self) -> str:
        return self._host.version

    def GetProjectManager(self) -> "ProjectManager":
        return ProjectManager(self._host, self._conn)


def _write_export(host: FakeResolve, path: str, what: str) -> bool:
    """Backup exports: a small placeholder file, or False (as the real API) when the switch is set."""
    if host.exports_fail:
        return False
    with open(path, "wb") as f:
        f.write(("fake %s\n" % what).encode())
    return True


class ProjectManager(_Wrapper):
    def ExportProject(self, name: str, path: str, with_stills_and_luts: bool = True) -> bool:
        if name != self._host.project.name:
            raise FakeResolveError("only the open project can be exported")
        return _write_export(self._host, path, "drp")

    def GetCurrentProject(self) -> "Project | None":
        return self._r._w(Project, self._host.project) if self._host.project_open else None

    def GetCurrentDatabase(self) -> "dict[str, str] | None":
        """None in a read-only session (measured, #579)."""
        return None if self._host.read_only else {"DbType": "Disk", "DbName": "Local Database"}

    def SaveProject(self) -> bool:
        """The real call does not return in a read-only session (#579); the fake raises rather than hang."""
        if self._host.read_only:
            raise FakeResolveError("SaveProject does not return in a read-only session")
        self._host.saves += 1
        return True


class Project(_Cached):
    _d: _Project

    def GetName(self) -> str:
        return self._d.name

    def GetUniqueId(self) -> str | None:
        return self._host.project_unique_id

    def GetMediaPool(self) -> "MediaPool":
        return self._r._w(MediaPool, self._d)

    def GetCurrentTimeline(self) -> "Timeline | None":
        cur = self._d.current
        return self._r._w(Timeline, cur) if cur else None

    def SetCurrentTimeline(self, timeline: "Timeline") -> bool:
        self._require_same(timeline)
        if timeline._d not in self._d.timelines:
            return False
        self._host._set_current(timeline._d)
        return True

    def GetTimelineCount(self) -> int:
        return len(self._d.timelines)

    def GetTimelineByIndex(self, idx: int) -> "Timeline | None":
        if 1 <= idx <= len(self._d.timelines):
            return self._r._w(Timeline, self._d.timelines[idx - 1])
        return None

    def GetSetting(self, key: str | None = None) -> Any:
        s = {"timelineFrameRate": str(self._d.fps), "timelineResolutionWidth": str(self._d.width),
             "timelineResolutionHeight": str(self._d.height)}
        return s if key is None else s.get(key, "")

    def SetSetting(self, key: str, value: Any) -> bool:
        if key == "timelineResolutionWidth":
            self._d.width = int(value)
        elif key == "timelineResolutionHeight":
            self._d.height = int(value)
        else:
            raise FakeResolveError("project setting %r not modelled" % key)
        return True


class MediaPool(_Cached):
    _d: _Project

    def GetRootFolder(self) -> "Folder":
        return self._r._w(Folder, self._d.root)

    def GetCurrentFolder(self) -> "Folder":
        return self._r._w(Folder, self._d.current_folder)

    def SetCurrentFolder(self, folder: "Folder") -> bool:
        self._require_same(folder)
        self._d.current_folder = folder._d
        return True

    def AddSubFolder(self, parent: "Folder", name: str) -> "Folder":
        self._require_same(parent)
        sub = _Folder(name)
        parent._d.subfolders.append(sub)
        return self._r._w(Folder, sub)

    def CreateEmptyTimeline(self, name: str) -> "Timeline | None":
        """Makes the new timeline current (so the caller must switch back)."""
        if any(t.name == name for t in self._d.timelines):
            return None
        tl = self._host._make_timeline(name, "01:00:00:00")
        self._host._set_current(tl)
        return self._r._w(Timeline, tl)

    def ImportTimelineFromFile(self, path: str, options: Any = None) -> "Timeline | None":
        raise FakeResolveError("ImportTimelineFromFile is not measured (names, markers, start timecode and the current timeline after an import are unknown)")

    def DeleteTimelines(self, timelines: list["Timeline"]) -> bool:
        self._require_same(*timelines)
        for t in timelines:
            tl = t._d
            if tl not in self._d.timelines:
                return False
            self._d.timelines.remove(tl)
            if tl.clip is not None:
                _remove_clip(self._d.root, tl.clip)         # the timeline's own pool entry goes
            # compound clips made inside it stay in the pool (fact 7)
            if self._d.current is tl:
                self._host._set_current(self._d.timelines[0] if self._d.timelines else None)
        return True

    def AppendToTimeline(self, clip_infos: list[Any]) -> "list[_TimelineItem] | None":
        """Appends to the CURRENT timeline. Returns None, silently, if any object came from
        another connection (fact 1). endFrame is exclusive (fact 6)."""
        if any(self._foreign(ci.get("mediaPoolItem") if isinstance(ci, dict) else ci) for ci in clip_infos):
            return None
        tl = self._d.current
        if tl is None:
            return None
        placed = []
        for ci in clip_infos:
            if not isinstance(ci, dict):
                raise FakeResolveError("only the dict form of AppendToTimeline is modelled")
            clip = ci["mediaPoolItem"]._d
            mt = ci.get("mediaType", 1)
            if mt != 1:
                raise FakeResolveError("audio is not modelled; pass mediaType 1")
            track = ci.get("trackIndex", 1)
            tl.tracks.setdefault(track, [])
            items = tl.tracks[track]
            offset = (ci["recordFrame"] - tl.start_frame) if "recordFrame" in ci \
                else max((i.offset + i.duration for i in items), default=0)
            if offset < 0:
                raise FakeResolveError("recordFrame before the timeline start")
            item = self._build_item(clip, ci, track, offset)
            if any(i.offset < item.offset + item.duration and item.offset < i.offset + i.duration for i in items):
                raise FakeResolveError("overlapping placement is not modelled; delete the old clip first")
            items.append(item)
            items.sort(key=lambda i: i.offset)
            placed.append(item)
        return [self._r._w(_TimelineItem, i) for i in placed]

    @staticmethod
    def _build_item(clip: _Clip, ci: dict[str, Any], track: int, offset: int) -> _Item:
        if clip.kind == "timeline":
            if "startFrame" in ci or "endFrame" in ci:
                raise FakeResolveError("startFrame/endFrame on a nested timeline is not measured; place it whole")
            nested = clip.nested()
            length = nested.content_length() - 1        # fact 5: one frame shorter than its content
            if length < 1:
                raise FakeResolveError("nested timeline has no content to place")
            # fact 4: the placement binds to the nested timecode range now
            return _Item(track, offset, length, clip, 0, 0, bound_start=nested.start_frame)
        start = ci.get("startFrame", 0)
        end = ci.get("endFrame", clip.frames)           # fact 6: exclusive
        if not (0 <= start < end <= clip.frames):
            raise FakeResolveError("source range %r..%r outside clip of %d frames" % (start, end, clip.frames))
        return _Item(track, offset, end - start, clip, start, clip.frames - end)


def _remove_clip(folder: _Folder, clip: _Clip) -> None:
    if clip in folder.clips:
        folder.clips.remove(clip)
    for s in folder.subfolders:
        _remove_clip(s, clip)


class Folder(_Cached):
    _d: _Folder

    def GetName(self) -> str:
        return self._d.name

    def GetClipList(self) -> "list[MediaPoolItem]":
        r = self._r
        return [r._w(MediaPoolItem, c) for c in self._d.clips]

    def GetSubFolderList(self) -> "list[Folder]":
        r = self._r
        return [r._w(Folder, f) for f in self._d.subfolders]


class MediaPoolItem(_Cached):
    _d: _Clip

    def GetName(self) -> str:
        return self._d.name

    def GetClipProperty(self, key: str | None = None) -> Any:
        c = self._d
        props = {"Clip Name": c.name, "Resolution": "%dx%d" % (c.width, c.height),
                 "Frames": str(c.frames if c.kind != "timeline" else c.nested().content_length()),
                 "FPS": str(c.fps), "Type": {"source": "Video", "timeline": "Timeline", "compound": "Compound Clip"}[c.kind]}
        return props if key is None else props.get(key, "")


class Timeline(_Cached):
    _d: _Timeline

    def GetName(self) -> str:
        return self._d.name

    def GetStartFrame(self) -> int:
        return self._d.start_frame

    def GetEndFrame(self) -> int:
        """Exclusive, absolute (docs/SOP plate renders.md)."""
        return self._d.start_frame + self._d.content_length()

    def GetStartTimecode(self) -> str:
        return frames_to_tc(self._d.start_frame, self._d.fps)

    def SetStartTimecode(self, tc: str) -> bool:
        """Fact 3: leaves this timeline current. Items keep their offsets from the start;
        nested placements elsewhere keep their old binding (fact 4)."""
        self._d.start_frame = tc_to_frames(tc, self._d.fps)
        self._host._set_current(self._d)
        return True

    def Export(self, path: str, export_type: str, export_subtype: Any = None) -> bool:
        if export_type not in (Resolve.EXPORT_DRT, Resolve.EXPORT_OTIO):
            raise FakeResolveError("only EXPORT_DRT and EXPORT_OTIO are modelled")
        return _write_export(self._host, path, export_type)

    def GetTrackCount(self, track_type: str) -> int:
        if track_type != "video":
            raise FakeResolveError("only video tracks are modelled")
        return max(self._d.tracks)

    def GetItemListInTrack(self, track_type: str, idx: int) -> "list[_TimelineItem]":
        if track_type != "video":
            raise FakeResolveError("only video tracks are modelled")
        return [self._r._w(_TimelineItem, i) for i in self._d.tracks.get(idx, [])] or []

    def GetSelectedClips(self) -> "list[_TimelineItem]":
        """The selected items, video and audio (Resolve 21.0.4 or later, spec #889)."""
        items = [i for t in self._d.tracks.values() for i in t] + self._d.audio
        return [self._r._w(_TimelineItem, i) for i in items if i.selected]

    def GetCurrentVideoItem(self) -> "_TimelineItem | None":
        """The item of the topmost video track under the playhead, or None."""
        for track in sorted(self._d.tracks, reverse=True):
            for i in self._d.tracks[track]:
                if i.offset <= self._d.playhead < i.offset + i.duration:
                    return self._r._w(_TimelineItem, i)
        return None

    def GetSetting(self, key: str | None = None) -> Any:
        s = {"timelineResolutionWidth": str(self._d.width), "timelineResolutionHeight": str(self._d.height),
             "timelineFrameRate": str(self._d.fps), "useCustomSettings": "1" if self._d.custom_settings else "0"}
        return s if key is None else s.get(key, "")

    def SetSetting(self, key: str, value: Any) -> bool:
        if key == "useCustomSettings":
            self._d.custom_settings = str(value) == "1"
        elif key in ("timelineResolutionWidth", "timelineResolutionHeight"):
            if not self._d.custom_settings:
                raise FakeResolveError("a timeline resolution without useCustomSettings '1' first is not measured")
            setattr(self._d, "width" if key.endswith("Width") else "height", int(value))
        else:
            raise FakeResolveError("timeline setting %r not modelled" % key)
        return True

    def SetName(self, name: str) -> bool:
        """The timeline's pool entry takes the name, and so do placements of it (they point at the same timeline)."""
        if not isinstance(name, str) or not name.strip() or any(t.name == name for t in self._host.project.timelines if t is not self._d):
            raise FakeResolveError("SetName to a taken or empty name is not measured")
        self._d.name = name
        if self._d.clip is not None:
            self._d.clip.name = name
        return True

    # markers (fact 8)
    def AddMarker(self, frame_id: int, color: str, name: str, note: str, duration: int, custom_data: str = "") -> bool:
        if not isinstance(frame_id, int) or frame_id < 0 or frame_id in self._d.markers:
            return False                                    # one marker per frame
        self._d.markers[frame_id] = {"color": color, "name": name, "note": note,
                                     "duration": duration, "customData": "" if self._host.drop_marker_data else custom_data}
        return True

    def GetMarkers(self) -> dict[int, dict[str, Any]]:
        return {k: dict(v) for k, v in sorted(self._d.markers.items())}

    def GetMarkerCustomData(self, frame_id: int) -> str | None:
        """None in a read-only session, while GetMarkers still holds the custom data (measured, #579)."""
        if self._host.read_only:
            return None
        return str(self._d.markers.get(frame_id, {}).get("customData") or "")

    def UpdateMarkerCustomData(self, frame_id: int, custom_data: str) -> bool:
        if frame_id not in self._d.markers:
            return False
        self._d.markers[frame_id]["customData"] = "" if self._host.drop_marker_data else custom_data
        return True

    def GetUniqueId(self) -> str:
        return self._d.uuid

    def DeleteMarkerAtFrame(self, frame_id: int) -> bool:
        return self._d.markers.pop(frame_id, None) is not None

    def DeleteClips(self, items: "list[_TimelineItem]", ripple: bool = False) -> bool:
        for it in items:
            if it._stale():
                return False
            for t in self._d.tracks.values():
                if it._d in t:
                    t.remove(it._d)
        return True

    def CreateCompoundClip(self, items: "list[_TimelineItem]", opts: dict[str, Any] | None = None) -> "_TimelineItem | None":
        """Fact 7: the compound clip takes the TIMELINE resolution, replaces the items,
        and its pool clip is left behind when the timeline is deleted."""
        if not items or any(i._stale() for i in items):
            return None
        data = [i._d for i in items]
        start = min(d.offset for d in data)
        end = max(d.offset + d.duration for d in data)
        track = data[0].track
        for d in data:
            self._d.tracks[d.track].remove(d)
        clip = _Clip((opts or {}).get("name", "Compound Clip"), "compound", end - start,
                     self._d.fps, self._d.width, self._d.height)
        project = self._host.project
        (project.current_folder or project.root).clips.append(clip)
        item = _Item(track, start, end - start, clip)
        self._d.tracks.setdefault(track, []).append(item)
        return self._r._w(_TimelineItem, item)


class _TimelineItem(_Wrapper):
    """Fact 2: a handle is valid only while the current timeline is unchanged since it
    was fetched; after that every getter returns None."""
    def __init__(self, host: FakeResolve, conn: _Connection, data: _Item):
        super().__init__(host, conn)
        self._d = data
        self._epoch = host.epoch
        self._owner = next(t for t in host.project.timelines if data in t.audio or any(data in tr for tr in t.tracks.values()))

    def _stale(self) -> bool:
        return self._epoch != self._host.epoch

    def _get(self, fn: Callable[[], Any]) -> Any:
        return None if self._stale() else fn()

    def GetName(self) -> Any:
        return self._get(lambda: self._d.clip.name)

    def GetStart(self) -> Any:
        return self._get(lambda: self._owner.start_frame + self._d.offset)

    def GetEnd(self) -> Any:
        return self._get(lambda: self._owner.start_frame + self._d.offset + self._d.duration)

    def GetDuration(self) -> Any:
        return self._get(lambda: self._d.duration)

    def GetLeftOffset(self) -> Any:
        return self._get(lambda: self._d.left)

    def GetRightOffset(self) -> Any:
        return self._get(lambda: self._d.right)

    def GetMediaPoolItem(self) -> Any:
        r = self._r
        return self._get(lambda: r._w(MediaPoolItem, self._d.clip))

    def GetTrackTypeAndIndex(self) -> Any:
        return self._get(lambda: [self._d.track_type, self._d.track])

    def GetUniqueId(self) -> Any:
        if not self._d.uuid:
            self._host._uuids += 1
            self._d.uuid = "fake-item-%d" % self._host._uuids
        return self._get(lambda: self._d.uuid)

    def GetProperty(self, key: str | None = None) -> Any:
        if key != "CompositeMode":
            raise FakeResolveError("only CompositeMode is modelled")
        return self._get(lambda: self._d.composite)

    def SetProperty(self, key: str, value: Any) -> bool:
        if key != "CompositeMode":
            raise FakeResolveError("only CompositeMode is modelled")
        if self._stale() or not isinstance(value, int):
            return False
        self._d.composite = value
        return True
