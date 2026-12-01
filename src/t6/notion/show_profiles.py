"""Read the per-show vfxprep profile: one Notion page per show (spec #771, #784).

The page is a row of the Show Profiles data source (see `docs/show-profiles-schema.md`), tied to the
show's Project by a relation. Every field but the version may be empty; an empty field takes the
studio SOP default, so a show with no page at all runs on `studio_profile()`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from t6.domain.vfxprep_rules import CategoryRule
from t6.notion.generated import ShowProfilesRow
from t6.notion.reads import is_live
from t6.notion.source import Freshness, NotionSource, as_source
from t6.notion.sync import NotionClient

SOP_TRACK_NAMES = (("V1", "PL01"), ("V2", "EL01"))
SOP_NAMING_PATTERN = "{shot}_{category}_{task}_{track}"
SOP_DEFAULT_CATEGORY = "VFX"
DEFAULT_VERSION = "sop"


@dataclass(frozen=True, slots=True)
class ShowProfile:
    page_id: str | None  # None for the studio SOP defaults, when the show has no page
    version: str
    graphics_track: str | None  # the Premiere track whose graphics mark VFX shots; None: not set
    track_names: tuple[tuple[str, str], ...]  # (video track, plate track name)
    shot_code_pattern: str | None  # a regular expression a shot code must match; None: any
    frame_rate: str | None  # as written, for example "23.976"; None: read it from the project
    naming_pattern: str
    category_rules: tuple[CategoryRule, ...]
    default_category: str


def studio_profile() -> ShowProfile:
    """The studio SOP: what a show gets when its page leaves a field empty, or has no page."""
    return ShowProfile(None, DEFAULT_VERSION, None, SOP_TRACK_NAMES, None, None, SOP_NAMING_PATTERN, (), SOP_DEFAULT_CATEGORY)


def _lines(text: str | None) -> list[str]:
    return [line.strip() for line in (text or "").splitlines() if line.strip()]


def _track_names(text: str | None) -> tuple[tuple[str, str], ...]:
    pairs = []
    for line in _lines(text):
        track, sep, name = (part.strip() for part in line.partition("="))
        if not sep or not track or not name:
            raise ValueError(f"Track names line {line!r} is not '<video track>=<name>', for example V1=PL01")
        pairs.append((track, name))
    return tuple(pairs)


def _category_rules(text: str | None) -> tuple[CategoryRule, ...]:
    rules = []
    for line in _lines(text):
        parts = [part.strip() for part in line.split("|")]
        if len(parts) != 4 or not parts[0] or not parts[1].lstrip("-").isdigit():
            raise ValueError(f"Category rules line {line!r} is not '<CATEGORY> | <priority> | <colour> | <word>, <word>'")
        words = tuple(word.strip() for word in parts[3].split(",") if word.strip())
        rules.append(CategoryRule(parts[0], words, int(parts[1]), parts[2]))
    return tuple(rules)


def _text(value: str | None) -> str | None:
    return (value or "").strip() or None


class ShowProfileReader:
    """Read the profile pages of a show, found by the show's Notion Project page."""

    def __init__(
        self, source: NotionSource | NotionClient, data_source_id: str, *, freshness: Freshness = "mirror"
    ) -> None:
        self._notion, self._source, self._default_freshness = as_source(source), data_source_id, freshness

    def find(self, project_page_id: str, *, freshness: Freshness | None = None) -> tuple[ShowProfile, ...]:
        """All live profile pages of the show; none means the studio SOP applies, several are for the caller to settle."""
        mode = self._default_freshness if freshness is None else freshness
        pages = self._notion.query_data_source(
            self._source,
            filter={"property": ShowProfilesRow.notion_id("project"), "relation": {"contains": project_page_id}},
            freshness=mode,
        )
        sop, found = studio_profile(), []
        for page in pages:
            if not is_live(page):
                continue
            row = ShowProfilesRow.from_page(page)
            if project_page_id.replace("-", "") not in {p.replace("-", "") for p in row.project}:
                continue
            if not row.version or not row.version.strip():
                raise ValueError(f"Show profile {page['id']} has no version")
            pattern = _text(row.shot_code_pattern)
            if pattern:
                try:
                    re.compile(pattern)
                except re.error as error:
                    raise ValueError(f"Show profile {page['id']} shot code pattern is not a regular expression: {error}") from error
            rate = _text(row.frame_rate)
            if rate and not rate.replace(".", "", 1).isdigit():
                raise ValueError(f"Show profile {page['id']} frame rate {rate!r} is not a number")
            found.append(
                ShowProfile(
                    page["id"],
                    row.version.strip(),
                    _text(row.graphics_track),
                    _track_names(row.track_names) or sop.track_names,
                    pattern,
                    rate,
                    _text(row.naming_pattern) or sop.naming_pattern,
                    _category_rules(row.category_rules),
                    _text(row.default_category) or sop.default_category,
                )
            )
        return tuple(found)
