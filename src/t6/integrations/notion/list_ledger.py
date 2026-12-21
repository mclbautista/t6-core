"""The Notion ledger of a closed ad-hoc list (spec #739, #745): an original synced block on the Deliverable's page and a copy on the Project's page.

`ListLedgerWriter.write` makes both through `NotionSource`, in an order a retry can finish:

1. Find the original on the Deliverable page (a synced block whose header names the list's T6 ID) or create it with the header.
2. Append the to-dos and then the history CSV (uploaded, then a `file` block) to the original. A retry reads how many blocks
   the original holds and appends only the rest, so a partly written ledger is completed, never doubled. Blocks go in
   requests of at most 100 (`BLOCKS_PER_REQUEST`).
3. Find the copy (a synced block with `synced_from` this original) on the Project page, or add it under a "Lists" toggle
   heading (made when missing). A heading someone made that is not a toggle cannot hold children, so the copy goes to
   the end of the page.

Nothing here reads or writes the t6 database, and nothing is deleted. A `NotionError` propagates: the caller's job retries.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from t6.domain.list_ledger import LedgerList, header_lines, item_line, marker
from t6.integrations.notion.source import NotionSource, as_source
from t6.integrations.notion.sync import NotionClient
from t6.privacy.withhold import withhold

JSON = dict[str, Any]

LISTS_HEADING = "Lists"
BLOCKS_PER_REQUEST = 100
"""Notion accepts at most this many child blocks in one request."""
TEXT_LIMIT = 2_000
"""The most characters of one rich-text part."""


@dataclass(frozen=True, slots=True)
class LedgerFile:
    filename: str
    content: bytes
    content_type: str = "text/csv"


@dataclass(frozen=True, slots=True)
class LedgerWritten:
    original_id: str
    copy_id: str
    created_original: bool
    appended: int
    """How many blocks this call added to the original (the header made with it counts)."""
    created_copy: bool


def _rich(text: str, *, bold: bool = False) -> list[JSON]:
    parts = [text[start : start + TEXT_LIMIT] for start in range(0, len(text), TEXT_LIMIT)] or [""]
    return [{"type": "text", "text": {"content": part}, **({"annotations": {"bold": True}} if bold else {})} for part in parts]


def header_block(ledger: LedgerList) -> JSON:
    lines = header_lines(ledger)
    rich = _rich(lines[0] + "\n", bold=True)
    rich += _rich("\n".join(lines[1:]))
    return {"type": "paragraph", "paragraph": {"rich_text": rich}}


def item_blocks(ledger: LedgerList) -> list[JSON]:
    return [
        {"type": "to_do", "to_do": {"rich_text": _rich(item_line(item)), "checked": item.ticked_at is not None}}
        for item in ledger.items
    ]


def _plain(block: JSON) -> str:
    content = block.get(block.get("type", "")) or {}
    return "".join(str((part.get("text") or {}).get("content") or part.get("plain_text") or "") for part in content.get("rich_text") or [])


def _same(left: object, right: object) -> bool:
    return str(left).replace("-", "").lower() == str(right).replace("-", "").lower()


def _is_original(block: JSON) -> bool:
    return block.get("type") == "synced_block" and not (block.get("synced_block") or {}).get("synced_from")


def _is_copy_of(block: JSON, original_id: str) -> bool:
    origin = ((block.get("synced_block") or {}).get("synced_from") or {}).get("block_id")
    return block.get("type") == "synced_block" and origin is not None and _same(origin, original_id)


def _is_lists_heading(block: JSON) -> bool:
    return str(block.get("type", "")).startswith("heading_") and _plain(block).strip().casefold() == LISTS_HEADING.casefold()


class ListLedgerWriter:
    def __init__(self, source: NotionSource | NotionClient) -> None:
        self._notion = as_source(source)

    def write(self, ledger: LedgerList, history: LedgerFile, *, deliverable_page: str, project_page: str) -> LedgerWritten:
        original, created, appended = self._original(ledger, history, deliverable_page)
        copy, created_copy = self._copy(original, project_page)
        return LedgerWritten(original, copy, created, appended, created_copy)

    # The original, on the Deliverable page.

    def _find_original(self, page: str, list_id: str) -> str | None:
        for block in self._notion.list_block_children(page):
            if _is_original(block) and block.get("has_children"):
                first = self._notion.list_block_children(block["id"])
                if any(marker(list_id) in _plain(child) for child in first[:1]):
                    return str(block["id"])
        return None

    def _original(self, ledger: LedgerList, history: LedgerFile, page: str) -> tuple[str, bool, int]:
        content = [header_block(ledger), *item_blocks(ledger)]
        original = self._find_original(page, ledger.list_id)
        created = original is None
        if original is None:
            made = self._notion.append_block_children(
                page, [{"type": "synced_block", "synced_block": {"synced_from": None, "children": content[:1]}}]
            )
            original = str(made[0]["id"])
        have = len(self._notion.list_block_children(original))
        appended = 1 if created else 0
        if have > len(content):  # the file block is there: nothing is left to write
            return original, created, appended
        for start in range(have, len(content), BLOCKS_PER_REQUEST):
            batch = content[start : start + BLOCKS_PER_REQUEST]
            self._notion.append_block_children(original, batch)
            appended += len(batch)
        self._notion.append_block_children(original, [self._file_block(history)])
        return original, created, appended + 1

    def _file_block(self, history: LedgerFile) -> JSON:
        text = withhold(history.content.decode("utf-8")).text  # credentials typed into an item stay out of Notion
        upload = self._notion.upload_file(history.filename, text.encode("utf-8"), history.content_type)
        return {"type": "file", "file": {"type": "file_upload", "file_upload": {"id": upload["id"]}, "name": history.filename}}

    # The copy, on the Project page.

    @staticmethod
    def _copy_block(original: str) -> JSON:
        return {"type": "synced_block", "synced_block": {"synced_from": {"type": "block_id", "block_id": original}}}

    def _copy(self, original: str, page: str) -> tuple[str, bool]:
        top = self._notion.list_block_children(page)
        heading = next((block for block in top if _is_lists_heading(block)), None)
        under = self._notion.list_block_children(heading["id"]) if heading is not None and heading.get("has_children") else []
        for block in [*top, *under]:
            if _is_copy_of(block, original):
                return str(block["id"]), False
        if heading is None:
            made = self._notion.append_block_children(
                page,
                [{"type": "heading_2", "heading_2": {"rich_text": _rich(LISTS_HEADING), "is_toggleable": True, "children": [self._copy_block(original)]}}],
            )
            return str(self._notion.list_block_children(made[0]["id"])[0]["id"]), True
        parent = heading["id"] if (heading.get(heading["type"]) or {}).get("is_toggleable") else page
        return str(self._notion.append_block_children(parent, [self._copy_block(original)])[0]["id"]), True
