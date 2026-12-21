"""Read the per-show profile pages (one Notion page per show) and snapshot them with studio defaults."""

from __future__ import annotations

from typing import Any

from t6.integrations.notion.generated import ShowProfilesRow
from t6.integrations.notion.reads import is_live
from t6.integrations.notion.source import Freshness, NotionSource, as_source
from t6.integrations.notion.sync import NotionClient
from t6.deliverables.vfxprep.rules.profile import ProfileError, resolve_profile


class ShowProfileReader:
    """Read the profile of one show. A show with no page gets the studio defaults."""

    def __init__(
        self, source: NotionSource | NotionClient, data_source_id: str, *, freshness: Freshness = "mirror"
    ) -> None:
        self._notion, self._source, self._default_freshness = as_source(source), data_source_id, freshness

    def find(self, show: str, *, freshness: Freshness | None = None) -> tuple[dict[str, Any], ...]:
        """Every live profile page named `show`, each as a snapshot. Duplicates stay visible to the caller.

        No page gives one all-default snapshot. A page with bad text raises ProfileError.
        """
        mode = self._default_freshness if freshness is None else freshness
        pages = self._notion.query_data_source(
            self._source,
            filter={"property": ShowProfilesRow.notion_id("name") or "title", "title": {"equals": show}},
            freshness=mode,
        )
        result = []
        for page in pages:
            if not is_live(page):
                continue
            row = ShowProfilesRow.from_page(page)
            if (row.name or "").strip() != show.strip():
                continue
            try:
                result.append(resolve_profile(
                    show, page_id=page["id"], version=row.version, graphics_track=row.graphics_track,
                    track_names=row.track_names, shot_code_pattern=row.shot_code_pattern,
                    frame_rate=row.frame_rate, naming_pattern=row.naming_pattern, category_rules=row.category_rules,
                ))
            except ProfileError as error:
                raise ProfileError(f"Show profile {page['id']}: {error}") from error
        return tuple(result) or (resolve_profile(show),)
