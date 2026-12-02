"""The exact operations an apply job carries, applied in order and verified against a re-read of the project.

    {"op": "marker.add", "timeline": name, "frame": int, "color": str, "name": str, "note": str, "duration": int, "custom_data": str}
    {"op": "timeline.set_start_timecode", "timeline": name, "timecode": "HH:MM:SS:FF"}
    {"op": "timeline.rename", "timeline": current name, "name": new name}        # by name, looked up fresh; the new name must be free
    {"op": "timeline.create_nested", "name": str, "start_timecode": str, "resolution": {"width": int, "height": int},   # the clip's source resolution
     "clips": [{"source": pool clip name, "start_frame": int, "end_frame": int}],      # end exclusive; the planner adds the spare frame
     "place": {"track": int, "record_frame": int}}                                     # whole, on the main timeline
    {"op": "marker.delete", "timeline": name, "frame": int, "custom_data": str}       # only if the marker's customData is custom_data
    {"op": "timeline.delete", "timeline": name, "stamp": "t6t_...", "place": {"track": int, "record_frame": int} | null}
        # only if the frame-0 marker's customData is stamp; with place, the main-timeline item of that name there goes first; never main
    {"op": "timeline.import", "file": path of a .drt, "names": [str], "main": name,   # names must be free; main becomes main again
     "expect": [{"name": str, "start_timecode": str, "markers": [offset, ...]}]}      # refused if an imported timeline differs
    {"op": "timeline.stamp", "timeline": name or Resolve unique id, "stamp": "t6t_...", "replaces": "t6t_..." | null, "canonical": unique id | null}
        # the T6 stamp on the first-frame marker (#863): add it, or with replaces re-stamp a duplicate; read back both ways, then save

`frame` is the offset from the timeline start (as `AddMarker`); `record_frame` is absolute. Nothing is guessed: an operation that
does not fit is refused before the first write, and one that fails when run stops the job.
"""
from __future__ import annotations

import os
from typing import Any

from .session import Refused, Session

STAMP_FRAME = 0  # the frame whose marker carries a T6 timeline's stamp
SPARE = 1  # a nested timeline placed whole plays one frame shorter than its content (measured fact)


def _need(op: dict[str, Any], key: str, kind: type | tuple[type, ...]) -> Any:
    value = op.get(key)
    if isinstance(value, bool) or not isinstance(value, kind) or (isinstance(value, str) and not value.strip()):
        raise Refused(f"Operation {op.get('op')!r}: {key} is missing or wrong")
    return value


