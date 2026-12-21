"""The worker side of `/history` (spec #739, #746): send each queued CSV to the asker's DM and watch what Telegram says.

The gateway answers 202 for a file at once; a person who never started Sixto fails later, in the send state, with
`BlockedByUserError`. That is the one case with a hint in the group: one line, in the chat and topic of the command.
Every step is safe to run again: the file and the hint have keys from the command key.
"""
from __future__ import annotations

import html

from t6.deliverables.lists.history import ListHistory
from t6.integrations.notion.source import NotionSource
from t6.integrations.notion.sync import NotionClient
from t6.projects.registry.sqlite import SqliteProjectRegistry
from t6.apps.worker.gateway import GatewayClient, GatewayRejected
from t6.apps.worker.linked_chats import LinkedChats

NEVER_STARTED = 'BlockedByUserError'
HINT = 'I cannot DM you the history yet. Open Sixto in a private chat, press Start, then send /history again.'
FAILED = 'The history could not be sent. Try /history again later.'


class ListHistoryDMs:
    def __init__(self, registry: SqliteProjectRegistry, gateway: GatewayClient, notion: NotionSource | NotionClient | None = None) -> None:
        """`notion` (with `T6_NOTION_TOKEN`) puts names, not Person ids, in the person column; without it the file keeps the ids."""
        self.registry, self.gateway = registry, gateway
        self.history = ListHistory(registry, notion)

    def tick(self) -> None:
        self._send()
        self._settle()

    def _send(self) -> None:
        with self.registry._transaction() as db:
            rows = db.execute("SELECT key, list_id, telegram_id FROM list_history_sends WHERE state = 'queued' ORDER BY rowid").fetchall()
        for key, list_id, telegram_id in rows:
            built = self.history.csv(list_id)
            if built is None:
                self._set(key, 'failed')
                continue
            try:
                ref = self.gateway.send_document(telegram_id, built.filename, built.content, html.escape(built.caption), key)
            except GatewayRejected:
                continue
            with self.registry._transaction() as db:
                db.execute("UPDATE list_history_sends SET document_ref = ?, state = 'sending' WHERE key = ?", (ref, key))

    def _settle(self) -> None:
        with self.registry._transaction() as db:
            rows = db.execute("SELECT key, document_ref, chat_id, topic_id FROM list_history_sends WHERE state = 'sending' ORDER BY rowid").fetchall()
        for key, ref, chat, topic in rows:
            try:
                status = self.gateway.status(ref)
            except GatewayRejected:
                continue
            if status.get('state') == 'sent':
                self._set(key, 'sent')
            elif status.get('state') == 'failed':
                line = HINT if NEVER_STARTED in str(status.get('error') or '') else FAILED
                try:
                    hint = self.gateway.notify(chat, line, [], f'{key}:hint', topic)
                except GatewayRejected:
                    continue
                with self.registry._transaction() as db:
                    db.execute("UPDATE list_history_sends SET state = 'failed', hint_ref = ? WHERE key = ?", (hint, key))
                    LinkedChats._track(db, hint, chat, topic)

    def _set(self, key: str, state: str) -> None:
        with self.registry._transaction() as db:
            db.execute('UPDATE list_history_sends SET state = ? WHERE key = ?', (state, key))
