"""The worker side of `/lists` (spec #739, #748): post the index message, fill it in when a Project button is tapped, and have the gateway delete it.

`ListMenus.tick()` reads the `list_menus` rows the command left. A `pick` row gets a message with one button per Project
(`list-menu` keys are from the row, so a rerun sends nothing twice). A `show` row gets the index: a new message, or an edit of
the Project message. Right after the first send the gateway is told to delete the message after the delay (`deleting`), so a
restart or a gateway that was down for one tick loses nothing. The index is read when it is sent, so it is current then.
"""
from __future__ import annotations

import json
from dataclasses import dataclass

from t6.domain.list_index import DEFAULT_DELETE_MINUTES, DEFAULT_IDLE_DAYS, DEFAULT_SIZE, ListRow, link_line, render_line, render_index
from t6.domain.panel_links import panel_url
from t6.deliverables.lists.tokens import ListTokens
from t6.deliverables.lists.lists import Lists
from t6.projects.registry.sqlite import SqliteProjectRegistry
from t6.apps.worker.gateway import GatewayClient, GatewayRejected
from t6.apps.worker.linked_chats import LinkedChats


@dataclass(frozen=True, slots=True)
class ListIndexSettings:
    """`T6_LISTS_SIZE`, `T6_LISTS_IDLE_DAYS` and `T6_LISTS_DELETE_MINUTES`."""

    size: int = DEFAULT_SIZE
    idle_days: int = DEFAULT_IDLE_DAYS
    delete_minutes: int = DEFAULT_DELETE_MINUTES


class ListMenus:
    def __init__(self, registry: SqliteProjectRegistry, gateway: GatewayClient, settings: ListIndexSettings = ListIndexSettings(), bot_username: str = '') -> None:
        """`bot_username` (`T6_TELEGRAM_BOT_USERNAME`) turns the line links on: a group index line wakes its list. Each link works as long as the message does."""
        self.registry, self.gateway, self.settings, self.bot = registry, gateway, settings, bot_username
        self.tokens = ListTokens(registry, settings.delete_minutes * 60.0)
        self.lists = Lists(registry)

    def tick(self) -> None:
        self._send()
        self._delete()

    def _send(self) -> None:
        with self.registry._transaction() as db:
            menus = db.execute("SELECT id, actor, chat_id, topic_id, word, scope, projects, state, notify_ref FROM list_menus WHERE state IN ('pick', 'show') ORDER BY rowid").fetchall()
        for menu, actor, chat, topic, word, scope, projects, state, ref in menus:
            options = json.loads(projects)
            if state == 'pick':
                if ref is not None:
                    continue
                text = 'Which Project?'
                buttons = [[{'text': str(code)[:60], 'payload': f'lists-project:{menu}:{n}'}] for n, (_, code) in enumerate(options)]
            else:
                text, buttons = self._index(actor, word, scope, options, chat, topic), []
            try:
                if ref is None:
                    ref = self.gateway.notify(chat, text, buttons, f'list:menu:{menu}', topic)
                else:
                    self.gateway.edit(ref, text, buttons, f'list:menu:{menu}:show')
            except GatewayRejected:
                continue
            with self.registry._transaction() as db:
                db.execute('UPDATE list_menus SET notify_ref = ?, state = ? WHERE id = ?', (ref, 'pick' if state == 'pick' else 'done', menu))
                if state == 'pick' or scope == 'projects':
                    LinkedChats._track(db, ref, chat, topic)

    def _index(self, actor: str, word: str, scope: str, options: list[list[str]], chat: int, topic: int | None) -> str:
        now = self.registry._clock()
        rows = self.lists.index_rows(now, person=actor) if scope == 'person' else self.lists.index_rows(now, projects=[project for project, _ in options])
        title = f'Open lists · {options[0][1]}' if scope == 'projects' and len(options) == 1 else 'Open lists'
        # A tap wakes the list in the chat and topic of this message; in a DM there is no linked chat to wake it in, so no links.
        def url(row: ListRow) -> str | None:
            token = self.tokens.issue(kind='lists', chat_id=chat, topic_id=topic, list_id=row.list_id)
            return panel_url(self.bot, token)
        line = link_line(url) if self.bot and scope == 'projects' else render_line
        return render_index(rows, now, word=word, size=self.settings.size, idle_days=self.settings.idle_days, title=title, line=line)

    def _delete(self) -> None:
        """Ask the gateway to delete each posted message after the delay (once; the gateway keeps the schedule)."""
        with self.registry._transaction() as db:
            menus = db.execute('SELECT id, notify_ref FROM list_menus WHERE notify_ref IS NOT NULL AND deleting = 0 ORDER BY rowid').fetchall()
        for menu, ref in menus:
            try:
                self.gateway.delete(ref, self.settings.delete_minutes * 60, f'list:menu-delete:{menu}')
            except GatewayRejected:
                continue
            with self.registry._transaction() as db:
                db.execute('UPDATE list_menus SET deleting = 1 WHERE id = ?', (menu,))
