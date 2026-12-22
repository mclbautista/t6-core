"""The CRM log by Project (read with `t6.studios.entries.database_log`): last contact, links by kind, reminders due."""
from __future__ import annotations

from urllib.parse import urlsplit
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date

LINK_KINDS = ('quote', 'billing', 'gmail_thread')  # xero_invoice joins later
REMINDER_KINDS = ('quote', 'billing')

StageChange = Callable[[str], date | None]
"""A Project's last stage change as a Manila day. The caller wires it to the stage history."""


@dataclass(frozen=True)
class LogRow:
    project_id: str
    day: date
    kind: str
    note: str | None
    link: str | None
    by: str | None
    remind_on: date | None
    done: bool
    entry_id: str = ''
    revision: int = 0


@dataclass
class CrmLog:
    by_project: dict[str, list[LogRow]] = field(default_factory=dict)

    def last_contact(self, project_id: str, stage_change: StageChange) -> date | None:
        days = [row.day for row in self.by_project.get(project_id, ())]
        changed = stage_change(project_id)
        return max(days + ([changed] if changed else []), default=None)


def _link_kind(row: LogRow) -> str:
    return 'gmail_thread' if urlsplit(row.link or '').hostname == 'mail.google.com' else row.kind


def links_by_kind(log: CrmLog, project_id: str) -> dict[str, list[str]]:
    """A Project's Log links grouped by kind, in the order logged; every known kind is present.

    The Log's Kind list has no gmail_thread, so a link to mail.google.com is one whatever its Kind.
    """
    links: dict[str, list[str]] = {kind: [] for kind in LINK_KINDS}
    for row in log.by_project.get(project_id, ()):
        if row.link and _link_kind(row) in links:
            links[_link_kind(row)].append(row.link)
    return links


def card_links(log: CrmLog, project_id: str) -> dict[str, list[str]]:
    """A Project's Log links for the links card: grouped by kind, newest first, only kinds that have a link.

    A kind not in `LINK_KINDS` is listed under its own name, so a new kind needs no change here.
    """
    links: dict[str, list[str]] = {}
    for row in sorted(reversed(log.by_project.get(project_id, ())), key=lambda r: r.day, reverse=True):
        if row.link:
            links.setdefault(_link_kind(row) or 'other', []).append(row.link)
    return links


def due_reminders(log: CrmLog, today: date) -> list[LogRow]:
    """Quote and billing rows whose Remind on is today or earlier and not Done."""
    return [row for rows in log.by_project.values() for row in rows
            if row.kind in REMINDER_KINDS and row.remind_on and row.remind_on <= today and not row.done]
