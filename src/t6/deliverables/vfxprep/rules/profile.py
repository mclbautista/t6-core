"""Show profile: per-show settings, defaults = studio SOP, and the snapshot a Package keeps.

Pure: the Notion reader gives raw text and numbers in; a snapshot (plain JSON data) comes out.
A blank field takes the studio default. Bad text raises ProfileError, so a typo in Notion stops the
Package from being prepared and never gives a wrong value. Import this module by its own name;
it is not re-exported by `t6.deliverables.vfxprep.rules`.

Text formats (one entry per line, blank lines ignored):
    track names      V1 = PL01
    category rules   Category | Resolve marker colour | regular expression (priority = line order)
"""

from __future__ import annotations

import re
from typing import Any

from t6.deliverables.vfxprep.rules.categories import RULES

DEFAULT_GRAPHICS_TRACK = "V3"
DEFAULT_TRACK_NAMES = {"V1": "PL01", "V2": "EL01"}
DEFAULT_SHOT_CODE_PATTERN = r"^[A-Z][A-Z0-9]*_\d{3,}$"
DEFAULT_FRAME_RATE = 24.0
DEFAULT_NAMING_PATTERN = "{shot}_{category}_{task}_{track}"
DEFAULT_CATEGORY_RULES = tuple((category, colour, rx.pattern) for category, colour, rx in RULES)
NAMING_FIELDS = ("shot", "category", "task", "track")
_TRACK = re.compile(r"^V\d+$")


class ProfileError(ValueError):
    """A profile field does not fit its format."""


def _blank(value: object) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _track(text: str, field: str) -> str:
    text = text.strip()
    if not _TRACK.match(text):
        raise ProfileError(f"{field}: {text!r} is not a video track such as V3")
    return text


def _regex(pattern: str, field: str) -> None:
    try:
        re.compile(pattern)
    except re.error as error:
        raise ProfileError(f"{field}: bad regular expression {pattern!r}: {error}") from error


def parse_track_names(text: str) -> dict[str, str]:
    names: dict[str, str] = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        track, sep, name = line.partition("=")
        if not sep or not name.strip():
            raise ProfileError(f"track names: {line.strip()!r} is not 'V1 = PL01'")
        key = _track(track, "track names")
        if key in names:
            raise ProfileError(f"track names: {key} is listed twice")
        names[key] = name.strip()
    if len(set(names.values())) != len(names):
        raise ProfileError("track names: two tracks have the same name")
    return names


def parse_category_rules(text: str) -> tuple[tuple[str, str, str], ...]:
    rules: list[tuple[str, str, str]] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        parts = [part.strip() for part in line.split("|", 2)]
        if len(parts) != 3 or not all(parts):
            raise ProfileError(f"category rules: {line.strip()!r} is not 'Category | Colour | regex'")
        _regex(parts[2], "category rules")
        rules.append((parts[0], parts[1], parts[2]))
    return tuple(rules)


def check_naming_pattern(pattern: str) -> str:
    fields = re.findall(r"\{([^{}]*)\}", pattern)
    stripped = re.sub(r"\{[^{}]*\}", "", pattern)
    if "{" in stripped or "}" in stripped or any(f not in NAMING_FIELDS for f in fields):
        raise ProfileError(f"naming pattern: use only {', '.join('{' + f + '}' for f in NAMING_FIELDS)}")
    if "{shot}" not in pattern or "{track}" not in pattern:
        raise ProfileError("naming pattern: {shot} and {track} are required (the track is always appended)")
    return pattern.strip()


def resolve_profile(
    show: str,
    *,
    page_id: str | None = None,
    version: str | None = None,
    graphics_track: str | None = None,
    track_names: str | None = None,
    shot_code_pattern: str | None = None,
    frame_rate: float | None = None,
    naming_pattern: str | None = None,
    category_rules: str | None = None,
) -> dict[str, Any]:
    """The profile snapshot for one show: each blank field takes the studio default.

    `page_id` None means the show has no profile page: the snapshot is all defaults, version "default".
    """
    if _blank(show):
        raise ProfileError("show: a show name is required")
    if page_id is not None and _blank(version):
        raise ProfileError("version: a show profile needs a Version")
    if not _blank(frame_rate) and (not isinstance(frame_rate, (int, float)) or isinstance(frame_rate, bool) or frame_rate <= 0):
        raise ProfileError(f"frame rate: {frame_rate!r} is not a positive number")
    pattern = DEFAULT_SHOT_CODE_PATTERN if _blank(shot_code_pattern) else str(shot_code_pattern).strip()
    _regex(pattern, "shot-code pattern")
    rules = DEFAULT_CATEGORY_RULES if _blank(category_rules) else parse_category_rules(str(category_rules))
    names = dict(DEFAULT_TRACK_NAMES) if _blank(track_names) else parse_track_names(str(track_names))
    return {
        "show": show.strip(),
        "source": "default" if page_id is None else "notion",
        "page_id": page_id,
        "version": "default" if page_id is None else str(version).strip(),
        "graphics_track": DEFAULT_GRAPHICS_TRACK if _blank(graphics_track) else _track(str(graphics_track), "graphics track"),
        "track_names": names,
        "shot_code_pattern": pattern,
        "frame_rate": DEFAULT_FRAME_RATE if _blank(frame_rate) else float(frame_rate),  # type: ignore[arg-type]
        "naming_pattern": DEFAULT_NAMING_PATTERN if _blank(naming_pattern) else check_naming_pattern(str(naming_pattern)),
        "category_rules": [list(rule) for rule in rules],
    }
