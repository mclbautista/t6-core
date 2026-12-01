"""Read the team-maintained Package Specs data source."""

from __future__ import annotations

from dataclasses import dataclass
import re

from t6.notion.generated import PackageSpecsRow
from t6.notion.reads import is_live
from t6.notion.source import Freshness, NotionSource, as_source
from t6.notion.sync import NotionClient


@dataclass(frozen=True, slots=True)
class ChecklistItem:
    text: str
    blocking: bool = False
    kind: str | None = None  # mise, pipeline or handoff (ADR 0011); None for an item that has no kind
    evidence: str | None = None
    automated_by: str | None = None


_KIND_PREFIX = re.compile(r"(mise|pipeline|handoff):\s*(\S.*)", re.IGNORECASE)


def _item(line: str, blocking: bool) -> ChecklistItem:
    """One spec line; an optional `mise: `, `pipeline: ` or `handoff: ` prefix (any case) sets the kind and is not part of the text."""
    found = _KIND_PREFIX.fullmatch(line.strip())
    return ChecklistItem(found[2], blocking, found[1].lower()) if found else ChecklistItem(line.strip(), blocking)


@dataclass(frozen=True, slots=True)
class PackageSpec:
    page_id: str
    package_kind: str
    client_spec: str | None
    version: str
    items: tuple[ChecklistItem, ...]


class PackageSpecReader:
    """Read specs for an exact package kind and optional client spec."""

    def __init__(
        self, source: NotionSource | NotionClient, data_source_id: str, *, freshness: Freshness = "mirror"
    ) -> None:
        self._notion, self._source, self._default_freshness = as_source(source), data_source_id, freshness

    def find(
        self, package_kind: str, client_spec: str | None = None, *, freshness: Freshness | None = None
    ) -> tuple[PackageSpec, ...]:
        """Return all matching live rows; duplicates remain visible to the caller."""
        mode = self._default_freshness if freshness is None else freshness
        pages = self._notion.query_data_source(
            self._source,
            filter={"property": PackageSpecsRow.notion_id("package_kind"), "rich_text": {"equals": package_kind}},
            freshness=mode,
        )
        result = []
        for page in pages:
            if not is_live(page):
                continue
            row = PackageSpecsRow.from_page(page)
            if row.package_kind != package_kind or row.client_spec != client_spec:
                continue
            if not row.version or not row.version.strip():
                raise ValueError(f"Package Spec {page['id']} has no version")
            items = tuple(
                _item(line, blocking)
                for text, blocking in ((row.advisory_items, False), (row.blocking_items, True))
                for line in (text or "").splitlines()
                if line.strip()
            )
            result.append(PackageSpec(page["id"], row.package_kind, row.client_spec, row.version, items))
        return tuple(result)