def validate(operations: object) -> list[dict[str, Any]]:
    """Check every operation before any write; the list as given."""
    if not isinstance(operations, list) or not operations:
        raise Refused("The apply job carries no operations")
    for op in operations:
        if not isinstance(op, dict):
            raise Refused("An operation is not an object")
        kind = op.get("op")
        if kind == "marker.add":
            _need(op, "timeline", str), _need(op, "frame", int), _need(op, "color", str), _need(op, "name", str), _need(op, "duration", int)
            if not isinstance(op.get("note"), str) or not isinstance(op.get("custom_data"), str):
                raise Refused("Operation 'marker.add': note and custom_data must be text")
        elif kind == "timeline.set_start_timecode":
            _need(op, "timeline", str), _need(op, "timecode", str)
        elif kind == "timeline.rename":
            _need(op, "timeline", str), _need(op, "name", str)
            if op["timeline"] == op["name"]:
                raise Refused("timeline.rename: the new name is the current name")
        elif kind == "timeline.create_nested":
            _need(op, "name", str), _need(op, "start_timecode", str)
            res = _need(op, "resolution", dict)
            if set(res) != {"width", "height"} or any(isinstance(v, bool) or not isinstance(v, int) or v <= 0 for v in res.values()):
                raise Refused("timeline.create_nested: resolution must be {width, height} as positive integers")
            clips, place = _need(op, "clips", list), _need(op, "place", dict)
            if not clips:
                raise Refused("timeline.create_nested has no clips")
            for clip in clips:
                if not isinstance(clip, dict):
                    raise Refused("A nested clip is not an object")
                _need(clip, "source", str), _need(clip, "start_frame", int), _need(clip, "end_frame", int)
                if not 0 <= clip["start_frame"] < clip["end_frame"]:
                    raise Refused("A nested clip has an empty or negative range")
            _need(place, "track", int), _need(place, "record_frame", int)
        elif kind == "marker.delete":
            _need(op, "timeline", str), _need(op, "custom_data", str)
            if _need(op, "frame", int) < 0:
                raise Refused("marker.delete: frame is negative")
        elif kind == "timeline.delete":
            _need(op, "timeline", str)
            if not _need(op, "stamp", str).startswith("t6t_"):
                raise Refused("timeline.delete: stamp must be a t6t_ stamp")
            if "place" not in op:
                raise Refused("timeline.delete: place is missing (use null for none)")
            if op["place"] is not None:
                place = _need(op, "place", dict)
                if set(place) != {"track", "record_frame"}:
                    raise Refused("timeline.delete: place must be {track, record_frame} or null")
                _need(place, "track", int), _need(place, "record_frame", int)
        elif kind == "timeline.stamp":
            _need(op, "timeline", str)
            if not _need(op, "stamp", str).startswith("t6t_"):
                raise Refused("timeline.stamp: stamp must be a t6t_ stamp")
            if "replaces" not in op or "canonical" not in op:
                raise Refused("timeline.stamp: replaces and canonical must be given (null for none)")
            if op["replaces"] is not None and not _need(op, "replaces", str).startswith("t6t_"):
                raise Refused("timeline.stamp: replaces must be a t6t_ stamp or null")
            if op["canonical"] is not None:
                _need(op, "canonical", str)
        elif kind == "timeline.import":
            _need(op, "file", str), _need(op, "main", str)
            names, expect = _need(op, "names", list), _need(op, "expect", list)
            if not names or any(not isinstance(n, str) or not n.strip() for n in names) or len(set(names)) != len(names):
                raise Refused("timeline.import: names must be a list of distinct, non-empty text")
            for item in expect:
                if not isinstance(item, dict):
                    raise Refused("timeline.import: an expect entry is not an object")
                _need(item, "name", str), _need(item, "start_timecode", str)
                if not isinstance(item.get("markers"), list) or any(isinstance(m, bool) or not isinstance(m, int) for m in item["markers"]):
                    raise Refused("timeline.import: expect markers must be a list of integer offsets")
            if sorted(str(i["name"]) for i in expect) != sorted(names):
                raise Refused("timeline.import: expect must hold exactly the timelines in names")
        else:
            raise Refused(f"Unknown operation {kind!r}")
    return operations


def apply_one(session: Session, op: dict[str, Any]) -> None:
    kind = op["op"]
    if kind == "marker.add":
        timeline = session.find_timeline(op["timeline"])
        if not timeline.AddMarker(op["frame"], op["color"], op["name"], op["note"], op["duration"], op["custom_data"]):
            raise RuntimeError(f"Resolve did not add the marker at frame {op['frame']} on {op['timeline']!r} (the frame may already hold one)")
    elif kind == "timeline.set_start_timecode":
        try:
            if not session.find_timeline(op["timeline"]).SetStartTimecode(op["timecode"]):
                raise RuntimeError(f"Resolve did not set the start timecode of {op['timeline']!r}")
        finally:
            session.restore_main()  # SetStartTimecode leaves its timeline current
    elif kind == "timeline.rename":
        _rename(session, op)
    elif kind == "marker.delete":
        _marker_delete(session, op)
    elif kind == "timeline.delete":
        _timeline_delete(session, op)
    elif kind == "timeline.import":
        _timeline_import(session, op)
    elif kind == "timeline.stamp":
        _timeline_stamp(session, op)
    else:
        _create_nested(session, op)


def _rename(session: Session, op: dict[str, Any]) -> None:
    """Fresh lookup by name every time (handles from an earlier operation may be stale); the new name must be free, read back after."""
    old, new = op["timeline"], op["name"]
    timeline = session.find_timeline(old)
    if any(t.GetName() == new for t in session.timelines()):
        raise RuntimeError(f"Resolve already has a timeline named {new!r}; {old!r} was not renamed")
    try:
        if not timeline.SetName(new) or session.find_timeline(new).GetName() != new:
            raise RuntimeError(f"Resolve did not rename {old!r} to {new!r}")
        if old == session.main_name:
            session.main_name = new
    finally:
        session.restore_main()


def _markers(timeline: Any) -> dict[int, dict[str, Any]]:
    return {int(frame): marker for frame, marker in (timeline.GetMarkers() or {}).items()}


