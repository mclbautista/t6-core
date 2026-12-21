"""One test per measured fact the fake Resolve models (spec #771, resolve-automation docs/Frozen learnings 2026-11-25.md), plus a check
that the fake refuses what it does not model (moved from resolve-automation, #860)."""
from __future__ import annotations

import unittest
from typing import Any

from t6.apps.agent.fake_resolve import FakeResolve, FakeResolveError, frames_to_tc, tc_to_frames


def pool_clip(resolve: Any, name: str) -> Any:
    mp = resolve.GetProjectManager().GetCurrentProject().GetMediaPool()
    stack = [mp.GetRootFolder()]
    while stack:
        f = stack.pop()
        for c in f.GetClipList():
            if c.GetName() == name:
                return c
        stack.extend(f.GetSubFolderList())
    raise AssertionError("no pool clip %s" % name)


def make_unit(resolve: Any, name: str, dur: int, start_tc: str, spare: int = 1) -> tuple[Any, Any]:
    """The proven flow of make_nested_units.py: nested timeline with `dur + spare` source frames, start timecode set, main made current
    again. Returns (nested, pool clip)."""
    p = resolve.GetProjectManager().GetCurrentProject()
    main = p.GetCurrentTimeline()
    mp = p.GetMediaPool()
    nest = mp.CreateEmptyTimeline(name)
    p.SetCurrentTimeline(nest)
    assert mp.AppendToTimeline([{"mediaPoolItem": pool_clip(resolve, "A001.mxf"), "startFrame": 10, "endFrame": 10 + dur + spare}])
    assert nest.SetStartTimecode(start_tc)
    p.SetCurrentTimeline(main)
    return nest, pool_clip(resolve, name)


