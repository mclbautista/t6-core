"""Read the Resolve project into the state the API fingerprints. Deterministic; changes nothing but the current timeline
(and puts it back)."""
from __future__ import annotations

from typing import Any

from .session import Session


def read_state(session: Session) -> dict[str, Any]:
    timelines = []
    try:
        for tl in session.timelines():
            session.project.SetCurrentTimeline(tl)  # item handles belong to the current timeline; read values before the next switch
            tracks: dict[str, list[dict[str, Any]]] = {}
            for index in range(1, int(tl.GetTrackCount("video")) + 1):
                tracks[str(index)] = [{"name": i.GetName(), "start": i.GetStart(), "end": i.GetEnd(), "duration": i.GetDuration(),
                                       "left_offset": i.GetLeftOffset(), "right_offset": i.GetRightOffset()}
                                      for i in tl.GetItemListInTrack("video", index) or []]
            timelines.append({"name": tl.GetName(), "uuid": tl.GetUniqueId(), "start_frame": tl.GetStartFrame(), "start_timecode": tl.GetStartTimecode(),
                              "resolution": "%sx%s" % (tl.GetSetting("timelineResolutionWidth"), tl.GetSetting("timelineResolutionHeight")),
                              "markers": {str(frame): dict(marker) for frame, marker in (tl.GetMarkers() or {}).items()},
                              "tracks": tracks})
    finally:
        session.restore_main()
    pool = sorted(({"name": c.GetName(), "type": c.GetClipProperty("Type"), "frames": c.GetClipProperty("Frames"),
                    "resolution": c.GetClipProperty("Resolution")} for c in session.pool_clips()),
                  key=lambda c: (c["name"], c["type"]))
    return {"project": session.project.GetName(), "main": session.main_name, "timelines": timelines, "pool": pool}