def _marker_delete(session: Session, op: dict[str, Any]) -> None:
    """Deletes the marker at the offset only when it is the one asked for (its customData); a user marker is never touched."""
    timeline = session.find_timeline(op["timeline"])
    marker = _markers(timeline).get(op["frame"])
    if marker is None or str(marker.get("customData") or "") != op["custom_data"]:
        raise RuntimeError(f"{op['timeline']!r} holds no marker with that customData at frame {op['frame']}; nothing was deleted")
    if not timeline.DeleteMarkerAtFrame(op["frame"]):
        raise RuntimeError(f"Resolve did not delete the marker at frame {op['frame']} on {op['timeline']!r}")


def _timeline_delete(session: Session, op: dict[str, Any]) -> None:
    """Stamp first, main never; then the placement on the main timeline (its handles are valid only while main is current), then the timeline."""
    name, place = op["timeline"], op["place"]
    if name == session.main_name:
        raise RuntimeError(f"{name!r} is the main timeline; it is never deleted")
    timeline = session.find_timeline(name)
    stamp = str((_markers(timeline).get(STAMP_FRAME) or {}).get("customData") or "")
    if stamp != op["stamp"]:
        raise RuntimeError(f"The frame-0 marker of {name!r} is not the stamp {op['stamp']!r}; the timeline was not deleted")
    try:
        if place is not None:
            if not session.restore_main():
                raise RuntimeError("Resolve could not make the main timeline current")
            main = session.find_timeline(session.main_name)
            items = main.GetItemListInTrack("video", place["track"]) or []
            found = [i for i in items if i.GetName() == name and i.GetStart() == place["record_frame"]]
            if len(found) != 1:
                raise RuntimeError(f"{len(found)} items named {name!r} at track {place['track']}, frame {place['record_frame']}; nothing was deleted")
            if not main.DeleteClips(found, False):
                raise RuntimeError(f"Resolve did not remove {name!r} from {session.main_name!r}")
        if not session.pool.DeleteTimelines([session.find_timeline(name)]):
            raise RuntimeError(f"Resolve did not delete the timeline {name!r}")
    finally:
        session.restore_main()


def first_frame_stamp(timeline: Any) -> tuple[bool, str | None]:
    """Whether the first frame holds a marker, and the stamp in it, read both ways (#579 rule 4): `GetMarkers()` and `GetMarkerCustomData`.
    In a read-only session `GetMarkerCustomData` answers None while `GetMarkers()` still holds the stamp, so a None is never "no stamp"."""
    marker = _markers(timeline).get(STAMP_FRAME)
    listed = str((marker or {}).get("customData") or "") or None
    direct = str(timeline.GetMarkerCustomData(STAMP_FRAME) or "") or None
    if listed and direct and listed != direct:
        raise RuntimeError(f"The first-frame marker reads {listed!r} and {direct!r}; nothing was written")
    return marker is not None or direct is not None, listed or direct


def _timeline_stamp(session: Session, op: dict[str, Any]) -> None:
    """T6's stamp rules (once the legacy worker's), on the project open in this session only (never `LoadProject`, #579 rule 1). The timeline is named
    by name or unique id; the canonical Timeline is never the target; a stamp on another timeline is refused; a first-frame marker without
    a stamp is never changed; only a duplicate is re-stamped (`replaces`); no marker is ever deleted. Read back both ways, then saved."""
    if session.manager.GetCurrentDatabase() is None:  # a read-only session: writes look fine but are never saved (#579 rule 3)
        raise RuntimeError("Resolve has the project open read-only; nothing was written")
    stamp, replaces, canonical = op["stamp"], op["replaces"], op["canonical"]
    seen = [(t, str(t.GetName()), str(t.GetUniqueId()), *first_frame_stamp(t)) for t in session.timelines()]
    matches = [s for s in seen if op["timeline"] in (s[1], s[2])]
    if not matches:
        raise RuntimeError("No timeline of that name or Resolve ID in the Resolve project")
    if len(matches) > 1:
        raise RuntimeError("More than one timeline of that name; give its Resolve ID")
    target, _, uuid, marked, current = matches[0]
    if canonical is not None and uuid == canonical:
        raise RuntimeError("That is the canonical Timeline; T6 does not re-stamp it")
    others = [s for s in seen if s[2] != uuid]
    if any(s[4] == stamp for s in others):
        raise RuntimeError("The stamp is already on another timeline of the Resolve project")
    if current == stamp:
        return
    if current is None:
        if marked:
            raise RuntimeError("The first frame has a marker without a stamp; T6 does not change it")
        written = target.AddMarker(STAMP_FRAME, "Blue", "T6", "T6 Timeline stamp", 1, stamp)
    elif replaces is None or current != replaces:
        raise RuntimeError("The timeline carries a different stamp")
    elif not any(s[4] == replaces for s in others):
        raise RuntimeError("Only a duplicate is re-stamped; no other timeline carries that stamp")
    else:
        written = target.UpdateMarkerCustomData(STAMP_FRAME, stamp)
    if not written:
        raise RuntimeError("Resolve refused the marker write")
    back = (_markers(target).get(STAMP_FRAME) or {}).get("customData"), target.GetMarkerCustomData(STAMP_FRAME)
    if back != (stamp, stamp):
        raise RuntimeError(f"Read-back mismatch: the first-frame marker holds {back[0]!r} (GetMarkers) and {back[1]!r} (GetMarkerCustomData)")
    if not session.manager.SaveProject():
        raise RuntimeError("The marker was written but Resolve did not save the project")


