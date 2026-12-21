"""vfxprep rules: shot naming, category rules, the marker note format and the rename sheet codec.

Pure: no adapters, no I/O, no Resolve. The verbs and jobs that use these rules live elsewhere.
"""

from t6.deliverables.vfxprep.rules.categories import RULES, Categorization, categorize
from t6.deliverables.vfxprep.rules.export import (FULL_HEADER, RENAME_TAB, TRACKER_HEADER, TRACKER_TAB, full_csv, rename_csv, rename_pairs, rename_tab_rows,
                                     rows_to_csv, tracker_rows)
from t6.deliverables.vfxprep.rules.naming import shot_name, slug
from t6.deliverables.vfxprep.rules.note import Note, NoteError, format_note, parse_note
from t6.deliverables.vfxprep.rules.sheet import SheetError, decode_row, decode_sheet, encode_name, encode_sheet

__all__ = [
    "FULL_HEADER",
    "RENAME_TAB",
    "TRACKER_HEADER",
    "TRACKER_TAB",
    "full_csv",
    "rename_csv",
    "rename_pairs",
    "rename_tab_rows",
    "rows_to_csv",
    "tracker_rows",
    "RULES",
    "Categorization",
    "Note",
    "NoteError",
    "SheetError",
    "categorize",
    "decode_row",
    "decode_sheet",
    "encode_name",
    "encode_sheet",
    "format_note",
    "parse_note",
    "shot_name",
    "slug",
]
