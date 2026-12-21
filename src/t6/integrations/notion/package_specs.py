"""Read the team-maintained Package Specs data source."""

from __future__ import annotations

from dataclasses import dataclass

from t6.integrations.notion.generated import PackageSpecsRow
from t6.integrations.notion.reads import is_live
from t6.integrations.notion.source import Freshness, NotionSource, as_source
from t6.integrations.notion.sync import NotionClient


@dataclass(frozen=True, slots=True)
class ChecklistItem:
    """One checklist item (ADR 0011). `kind` defaults to `handoff`: an item with no kind gated the handoff before kinds existed."""

    text: str
    blocking: bool = False
    kind: str = "handoff"
    evidence: str | None = None
    automated_by: str | None = None


@dataclass(frozen=True, slots=True)
class PackageSpec:
    page_id: str
    package_kind: str
    client_spec: str | None
    version: str
    items: tuple[ChecklistItem, ...]


ITEM_KINDS = ("mise", "pipeline", "handoff")


def _item(line: str, blocking: bool) -> ChecklistItem:
    """One item line. A leading `mise:`, `pipeline:` or `handoff:` sets its kind (ADR 0011); a line with none is `handoff`."""
    text = line.strip()
    kind, colon, rest = text.partition(":")
    if colon and kind.strip().lower() in ITEM_KINDS and rest.strip():
        return ChecklistItem(rest.strip(), blocking, kind.strip().lower())
    return ChecklistItem(text, blocking)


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
