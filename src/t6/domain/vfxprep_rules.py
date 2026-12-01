"""vfxprep rules (spec #771, #782): naming, categories, the marker note and the rename sheet codec.

Pure: standard library only, no adapters, no I/O. Every function refuses what does not fit
with `VfxprepRuleError` and never repairs it.

- **Name**: `ShotID_Category_Task_Track`. The track is always last; an empty task is left out,
  so the track takes its slot (`ShotID_Category_Track`). `_` and `,` in the task become `-`.
- **Category rule**: whole words, case blind; the highest priority wins, a tie goes to the
  first rule listed. No match gives the default rule.
- **Marker note**: `<task text> | <CATEGORY> | <ShotID>`, read from the end (the text may
  hold ` | `). The human note is kept as typed; the marker's customData carries the `t6f_` ID.
- **Rename sheet row**: `[..., name, stable key]`. The name is written with `_` as `,` (the
  sheet treats `_` as formatting); the last cell is the stable key
  `main timeline | track name | record-in timecode`, the only join back to the plate.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

__all__ = [
    "CategoryRule",
    "MarkerNote",
    "StableKey",
    "VfxprepRuleError",
    "categorize",
    "clean_task",
    "decode_row",
    "encode_row",
    "format_key",
    "format_note",
    "parse_key",
    "parse_note",
    "shot_name",
]

_SEP = " | "
_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9.-]*")
_TIMECODE = re.compile(r"\d\d:\d\d:\d\d[:;]\d\d")


class VfxprepRuleError(ValueError):
    """The input does not fit the vfxprep format."""


def _token(value: str, what: str) -> str:
    if not _TOKEN.fullmatch(value):
        raise VfxprepRuleError(f"{what} {value!r} must be letters, digits, '.' or '-' with no '_' or space")
    return value


def clean_task(task: str) -> str:
    """Task text as a name part: runs of space, `_` and `,` become `-`; other odd characters go."""
    text = re.sub(r"[\s_,]+", "-", task)
    text = re.sub(r"[^\w.-]", "", text)
    return re.sub(r"-+", "-", text).strip("-")


def shot_name(shot_id: str, category: str, task: str, track: str) -> str:
    parts = [_token(shot_id, "shot ID"), _token(category, "category"), clean_task(task), _token(track, "track")]
    return "_".join(p for p in parts if p)


@dataclass(frozen=True)
class CategoryRule:
    category: str
    words: tuple[str, ...]
    priority: int
    colour: str


def categorize(text: str, rules: Iterable[CategoryRule], default: CategoryRule) -> CategoryRule:
    best: CategoryRule | None = None
    for rule in rules:
        hit = any(re.search(rf"\b{re.escape(w)}\b", text, re.IGNORECASE) for w in rule.words)
        if hit and (best is None or rule.priority > best.priority):
            best = rule
    return best or default


@dataclass(frozen=True)
class MarkerNote:
    shot_id: str
    category: str
    text: str


def _check_text(text: str) -> None:
    if text != text.strip() or "\n" in text or "\r" in text:
        raise VfxprepRuleError("note text must be one line with no leading or trailing space")


def format_note(note: MarkerNote) -> str:
    _token(note.shot_id, "shot ID")
    _token(note.category, "category")
    _check_text(note.text)
    return f"{note.text}{_SEP}{note.category}{_SEP}{note.shot_id}"


def parse_note(note: str) -> MarkerNote:
    parts = note.rsplit(_SEP, 2)
    if len(parts) != 3:
        raise VfxprepRuleError(f"marker note {note!r} is not '<text> | <CATEGORY> | <ShotID>'")
    text, category, shot_id = parts
    _check_text(text)
    return MarkerNote(_token(shot_id, "shot ID"), _token(category, "category"), text)


@dataclass(frozen=True)
class StableKey:
    main_timeline: str
    track: str
    record_in: str


def format_key(key: StableKey) -> str:
    if not key.main_timeline.strip() or key.main_timeline != key.main_timeline.strip():
        raise VfxprepRuleError("main timeline name is empty or has outer space")
    if not key.track.strip() or key.track != key.track.strip() or _SEP in key.track or "|" in key.track:
        raise VfxprepRuleError(f"track name {key.track!r} is empty or holds '|'")
    if not _TIMECODE.fullmatch(key.record_in):
        raise VfxprepRuleError(f"record-in {key.record_in!r} is not a timecode")
    return _SEP.join((key.main_timeline, key.track, key.record_in))


def parse_key(text: str) -> StableKey:
    parts = text.rsplit(_SEP, 2)
    if len(parts) != 3:
        raise VfxprepRuleError(f"stable key {text!r} is not '<timeline> | <track> | <timecode>'")
    key = StableKey(*parts)
    format_key(key)
    return key


def encode_row(name: str, key: StableKey, leading: Sequence[str] = ()) -> list[str]:
    if "," in name:
        raise VfxprepRuleError(f"name {name!r} holds ',', which the sheet uses for '_'")
    return [*leading, name.replace("_", ","), format_key(key)]


def decode_row(cells: Sequence[str]) -> tuple[str, StableKey]:
    if len(cells) < 2:
        raise VfxprepRuleError("a rename row needs a name cell and a stable key cell")
    key = parse_key(cells[-1].strip())
    name = cells[-2].strip().replace(",", "_")
    if not name or any(not p or re.search(r"\s", p) for p in name.split("_")):
        raise VfxprepRuleError(f"name {cells[-2]!r} has an empty part or a space")
    return name, key
