"""`list.ledger` (spec #739, #745): writes the Notion ledger of a list the moment after it closes.

`Lists.close` queues the job in the closing transaction. This handler reads the closed list from the t6 database, finds the
Deliverable's and the Project's Notion pages in the bindings, names the people from their Contacts pages and hands the
rest to `t6.notion.list_ledger`. A write that fails raises, so the job retries; the list stays closed and nothing else
changes. The write finishes where an earlier try stopped (see `ListLedgerWriter`), so a retry or a second run never makes a
second original. Notion is only written, never read back into t6: an edit in Notion changes nothing here.
"""
from __future__ import annotations

from dataclasses import replace
from typing import Any
from uuid import UUID

from t6.domain.events import JsonValue
from t6.domain.list_ledger import LedgerItem, LedgerList
from t6.list_history import ListHistory
from t6.lists import Lists
from t6.notion.list_ledger import LedgerFile, ListLedgerWriter
from t6.notion.reads import ContactReader
from t6.notion.source import NotionSource, as_source
from t6.notion.sync import NotionClient
from t6.registry.sqlite import SqliteProjectRegistry
from t6.worker.client import WorkerJob
from t6.worker.runner import Refused

KIND = Lists.LEDGER_KIND


class ListLedger:
    def __init__(self, registry: SqliteProjectRegistry, notion: NotionSource | NotionClient) -> None:
        self._registry = registry
        self._notion = as_source(notion)
        self._lists = Lists(registry)

    def handle(self, job: WorkerJob) -> JsonValue:
        list_id = job.payload.get('list_id')
        if not isinstance(list_id, str):
            raise Refused('list.ledger needs a list_id')
        ledger = self._lists.ledger(list_id)
        if ledger is None:
            raise Refused('That list is not closed')  # nothing is written while a list is open
        history = ListHistory(self._registry).csv(list_id)
        assert history is not None
        deliverable_page, project_page = self._page(ledger.deliverable_id), self._page(ledger.project_id)
        if deliverable_page is None or project_page is None:
            missing = 'Deliverable' if deliverable_page is None else 'Project'
            raise ValueError(f'The {missing} has no Notion page yet')  # a later try may find it bound
        written = ListLedgerWriter(self._notion).write(self._named(ledger), LedgerFile(history.filename, history.content),
                                                       deliverable_page=deliverable_page, project_page=project_page)
        return {'list_id': list_id, 'original': written.original_id, 'copy': written.copy_id,
                'created_original': written.created_original, 'appended': written.appended, 'created_copy': written.created_copy}

    def _page(self, entity: str) -> str | None:
        with self._registry._transaction() as db:
            row = db.execute("SELECT page_id FROM bindings WHERE system = 'notion' AND project_id = ? AND active = 1", (entity,)).fetchone()
        if row is None:
            return None
        page = str(row[0])
        try:
            return str(UUID(page)) if len(page) == 32 else page
        except ValueError:
            return page

    def _named(self, ledger: LedgerList) -> LedgerList:
        """The ledger with Person names for Person ids. A Person with no Contacts page keeps the id."""
        people = {ledger.owner, ledger.closed_by, *(item.ticked_by for item in ledger.items if item.ticked_by)}
        contacts = ContactReader(self._notion, '')
        names: dict[str, str] = {}
        for person in sorted(people):
            page = self._page(person)
            names[person] = (contacts.get(page).name if page is not None else '') or person
        items = tuple(replace(item, ticked_by=names[item.ticked_by]) if item.ticked_by else item for item in ledger.items)
        return replace(ledger, owner=names[ledger.owner], closed_by=names[ledger.closed_by], items=items)


def list_ledger_handler(registry: SqliteProjectRegistry, notion: NotionSource | NotionClient) -> Any:
    return ListLedger(registry, notion).handle
