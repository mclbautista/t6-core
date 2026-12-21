"""The `premiere.probe` handler (resolve-automation#3, moved in #860): read-only, report {premiere_version, structure, xml}."""
from __future__ import annotations

import datetime as dt
import tempfile
import unittest
from pathlib import Path
from typing import Any

from t6.apps.agent.premiere_probe import READ_ONLY_TOOLS, ProbeFailed, probe

NOW = dt.datetime(2026, 12, 1, 9, 30, 5, tzinfo=dt.timezone.utc)


class FakePremiere:
    """A Premiere MCP stand-in: answers read tools, records every call, writes the XML export like Premiere would."""

    def __init__(self, *, connected: bool = True, clips_per_track: int = 2, xml: str = "<xmeml/>", fail_export: bool = False,
                 active_sequence: bool = True) -> None:
        self.connected, self.xml, self.fail_export, self.active_sequence = connected, xml, fail_export, active_sequence
        self.tracks = {("video", 1): clips_per_track, ("video", 2): clips_per_track, ("audio", 1): 1}
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.exports: list[tuple[str, str]] = []

    def call(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((tool, dict(arguments)))
        if tool == "verify_premiere_connection":
            return {"connected": self.connected}
        if tool == "inspect_project_uxp":
            sequence = {"id": "seq-1", "name": "WED FTR_1125", "tracks": [{"kind": k, "index": i} for k, i in self.tracks]}
            return {"name": "WED_VFX", "premiere_version": "25.6.1", "active_sequence": sequence if self.active_sequence else None}
        if tool == "inspect_sequence_structure_uxp":
            assert arguments["max_items"] <= 512
            kind, index = arguments["track_kind"], arguments["track_index"]
            n = self.tracks[(kind, index)]
            return {"kind": kind, "index": index, "clips": [{"name": f"{kind[0]}{index}_{i}", "start": i * 24, "end": i * 24 + 24} for i in range(n)]}
        raise AssertionError(f"unexpected tool {tool}")

    def export_xml(self, sequence_id: str, path: str) -> None:
        self.exports.append((sequence_id, path))
        if self.fail_export:
            raise RuntimeError("export refused")
        Path(path).write_text(self.xml)


class ProbeTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.tmp = Path(directory.name)

    def probe(self, premiere: FakePremiere | None = None) -> tuple[FakePremiere, dict[str, Any]]:
        premiere = premiere or FakePremiere()
        return premiere, probe({"host": "edit-a", "turnover": str(self.tmp)}, premiere, now=lambda: NOW)

    def test_report_has_the_three_fields_the_api_accepts(self) -> None:
        _, report = self.probe()
        self.assertEqual(set(report), {"premiere_version", "structure", "xml"})
        self.assertEqual(report["premiere_version"], "25.6.1")
        self.assertIsInstance(report["structure"], dict)

    def test_xml_is_exported_into_the_turnover_folder_and_its_path_reported(self) -> None:
        premiere, report = self.probe()
        expected = self.tmp / "premiere-probe-20261201T093005Z.xml"
        self.assertEqual(report["xml"], str(expected))
        self.assertEqual(expected.read_text(), "<xmeml/>")
        self.assertEqual(premiere.exports, [("seq-1", str(expected))])

    def test_structure_holds_each_track_with_its_clips(self) -> None:
        _, report = self.probe()
        s = report["structure"]
        self.assertEqual(s["project"], "WED_VFX")
        self.assertEqual(s["sequence"], {"id": "seq-1", "name": "WED FTR_1125"})
        self.assertEqual([(t["kind"], t["index"], len(t["clips"])) for t in s["tracks"]], [("video", 1, 2), ("video", 2, 2), ("audio", 1, 1)])

    def test_only_read_tools_are_called(self) -> None:
        premiere, _ = self.probe()
        self.assertLessEqual({tool for tool, _ in premiere.calls}, READ_ONLY_TOOLS)
        self.assertTrue(all(not name.startswith(("add", "create", "delete", "set", "save", "import")) for name in READ_ONLY_TOOLS))

    def test_premiere_not_connected_fails_without_exporting(self) -> None:
        premiere = FakePremiere(connected=False)
        with self.assertRaisesRegex(ProbeFailed, "not connected"):
            self.probe(premiere)
        self.assertEqual(premiere.exports, [])

    def test_export_failure_fails_the_job_with_a_reason(self) -> None:
        with self.assertRaisesRegex(ProbeFailed, "export"):
            self.probe(FakePremiere(fail_export=True))

    def test_empty_export_is_a_failure(self) -> None:
        with self.assertRaisesRegex(ProbeFailed, "empty"):
            self.probe(FakePremiere(xml=""))
        self.assertEqual(list(self.tmp.iterdir()), [])  # no empty file left behind

    def test_turnover_must_be_an_existing_absolute_folder(self) -> None:
        for bad in (None, "", "relative/dir", str(self.tmp / "missing")):
            with self.assertRaisesRegex(ProbeFailed, "turnover"):
                probe({"host": "edit-a", "turnover": bad}, FakePremiere(), now=lambda: NOW)

    def test_no_active_sequence_fails(self) -> None:
        with self.assertRaisesRegex(ProbeFailed, "sequence"):
            self.probe(FakePremiere(active_sequence=False))

    def test_large_tracks_are_read_within_the_max_items_limit(self) -> None:
        # measured: inspect_sequence_structure_uxp fails above 512 clips, so the probe asks one track at a time and 512 at most
        premiere, report = self.probe(FakePremiere(clips_per_track=300))
        self.assertTrue(all(a["max_items"] <= 512 and "track_index" in a for tool, a in premiere.calls if tool == "inspect_sequence_structure_uxp"))
        self.assertEqual(len(report["structure"]["tracks"][0]["clips"]), 300)


if __name__ == "__main__":
    unittest.main()
