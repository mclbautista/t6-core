"""vfxprep rules: shot naming, category rules, the marker note format and the rename sheet codec.

Pure: no adapters, no I/O, no Resolve. The verbs and jobs that use these rules live elsewhere.
"""

from t6.vfxprep_rules.categories import RULES, Categorization, categorize
from t6.vfxprep_rules.naming import shot_name, slug
from t6.vfxprep_rules.note import Note, NoteError, format_note, parse_note
from t6.vfxprep_rules.sheet import SheetError, decode_row, decode_sheet, encode_name, encode_sheet

__all__ = [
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
