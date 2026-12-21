"""The export tables of a vfx_prep Package: the full CSV, the rename sheet and the tracker tab (#789).

Pure: shots in (the plain dicts of `VfxPrepStore.shots`), text and rows out. One row per plate. The stable key is in the full CSV and in the
rename sheet, so an edited sheet comes back by key (see `sheet.py`). The tracker tab is the fixed list of columns a vendor expects; t6 writes
it only into the Google Sheet it made itself, never into a show's own tracker.
"""

from __future__ import annotations

import csv
import io
import json
from collections.abc import Mapping, Sequence
from typing import Any

from t6.deliverables.vfxprep.rules.sheet import HEADER, encode_name

FULL_HEADER = ["shot_id", "shot_code", "category", "task", "state", "record_in", "record_out", "marker_frame", "graphic_index", "track_name",
               "timeline_id", "timeline_name", "ocf", "source_in", "source_out", "resolution", "camera", "source_clips", "stable_key"]
TRACKER_HEADER = ["shot code", "category", "task", "plates", "record in", "record out", "OCF", "source in", "source out", "timeline name"]
RENAME_TAB = "rename"
TRACKER_TAB = "tracker"

_Shot = Mapping[str, Any]


def _text(value: object) -> str:
    return "" if value is None else str(value)


def _rows(shots: Sequence[_Shot]) -> list[tuple[_Shot, Mapping[str, Any] | None]]:
    """(shot, plate) pairs in shot order, then track order; a shot with no plate has one row with no plate."""
    pairs: list[tuple[_Shot, Mapping[str, Any] | None]] = []
    for shot in shots:
        plates = shot.get("plates") or [None]
        pairs.extend((shot, plate) for plate in plates)
    return pairs


def _csv(rows: Sequence[Sequence[str]]) -> str:
    out = io.StringIO()
    csv.writer(out, lineterminator="\n").writerows(rows)
    return out.getvalue()


def full_rows(shots: Sequence[_Shot]) -> list[list[str]]:
    rows = [FULL_HEADER]
    for shot, plate in _rows(shots):
        plate = plate or {}
        rows.append([_text(shot.get(k)) for k in ("id", "code", "category", "task", "state", "record_in", "record_out", "marker_frame", "graphic_index")]
                    + [_text(plate.get(k)) for k in ("track_name", "timeline_id", "timeline_name", "ocf", "source_in", "source_out", "resolution", "camera")]
                    + [json.dumps(plate.get("source_clips") or [], separators=(",", ":")), _text(plate.get("stable_key"))])
    return rows


def full_csv(shots: Sequence[_Shot]) -> str:
    return _csv(full_rows(shots))


def rename_pairs(shots: Sequence[_Shot]) -> list[tuple[str, str]]:
    """(timeline name, stable key) of every plate."""
    return [(str(plate["timeline_name"]), str(plate["stable_key"])) for _, plate in _rows(shots) if plate]


def rename_csv(shots: Sequence[_Shot]) -> str:
    """The rename sheet CSV: `name` with "_" written as ",", and `stable_key` (the codec of `sheet.py`)."""
    from t6.deliverables.vfxprep.rules.sheet import encode_sheet
    return encode_sheet(rename_pairs(shots))


def rename_tab_rows(shots: Sequence[_Shot]) -> list[list[str]]:
    """The Google Sheet rename tab: the header, then per plate one cell per name part and the stable key as the last cell.

    Rows are as long as their names (a name with no task has one part less); `sheet.decode_row` reads the last cell as the key."""
    return [list(HEADER)] + [encode_name(name).split(",") + [key] for name, key in rename_pairs(shots)]


def tracker_rows(shots: Sequence[_Shot]) -> list[list[str]]:
    rows = [TRACKER_HEADER]
    for shot, plate in _rows(shots):
        plate = plate or {}
        rows.append([_text(shot.get("code")), _text(shot.get("category")), _text(shot.get("task")), _text(plate.get("track_name")),
                     _text(shot.get("record_in")), _text(shot.get("record_out")), _text(plate.get("ocf")), _text(plate.get("source_in")),
                     _text(plate.get("source_out")), _text(plate.get("timeline_name"))])
    return rows


def rows_to_csv(rows: Sequence[Sequence[str]]) -> str:
    """CSV text of rows read from a Sheet tab, for `sheet.decode_sheet`. Cells are text; short rows stay short."""
    return _csv(rows)
