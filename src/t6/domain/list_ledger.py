"""What the Notion ledger of a closed ad-hoc list says (spec #739, #745): plain values and the text of each line.

Pure rules, no database and no Notion. `t6.integrations.notion.list_ledger` turns these lines into blocks and `t6.apps.worker.list_ledger`
fills the values in. People are held as the Person ids the tables keep until the worker swaps in names.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from t6.domain.studio_time import MANILA

__all__ = ["LedgerItem", "LedgerList", "day", "day_and_year", "header_lines", "item_line"]


@dataclass(frozen=True, slots=True)
class LedgerItem:
    number: int
    text: str
    ticked_by: str | None
    ticked_at: float | None
    timecode: str | None = None


@dataclass(frozen=True, slots=True)
class LedgerList:
    """A closed list as the ledger shows it. `items` holds the items not dropped, in number order (a dropped item stays in the history CSV)."""

    list_id: str
    name: str
    deliverable: str
    owner: str
    opened_at: float
    closed_at: float
    closed_by: str
    items: tuple[LedgerItem, ...]
    deliverable_id: str = ""
    project_id: str = ""
    continues_name: str | None = None
    continues_closed_at: float | None = None
    """For a list made by `/copy`: the name and the close time of the list it continues. The header says so (spec #739, story 57)."""

    @property
    def done(self) -> int:
        return sum(1 for item in self.items if item.ticked_at is not None)

    @property
    def closed_early(self) -> bool:
        """Closed with an item still not ticked."""
        return self.done < len(self.items)


def day(at: float) -> str:
    """`24 Nov`, the day in Manila."""
    moment = datetime.fromtimestamp(at, MANILA)
    return f"{moment.day} {moment:%b}"


def day_and_year(at: float) -> str:
    return f"{day(at)} {datetime.fromtimestamp(at, MANILA).year}"


def header_lines(ledger: LedgerList) -> list[str]:
    """The header paragraph, one string per line. The first line is the list name; the last names the list's T6 ID, which is how a retry finds the ledger again."""
    status = f"{ledger.done} of {len(ledger.items)} done" + (" · closed early" if ledger.closed_early else "")
    continues = (
        [f"Continues {ledger.continues_name}, closed {day_and_year(ledger.continues_closed_at)}"]
        if ledger.continues_name is not None and ledger.continues_closed_at is not None
        else []
    )
    return [
        ledger.name,
        f"Deliverable: {ledger.deliverable} · Owner: {ledger.owner}",
        f"Opened {day_and_year(ledger.opened_at)} · Closed {day_and_year(ledger.closed_at)} by {ledger.closed_by}",
        *continues,
        status,
        marker(ledger.list_id),
    ]


def marker(list_id: str) -> str:
    return f"T6 list {list_id}"


def item_line(item: LedgerItem) -> str:
    """`text · Wynn, 24 Nov · 01:00:05:12`: who ticked it and when (only when ticked), then its timecode (only when it has one and the text does not already show it: an imported marker's text starts with it)."""
    parts = [item.text]
    if item.ticked_at is not None:
        parts.append(f"{item.ticked_by}, {day(item.ticked_at)}")
    if item.timecode and item.timecode not in item.text:
        parts.append(item.timecode)
    return " · ".join(parts)
