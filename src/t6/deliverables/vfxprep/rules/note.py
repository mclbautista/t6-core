"""The marker note: ONE writer and ONE strict parser.

One field per line, in this order:
    <description line(s)>        optional free text
    Category: <category>         present whenever there is a description
    OCF: <ocf> | Src TC In HH:MM:SS:FF Out HH:MM:SS:FF[ (clip ends early)]    or    OCF: none under this graphic
    Premiere <sequence> <track> clip #<n>      always last

The parser reads from the end: the last line must be the Premiere line, then an optional OCF line,
then an optional Category line; whatever is left is the description. Nothing is guessed: a note
that does not fit raises NoteError, so a bad note never gives a wrong value.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

_TC = r"\d\d:\d\d:\d\d:\d\d"
_PREMIERE = re.compile(r"^Premiere (\S+) (V\d+) clip #(\d+)$")
_OCF = re.compile(rf"^OCF: (?:(none under this graphic)|(\S+) \| Src TC In ({_TC}) Out ({_TC})( \(clip ends early\))?)$")
_CATEGORY = re.compile(r"^Category: (\S.*)$")


class NoteError(ValueError):
    """The note does not fit the format."""


@dataclass(frozen=True)
class Note:
    description: str | None
    category: str | None
    ocf: str | None
    src_tc_in: str | None
    src_tc_out: str | None
    clamped: bool
    has_ocf_line: bool
    sequence: str
    track: str
    clip_index: int


def format_note(note: Note) -> str:
    """The note text. Refuses a Note that parse_note could not read back."""
    if note.description and not note.category:
        raise NoteError("description without a Category line")
    if note.description is not None and not note.description:
        raise NoteError("empty description")
    if not note.has_ocf_line and (note.ocf or note.src_tc_in or note.src_tc_out or note.clamped):
        raise NoteError("OCF values without an OCF line")
    lines: list[str] = []
    if note.description:
        lines.append(note.description)
    if note.category:
        lines.append(f"Category: {note.category}")
    if note.has_ocf_line:
        if note.ocf:
            if not (note.src_tc_in and note.src_tc_out):
                raise NoteError("OCF without source timecodes")
            end = " (clip ends early)" if note.clamped else ""
            lines.append(f"OCF: {note.ocf} | Src TC In {note.src_tc_in} Out {note.src_tc_out}{end}")
        else:
            lines.append("OCF: none under this graphic")
    lines.append(f"Premiere {note.sequence} {note.track} clip #{note.clip_index}")
    text = "\n".join(lines)
    if parse_note(text) != note:
        raise NoteError("note would not read back the same")
    return text


def parse_note(text: object) -> Note:
    """Read a note from the end. Raises NoteError for anything that does not fit."""
    if not isinstance(text, str) or not text:
        raise NoteError("empty note")
    if "\r" in text:
        raise NoteError("note has a carriage return")
    lines = text.split("\n")
    premiere = _PREMIERE.match(lines.pop())
    if not premiere:
        raise NoteError("last line is not the Premiere line")
    ocf: str | None = None
    src_in = src_out = None
    clamped = has_ocf_line = False
    if lines and (match := _OCF.match(lines[-1])):
        lines.pop()
        has_ocf_line = True
        if not match.group(1):
            ocf, src_in, src_out, clamped = match.group(2), match.group(3), match.group(4), bool(match.group(5))
    category: str | None = None
    if lines and (match := _CATEGORY.match(lines[-1])):
        lines.pop()
        category = match.group(1)
    description = "\n".join(lines) or None
    if description and not category:
        raise NoteError("description without a Category line")
    return Note(
        description=description,
        category=category,
        ocf=ocf,
        src_tc_in=src_in,
        src_tc_out=src_out,
        clamped=clamped,
        has_ocf_line=has_ocf_line,
        sequence=premiere.group(1),
        track=premiere.group(2),
        clip_index=int(premiere.group(3)),
    )
