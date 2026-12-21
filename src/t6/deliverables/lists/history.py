"""`/history` of an ad-hoc list (spec #739, #746): the CSV of every history row, sent to the asker by DM.

`ListHistory.csv` is the one place the file is built; #745 (the Notion ledger at close) calls it to attach the same bytes.
The person column shows Contacts names (`t6.deliverables.lists.names`) when Notion is configured, and the Person id otherwise.
`request` is what the chat command does: it keeps one row in `list_history_sends` (migration 77) and the worker step
`t6.apps.worker.list_history` sends the file and, when the asker never started Sixto, says so in the group. Nothing from the
chat is kept except the asker's Telegram ID, which is where the DM goes.
"""
from __future__ import annotations

from dataclasses import dataclass

from t6.domain.list_history_csv import csv_filename, history_csv
from t6.deliverables.lists.names import PersonNames
from t6.deliverables.lists.store import queue_ack
from t6.deliverables.lists.lists import Lists
from t6.integrations.notion.source import NotionSource
from t6.integrations.notion.sync import NotionClient
from t6.projects.registry.sqlite import SqliteProjectRegistry


@dataclass(frozen=True, slots=True)
class ListCsv:
    filename: str
    caption: str
    content: bytes


class ListHistory:
    def __init__(self, registry: SqliteProjectRegistry, notion: NotionSource | NotionClient | None = None, *, strict: bool = False) -> None:
        """`notion` gives the person column names. A Notion failure leaves the id, unless `strict` (the ledger job, which retries)."""
        self.registry = registry
        self.lists = Lists(registry)
        self.names = PersonNames(registry, notion)
        self.strict = strict

    def csv(self, list_id: str) -> ListCsv | None:
        """The history file of a list as it is now (every row, oldest first), or None when there is no such list."""
        found = self.lists.view(list_id)
        if found is None:
            return None
        view, rows = found[0], self.lists.history(list_id)
        names = self.names.lookup((row['actor'] for row in rows), strict=self.strict)
        return ListCsv(csv_filename(view.code, view.name), f'History of {view.code} · {view.name}', history_csv(rows, names))

    def request(self, *, list_id: str, telegram_id: int, chat: int, topic: int | None, message: int | None, key: str) -> None:
        """Queue one DM for this command key and the 👍 on the command. The same key changes nothing the second time."""
        with self.registry._transaction() as db:
            db.execute('INSERT OR IGNORE INTO list_history_sends (key, list_id, telegram_id, chat_id, topic_id) VALUES (?, ?, ?, ?, ?)',
                       (f'list:history:{key}', list_id, telegram_id, chat, topic))
            queue_ack(db, key, chat, message)