def _timeline_import(session: Session, op: dict[str, Any]) -> None:
    """Names free, file present; exactly the asked names appear; each matches `expect`; then `main` is the main timeline again.
    Nothing is deleted on a mismatch: the job stops and the imported timelines stay for a person to look at."""
    names, main = op["names"], op["main"]
    taken = [n for n in names if any(t.GetName() == n for t in session.timelines())]
    if taken:
        raise RuntimeError(f"Timeline names already taken, nothing was imported: {taken}")
    if not os.path.isfile(op["file"]):
        raise RuntimeError(f"The .drt {op['file']!r} does not exist; nothing was imported")
    before = {t.GetName() for t in session.timelines()}
    try:
        if not session.pool.ImportTimelineFromFile(op["file"]):
            raise RuntimeError(f"Resolve did not import {op['file']!r}")
        added = {t.GetName() for t in session.timelines()} - before
        if added != set(names):
            raise RuntimeError(f"The import made the timelines {sorted(added)}, not {sorted(names)}")
        for want in op["expect"]:
            timeline = session.find_timeline(want["name"])
            got = (timeline.GetStartTimecode(), sorted(_markers(timeline)))
            if got != (want["start_timecode"], sorted(want["markers"])):
                raise RuntimeError(f"Imported {want['name']!r} differs from expect: start timecode and markers are {got}, "
                                   f"not {(want['start_timecode'], sorted(want['markers']))}")
        session.find_timeline(main)
        session.main_name = main
    finally:
        session.restore_main()
    if session.project.GetCurrentTimeline().GetName() != main:
        raise RuntimeError(f"Resolve could not make {main!r} the current timeline")


def _create_nested(session: Session, op: dict[str, Any]) -> None:
    name, pool = op["name"], session.pool
    nested = pool.CreateEmptyTimeline(name)  # becomes current
    if nested is None:
        raise RuntimeError(f"Resolve did not create timeline {name!r} (the name may be taken)")
    try:
        session.project.SetCurrentTimeline(nested)
        width, height = op["resolution"]["width"], op["resolution"]["height"]
        if not (nested.SetSetting("useCustomSettings", "1") and nested.SetSetting("timelineResolutionWidth", str(width))
                and nested.SetSetting("timelineResolutionHeight", str(height))):
            raise RuntimeError(f"Resolve did not set the resolution {width}x{height} on {name!r}")
        for clip in op["clips"]:
            placed = pool.AppendToTimeline([{"mediaPoolItem": session.find_clip(clip["source"]), "startFrame": clip["start_frame"], "endFrame": clip["end_frame"]}])
            if not placed:
                raise RuntimeError(f"Resolve did not append {clip['source']!r} to {name!r}")
        if not nested.SetStartTimecode(op["start_timecode"]):  # before the placement: it binds to this range
            raise RuntimeError(f"Resolve did not set the start timecode of {name!r}")
    finally:
        session.restore_main()
    placed = pool.AppendToTimeline([{"mediaPoolItem": session.find_clip(name), "trackIndex": op["place"]["track"], "recordFrame": op["place"]["record_frame"]}])
    if not placed:
        raise RuntimeError(f"Resolve did not place {name!r} on {session.main_name!r}")


def _timeline(state: dict[str, Any], name: str) -> dict[str, Any] | None:
    return next((t for t in state["timelines"] if t["name"] == name), None)


def _final(name: str, later: list[dict[str, Any]]) -> str:
    """The name a timeline called `name` now has, once the later renames have run."""
    for op in later:
        if op["op"] == "timeline.rename" and op["timeline"] == name:
            name = op["name"]
    return name


