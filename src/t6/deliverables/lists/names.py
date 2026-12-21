"""Person names for the people an ad-hoc list names (spec #739, #745, #746): the ledger header and the history CSV.

t6 keeps Person ids only. A Person's name is on their Contacts page in Notion, found through the Person's Notion binding and
read with `ContactReader` (the t6 Notion layer). A Person with no binding, no page name, or no Notion at all keeps the id.
"""
from __future__ import annotations

from collections.abc import Iterable
from uuid import UUID

from t6.integrations.notion.errors import NotionError
from t6.integrations.notion.reads import ContactReader
from t6.integrations.notion.source import NotionSource
from t6.integrations.notion.sync import NotionClient
from t6.projects.registry.sqlite import SqliteProjectRegistry


def notion_page(registry: SqliteProjectRegistry, entity: str) -> str | None:
    """The active Notion page bound to a Person, Project or Deliverable id (hyphenated when Notion gave 32 hex digits), or None."""
    with registry._transaction() as db:
        row = db.execute("SELECT page_id FROM bindings WHERE system = 'notion' AND project_id = ? AND active = 1", (entity,)).fetchone()
    if row is None:
        return None
    page = str(row[0])
    try:
        return str(UUID(page)) if len(page) == 32 else page
    except ValueError:
        return page


class PersonNames:
    def __init__(self, registry: SqliteProjectRegistry, notion: NotionSource | NotionClient | None) -> None:
        self._registry = registry
        self._contacts = ContactReader(notion, '') if notion is not None else None

    def lookup(self, people: Iterable[str], *, strict: bool = False) -> dict[str, str]:
        """Person id -> name, only for the ids that have one (use `.get(id, id)` to fall back to the id).

        With `strict` a Notion failure propagates (the ledger job retries); without it the Person keeps the id (a DM must not wait on Notion).
        """
        names: dict[str, str] = {}
        if self._contacts is None:
            return names
        for person in sorted(set(people)):
            page = notion_page(self._registry, person)
            if page is None:
                continue
            try:
                name = self._contacts.get(page).name
            except NotionError:
                if strict:
                    raise
                continue
            if name:
                names[person] = name
        return names