class FakeResolveTests(unittest.TestCase):
    def setUp(self) -> None:
        self.host = FakeResolve(main_timeline="MAIN", main_start_tc="01:00:00:00")
        self.host.add_source_clip("A001.mxf", frames=500)

    def resolve(self) -> Any:
        return self.host.connect()

    # 1: two connections
    def test_objects_from_two_connections_cannot_mix(self) -> None:
        a, b = self.resolve(), self.resolve()
        pa = a.GetProjectManager().GetCurrentProject()
        pb = b.GetProjectManager().GetCurrentProject()
        clip_from_b = pool_clip(b, "A001.mxf")
        # AppendToTimeline returns None, silently, and nothing is placed
        self.assertIsNone(pa.GetMediaPool().AppendToTimeline([{"mediaPoolItem": clip_from_b}]))
        self.assertEqual(pa.GetCurrentTimeline().GetItemListInTrack("video", 1), [])
        # the same call with an object from its own connection works
        self.assertTrue(pa.GetMediaPool().AppendToTimeline([{"mediaPoolItem": pool_clip(a, "A001.mxf")}]))
        # other calls are outside the measurements: the fake refuses instead of guessing
        with self.assertRaises(FakeResolveError):
            pa.SetCurrentTimeline(pb.GetCurrentTimeline())

    # 2: stale handles
    def test_item_handles_go_stale_when_another_timeline_becomes_current(self) -> None:
        r = self.resolve()
        p = r.GetProjectManager().GetCurrentProject()
        main, mp = p.GetCurrentTimeline(), p.GetMediaPool()
        mp.AppendToTimeline([{"mediaPoolItem": pool_clip(r, "A001.mxf"), "startFrame": 0, "endFrame": 24}])
        item = main.GetItemListInTrack("video", 1)[0]
        self.assertEqual((item.GetStart(), item.GetDuration()), (tc_to_frames("01:00:00:00", 23.976), 24))
        other = mp.CreateEmptyTimeline("OTHER")          # becomes current
        self.assertEqual((item.GetStart(), item.GetDuration(), item.GetLeftOffset()), (None, None, None))
        p.SetCurrentTimeline(main)                       # back again: the old handle stays stale
        self.assertIsNone(item.GetStart())
        self.assertEqual(main.GetItemListInTrack("video", 1)[0].GetDuration(), 24)   # a fresh handle works
        self.assertEqual(other.GetName(), "OTHER")

    # 3: SetStartTimecode leaves another current
    def test_set_start_timecode_leaves_that_timeline_current(self) -> None:
        p = self.resolve().GetProjectManager().GetCurrentProject()
        main = p.GetCurrentTimeline()
        nest = p.GetMediaPool().CreateEmptyTimeline("NEST")
        p.SetCurrentTimeline(main)
        self.assertEqual(p.GetCurrentTimeline().GetName(), "MAIN")
        self.assertIs(nest.SetStartTimecode("01:00:10:00"), True)
        self.assertEqual(p.GetCurrentTimeline().GetName(), "NEST")     # the main timeline is NOT current any more
        self.assertEqual(nest.GetStartTimecode(), "01:00:10:00")
        p.SetCurrentTimeline(main)                                    # the fix scripts apply, in a finally
        self.assertEqual(p.GetCurrentTimeline().GetName(), "MAIN")

    # 4: placement binds to the timecode range
    def test_placement_binds_to_nested_timecode_range_when_made(self) -> None:
        r = self.resolve()
        p = r.GetProjectManager().GetCurrentProject()
        main, mp = p.GetCurrentTimeline(), p.GetMediaPool()
        nest, nclip = make_unit(r, "WED_0010_PL01", 48, "01:00:20:00")
        record = main.GetStartFrame() + 480
        # set the start timecode first, then place: online
        self.assertTrue(mp.AppendToTimeline([{"mediaPoolItem": nclip, "trackIndex": 1, "recordFrame": record, "mediaType": 1}]))
        self.assertEqual(self.host.offline_items("MAIN"), [])
        # changing the start timecode afterwards leaves the placement offline
        nest.SetStartTimecode("01:01:00:00")
        p.SetCurrentTimeline(main)
        self.assertEqual(self.host.offline_items("MAIN"), [(1, record)])
        # the API cannot say so: the item still reads normally
        item = main.GetItemListInTrack("video", 1)[0]
        self.assertEqual((item.GetName(), item.GetDuration()), ("WED_0010_PL01", 48))
        # re-placing in the same step (delete, then place) binds to the new range
        main.DeleteClips([item], False)
        self.assertTrue(mp.AppendToTimeline([{"mediaPoolItem": nclip, "trackIndex": 1, "recordFrame": record, "mediaType": 1}]))
        self.assertEqual(self.host.offline_items("MAIN"), [])

    # 5: one frame short
    def test_nested_timeline_plays_one_frame_shorter_than_its_content(self) -> None:
        r = self.resolve()
        p = r.GetProjectManager().GetCurrentProject()
        main, mp = p.GetCurrentTimeline(), p.GetMediaPool()
        # without a spare frame the placed clip loses the last content frame
        nest, nclip = make_unit(r, "NOSPARE", 48, "01:00:00:00", spare=0)
        self.assertEqual(nest.GetEndFrame() - nest.GetStartFrame(), 48)
        mp.AppendToTimeline([{"mediaPoolItem": nclip, "trackIndex": 1, "recordFrame": main.GetStartFrame()}])
        self.assertEqual(main.GetItemListInTrack("video", 1)[0].GetDuration(), 47)
        # one spare source frame: placed whole, duration = the wanted 48, offsets 0 and 0
        nest2, nclip2 = make_unit(r, "SPARE", 48, "01:00:10:00", spare=1)
        self.assertEqual(nest2.GetEndFrame() - nest2.GetStartFrame(), 49)
        mp.AppendToTimeline([{"mediaPoolItem": nclip2, "trackIndex": 2, "recordFrame": main.GetStartFrame() + 240}])
        item = main.GetItemListInTrack("video", 2)[0]
        self.assertEqual((item.GetDuration(), item.GetLeftOffset(), item.GetRightOffset()), (48, 0, 0))

    # 6: endFrame exclusive
    def test_append_end_frame_is_exclusive(self) -> None:
        r = self.resolve()
        p = r.GetProjectManager().GetCurrentProject()
        main, mp = p.GetCurrentTimeline(), p.GetMediaPool()
        mp.AppendToTimeline([{"mediaPoolItem": pool_clip(r, "A001.mxf"), "startFrame": 10, "endFrame": 20}])
        it = main.GetItemListInTrack("video", 1)[0]
        self.assertEqual(it.GetDuration(), 10)                      # 10..19, not 10..20
        self.assertEqual((it.GetLeftOffset(), it.GetRightOffset()), (10, 480))
        self.assertEqual(it.GetEnd() - it.GetStart(), 10)
        self.assertEqual(main.GetEndFrame(), main.GetStartFrame() + 10)      # timeline end is exclusive too
        with self.assertRaises(FakeResolveError):                  # past the clip is an error in the fake
            mp.AppendToTimeline([{"mediaPoolItem": pool_clip(r, "A001.mxf"), "startFrame": 0, "endFrame": 501}])

    # 7: compound clips
    def test_compound_clip_uses_timeline_resolution_and_outlives_its_timeline(self) -> None:
        r = self.resolve()
        p = r.GetProjectManager().GetCurrentProject()
        main, mp = p.GetCurrentTimeline(), p.GetMediaPool()
        src = pool_clip(r, "A001.mxf")
        self.assertEqual(src.GetClipProperty("Resolution"), "5792x3056")
        scratch = mp.CreateEmptyTimeline("SCRATCH")
        p.SetCurrentTimeline(scratch)
        mp.AppendToTimeline([{"mediaPoolItem": src, "startFrame": 0, "endFrame": 24}])
        item = scratch.GetItemListInTrack("video", 1)[0]
        self.assertIsNotNone(scratch.CreateCompoundClip([item], {"name": "CC1"}))
        self.assertEqual(pool_clip(r, "CC1").GetClipProperty("Resolution"), "1920x1080")       # timeline resolution, not the source's
        # a nested timeline can carry the source resolution instead
        nest = mp.CreateEmptyTimeline("NEST")
        nest.SetSetting("useCustomSettings", "1")
        nest.SetSetting("timelineResolutionWidth", 5792)
        nest.SetSetting("timelineResolutionHeight", 3056)
        self.assertEqual(nest.GetSetting("timelineResolutionWidth"), "5792")
        p.SetCurrentTimeline(main)
        self.assertIs(mp.DeleteTimelines([scratch, nest]), True)
        names = self.host.clip_names()
        self.assertIn("CC1", names)                                        # compound clip left in the pool
        self.assertNotIn("SCRATCH", names)                                 # timeline entries are gone
        self.assertNotIn("NEST", names)

    # 8: markers
    def test_one_marker_per_frame_keyed_by_int_offsets(self) -> None:
        main = self.resolve().GetProjectManager().GetCurrentProject().GetCurrentTimeline()
        self.assertIs(main.AddMarker(120, "Red", "WED_0010", "note", 1, '{"t6": "t6f_x"}'), True)
        self.assertIs(main.AddMarker(120, "Blue", "other", "note2", 1, ""), False)     # same frame: refused
        self.assertIs(main.AddMarker(121, "Blue", "other", "note2", 1, ""), True)
        markers = main.GetMarkers()
        self.assertEqual(list(markers), [120, 121])
        self.assertEqual((markers[120]["name"], markers[120]["customData"]), ("WED_0010", '{"t6": "t6f_x"}'))
        self.assertIs(main.DeleteMarkerAtFrame(120), True)
        self.assertIs(main.DeleteMarkerAtFrame(120), False)
        self.assertIs(main.AddMarker(120, "Green", "again", "", 1, ""), True)

    # support
    def test_timecode_helpers_round_trip_at_23_976(self) -> None:
        self.assertEqual(tc_to_frames("01:00:00:00", 23.976), 86400)
        self.assertEqual(frames_to_tc(86400 + 25, 23.976), "01:00:01:01")

    def test_start_timecode_moves_items_with_the_timeline(self) -> None:
        r = self.resolve()
        p = r.GetProjectManager().GetCurrentProject()
        main, mp = p.GetCurrentTimeline(), p.GetMediaPool()
        mp.AppendToTimeline([{"mediaPoolItem": pool_clip(r, "A001.mxf"), "startFrame": 0, "endFrame": 24, "recordFrame": main.GetStartFrame() + 48}])
        main.SetStartTimecode("02:00:00:00")
        self.assertEqual(main.GetItemListInTrack("video", 1)[0].GetStart(), tc_to_frames("02:00:00:00", 23.976) + 48)

    def test_fake_refuses_unmeasured_placement(self) -> None:
        r = self.resolve()
        nest, nclip = make_unit(r, "N", 24, "01:00:00:00")
        with self.assertRaises(FakeResolveError):
            r.GetProjectManager().GetCurrentProject().GetMediaPool().AppendToTimeline([{"mediaPoolItem": nclip, "startFrame": 0, "endFrame": 25}])

    def test_timeline_resolution_needs_custom_settings_first(self) -> None:
        """make_nested_units.py set useCustomSettings first, then width and height (measured on the real run)."""
        nest = self.resolve().GetProjectManager().GetCurrentProject().GetMediaPool().CreateEmptyTimeline("N")
        self.assertEqual(nest.GetSetting("useCustomSettings"), "0")
        with self.assertRaises(FakeResolveError):                      # not measured without it, so the fake does not guess
            nest.SetSetting("timelineResolutionWidth", 5792)
        self.assertIs(nest.SetSetting("useCustomSettings", "1"), True)
        nest.SetSetting("timelineResolutionWidth", 5792)
        nest.SetSetting("timelineResolutionHeight", 3056)
        self.assertEqual((nest.GetSetting("timelineResolutionWidth"), nest.GetSetting("timelineResolutionHeight")), ("5792", "3056"))
        self.assertEqual(nest.GetSetting("useCustomSettings"), "1")

    def test_set_name_renames_the_timeline_and_its_pool_clip(self) -> None:
        p = self.resolve().GetProjectManager().GetCurrentProject()
        nest = p.GetMediaPool().CreateEmptyTimeline("N")
        self.assertIs(nest.SetName("M"), True)
        self.assertEqual(nest.GetName(), "M")
        self.assertIn("M", self.host.clip_names())
        self.assertNotIn("N", self.host.clip_names())
        p.GetMediaPool().CreateEmptyTimeline("N2")
        for bad in ("N2", ""):                                         # what the real API does with a taken or empty name is not measured
            with self.assertRaises(FakeResolveError):
                nest.SetName(bad)
        self.assertEqual(nest.GetName(), "M")

    def test_closed_resolve_gives_no_connection_and_no_project_gives_none(self) -> None:
        """DaVinciResolveScript.scriptapp returns None when Resolve is not running."""
        self.host.project_open = False
        self.assertIsNone(self.resolve().GetProjectManager().GetCurrentProject())
        self.host.running = False
        self.assertIsNone(self.host.scriptapp())
        with self.assertRaises(FakeResolveError):
            self.host.connect()


if __name__ == "__main__":
    unittest.main()