def verify(state: dict[str, Any], operations: list[dict[str, Any]], main_is_current: bool) -> dict[str, Any]:
    """Check the re-read `state` against the operations: markers, start timecodes, names, and for each placement left and right offsets 0."""
    checks: list[dict[str, Any]] = [{"check": "main timeline current", "ok": main_is_current}]
    for n, op in enumerate(operations):
        kind, later = op["op"], operations[n + 1:]
        if kind == "marker.add":
            tl = _timeline(state, _final(op["timeline"], later))
            marker = (tl or {"markers": {}})["markers"].get(str(op["frame"]))
            ok = bool(marker) and marker["name"] == op["name"] and marker["note"] == op["note"] and marker.get("customData", "") == op["custom_data"]
            checks.append({"op": n, "check": "marker", "ok": ok})
        elif kind == "timeline.set_start_timecode":
            tl = _timeline(state, _final(op["timeline"], later))
            checks.append({"op": n, "check": "start timecode", "ok": tl is not None and tl["start_timecode"] == op["timecode"]})
        elif kind == "timeline.rename":
            taken_later = {o.get("name") for o in later if o["op"] in ("timeline.rename", "timeline.create_nested")} | \
                          {x for o in later if o["op"] == "timeline.import" for x in o["names"]}
            ok = _timeline(state, _final(op["name"], later)) is not None and (_timeline(state, op["timeline"]) is None or op["timeline"] in taken_later)
            checks.append({"op": n, "check": "renamed", "ok": ok})
        elif kind == "marker.delete":
            tl = _timeline(state, _final(op["timeline"], later))
            marker = (tl or {"markers": {}})["markers"].get(str(op["frame"]))
            checks.append({"op": n, "check": "marker deleted", "ok": tl is not None and (marker is None or marker.get("customData", "") != op["custom_data"])})
        elif kind == "timeline.delete":
            recreated = {o.get("name") for o in later if o["op"] in ("timeline.rename", "timeline.create_nested", "timeline.import")} | \
                        {x for o in later if o["op"] == "timeline.import" for x in o["names"]}
            gone = _timeline(state, _final(op["timeline"], later)) is None or op["timeline"] in recreated
            place = op["place"]
            main = _timeline(state, state["main"])
            unplaced = place is None or not any(i["name"] == op["timeline"] and i["start"] == place["record_frame"]
                                                for i in (main or {"tracks": {}})["tracks"].get(str(place["track"]), []))
            checks.append({"op": n, "check": "timeline deleted", "ok": gone and unplaced})
        elif kind == "timeline.stamp":  # found by its stamp, never by name or unique id (#579 rule 6): on exactly one timeline
            carriers = [t for t in state["timelines"] if str((t["markers"].get(str(STAMP_FRAME)) or {}).get("customData") or "") == op["stamp"]]
            check: dict[str, Any] = {"op": n, "check": "stamp", "ok": len(carriers) == 1}
            if len(carriers) == 1:
                check.update(timeline=carriers[0]["name"], uuid=carriers[0].get("uuid"))
            checks.append(check)
        elif kind == "timeline.import":
            ok = state["main"] == op["main"]
            for want in op["expect"]:
                tl = _timeline(state, _final(want["name"], later))
                ok = ok and tl is not None and tl["start_timecode"] == want["start_timecode"] and sorted(int(k) for k in tl["markers"]) == sorted(want["markers"])
            checks.append({"op": n, "check": "imported timelines match expect", "ok": ok})
        else:
            final = _final(op["name"], later)
            tl = _timeline(state, final)
            res = op["resolution"]
            checks.append({"op": n, "check": "nested resolution", "ok": tl is not None and tl.get("resolution") == f"{res['width']}x{res['height']}"})
            checks.append({"op": n, "check": "nested name and start timecode", "ok": tl is not None and tl["start_timecode"] == op["start_timecode"]})
            main = _timeline(state, state["main"])
            place = op["place"]
            expected = sum(c["end_frame"] - c["start_frame"] for c in op["clips"]) - SPARE
            items = [i for i in (main or {"tracks": {}})["tracks"].get(str(place["track"]), []) if i["name"] == final and i["start"] == place["record_frame"]]
            item = items[0] if len(items) == 1 else None
            checks.append({"op": n, "check": "placement offsets 0 and 0", "ok": item is not None and item["left_offset"] == 0 and item["right_offset"] == 0})
            checks.append({"op": n, "check": "placement duration", "ok": item is not None and item["duration"] == expected})
    return {"ok": all(c["ok"] for c in checks), "checks": checks}
