"""The worker side of ad-hoc lists (spec #739): post each copy, keep it equal to its list, react 👍 to commands.

`ListCopies.tick()` is one pass over the work the `list` verbs left in the database. Every step is safe to run again: a
send has a key from the copy, an edit a key from the copy and the revision it shows, a reaction a key from the command.
A gateway refusal of one item is left for the next tick and does not stop the others.

Later tickets add their steps here or beside it: the copies in every linked chat, pin and unpin (#743), "Moved ↓" (#747),
the closed notice (#744). Each one reads the same `list_copies` rows, and every text comes from `render_copy`.
"""
from __future__ import annotations

import json
from dataclasses import replace

from t6.domain.list_rules import ListView, render_copy
from t6.domain.panel_links import panel_url
from t6.list_tokens import DEFAULT_TTL_SECONDS, ListTokens
from t6.lists import Lists
from t6.registry.sqlite import SqliteProjectRegistry
from t6.worker.gateway import GatewayClient, GatewayRejected
from t6.worker.linked_chats import LinkedChats


class ListCopies:
    def __init__(self, registry: SqliteProjectRegistry, gateway: GatewayClient, bot_username: str = '', link_ttl: float = DEFAULT_TTL_SECONDS) -> None:
        """`bot_username` turns the item links on (`T6_TELEGRAM_BOT_USERNAME`); without it items are plain text. `link_ttl` is how long a link works."""
        self.registry, self.gateway = registry, gateway
        self.lists = Lists(registry)
        self.bot = bot_username
        self.tokens = ListTokens(registry, link_ttl)

    def _text(self, copy: int, view: ListView, revision: int) -> str:
        """The text of one copy at this revision. With links on, every live item carries a token made for this copy and revision."""
        if not self.bot:
            return render_copy(view)
        links = self.tokens.for_items(copy, revision, [item.number for item in view.items if not item.dropped])
        return render_copy(replace(view, items=tuple(replace(item, link=panel_url(self.bot, links[item.number])) if item.number in links else item for item in view.items)))

    def tick(self) -> None:
        for step in (self._drafts, self._post, self._message_ids, self._edit, self._acks):
            step()

    def _drafts(self) -> None:
        """Ask which Deliverable, with one button each, when the code matched none or several."""
        with self.registry._transaction() as db:
            drafts = db.execute("SELECT id, chat_id, topic_id, options FROM list_drafts WHERE state = 'open' AND notify_ref IS NULL").fetchall()
        for draft, chat, topic, options in drafts:
            buttons = [[{'text': option['label'][:60], 'payload': f'list-dest:{draft}:{n}'}] for n, option in enumerate(json.loads(options))]
            try:
                ref = self.gateway.notify(chat, 'Which Deliverable is this list for?', buttons, f'list:draft:{draft}', topic)
            except GatewayRejected:
                continue
            with self.registry._transaction() as db:
                db.execute('UPDATE list_drafts SET notify_ref = ? WHERE id = ?', (ref, draft))
                LinkedChats._track(db, ref, chat, topic)

    def _post(self) -> None:
        with self.registry._transaction() as db:
            copies = db.execute('SELECT id, list_id, chat_id, topic_id FROM list_copies WHERE notify_ref IS NULL ORDER BY id').fetchall()
        for copy, list_id, chat, topic in copies:
            view = self.lists.view(list_id)
            if view is None:
                continue
            try:
                ref = self.gateway.notify(chat, self._text(copy, view[0], view[1]), [], f'list:post:{copy}', topic)
            except GatewayRejected:
                continue
            with self.registry._transaction() as db:
                db.execute('UPDATE list_copies SET notify_ref = ?, rendered_revision = ? WHERE id = ?', (ref, view[1], copy))
                LinkedChats._track(db, ref, chat, topic)
            self.tokens.retire_older(copy, view[1])

    def _message_ids(self) -> None:
        """Learn the Telegram message id of each posted copy, so a reply to it finds its list."""
        with self.registry._transaction() as db:
            copies = db.execute('SELECT id, notify_ref FROM list_copies WHERE notify_ref IS NOT NULL AND message_id IS NULL').fetchall()
        for copy, ref in copies:
            try:
                state, message_id = self.gateway.state(ref)
            except GatewayRejected:
                continue
            if state == 'sent' and message_id is not None:
                with self.registry._transaction() as db:
                    db.execute('UPDATE list_copies SET message_id = ? WHERE id = ?', (message_id, copy))

    def _edit(self) -> None:
        """Make every posted copy show its list as it is now."""
        with self.registry._transaction() as db:
            copies = db.execute('SELECT c.id, c.list_id, c.notify_ref FROM list_copies c JOIN packages p ON p.id = c.list_id '
                                'WHERE c.notify_ref IS NOT NULL AND c.rendered_revision < p.revision ORDER BY c.id').fetchall()
        for copy, list_id, ref in copies:
            view = self.lists.view(list_id)
            if view is None:
                continue
            try:
                self.gateway.edit(ref, self._text(copy, view[0], view[1]), [], f'list:edit:{copy}:{view[1]}')
            except GatewayRejected:
                continue
            with self.registry._transaction() as db:
                db.execute('UPDATE list_copies SET rendered_revision = ? WHERE id = ?', (view[1], copy))
            self.tokens.retire_older(copy, view[1])  # the copy shows the new links now, so the old ones stop working

    def _acks(self) -> None:
        with self.registry._transaction() as db:
            acks = db.execute('SELECT key, chat_id, message_id, emoji FROM list_acks WHERE sent = 0 ORDER BY rowid').fetchall()
        for key, chat, message_id, emoji in acks:
            try:
                self.gateway.react(chat, message_id, emoji, key)
            except GatewayRejected:
                continue
            with self.registry._transaction() as db:
                db.execute('UPDATE list_acks SET sent = 1 WHERE key = ?', (key,))
