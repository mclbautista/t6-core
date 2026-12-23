"""The worker side of ad-hoc lists (spec #739): post each copy, keep it equal to its list, react 👍 to commands.

`ListCopies.tick()` is one pass over the work the `list` verbs left in the database. Every step is safe to run again: a
send has a key from the copy, an edit a key from the copy and the revision it shows, a reaction a key from the command.
A gateway refusal of one item is left for the next tick and does not stop the others.

A closed list (#744) is edited once to "Closed · see Notion" by `_edit` (its revision went up when it closed) and unpinned by
`_unpin`; its copies stay `live` so a reply to one still finds the list and is refused. `/up` (#747) leaves the old copy `moved`;
`_moved` edits it to "Moved ↓" once the new copy has a Telegram id. `/tl` (#751) has three steps below: ask which Timeline, ask
which marker color once the T6 agent's read is done (#870), and close the conversation with what was imported. When more than one Mac
has the Project open, `_tl_hosts` asks which Mac in between; `_sync_hosts` asks the same for `/tlsync` and `/sync` (#876). Each step reads
the same `list_copies` rows, and every text comes from `render_copy`.
"""
from __future__ import annotations

import json
from dataclasses import replace
from html import escape
from typing import Any, cast

from t6.domain.list_rules import DEFAULT_LIMIT, FOOTER, ListView, color_counts, render_copy, render_moved
from t6.domain.panel_links import panel_url
from t6.deliverables.lists.tokens import DEFAULT_TTL_SECONDS, ListTokens
from t6.deliverables.lists.lists import Lists
from t6.projects.registry.sqlite import SqliteProjectRegistry
from t6.integrations.resolve.agent_jobs import MARKERS
from t6.apps.worker.gateway import GatewayClient, GatewayRejected
from t6.apps.worker.internal_queue import InternalJobQueue
from t6.apps.worker.linked_chats import LinkedChats


UNSYNCED = 'No longer synced: this chat is no longer linked to the Project.'
WHICH_MAC = 'More than one Mac has this Project open in Resolve. Which Mac?'
# The states of a markers read that will never run again: read, failed, or dismissed (by `queue dismiss`, or the Resolve worker's retirement).
ENDED = ('done', 'dead', 'dismissed')


def _final(refused: GatewayRejected) -> bool:
    """A Telegram or gateway refusal that trying again will not change (a 4xx, other than the gateway asking us to slow down)."""
    return 400 <= refused.status < 500 and refused.status != 429


def _link(chat: int, topic: int | None, message_id: int) -> str | None:
    """The t.me link to a message in a supergroup (`-100…` chat id). Other chats have no such link."""
    text = str(chat)
    if not text.startswith('-100') or len(text) <= 4:
        return None
    return f"https://t.me/c/{text[4:]}/{f'{topic}/' if topic is not None else ''}{message_id}"


class ListCopies:
    def __init__(self, registry: SqliteProjectRegistry, gateway: GatewayClient, limit: int = DEFAULT_LIMIT, bot_username: str = '', link_ttl: float = DEFAULT_TTL_SECONDS) -> None:
        """`bot_username` turns the item links on (`T6_TELEGRAM_BOT_USERNAME`); without it items are plain text. `link_ttl` is how long a link works."""
        self.registry, self.gateway, self.limit = registry, gateway, limit
        self.lists = Lists(registry)
        self.bot = bot_username
        self.tokens = ListTokens(registry, link_ttl)

    def _text(self, copy: int, view: ListView, revision: int) -> str:
        """The text of one copy at this revision. With links on, every live item carries a token made for this copy and revision."""
        if not self.bot:
            return render_copy(view, self.limit)
        if view.closed:
            self.tokens.retire_all(copy)
            return render_copy(view, self.limit)
        links = self.tokens.for_items(copy, revision, [item.number for item in view.items if not item.dropped and not item.removed])  # a struck item can't be ticked, so it has no link
        return render_copy(replace(view, items=tuple(replace(item, link=panel_url(self.bot, links[item.number])) if item.number in links else item for item in view.items)), self.limit)

    def tick(self) -> None:
        for step in (self._drafts, self._spread, self._unsync, self._post, self._message_ids, self._pin, self._edit, self._moved, self._unpin, self._acks, self._tl_timelines, self._tl_hosts, self._sync_hosts, self._sync_picked, self._tl_colors, self._tl_done, self._sync, self._sync_told):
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

    def _spread(self) -> None:
        """Give every open list a copy in each chat and topic with an active link to its Project (a new link gets the open lists).

        A whole-chat link is one copy in General, or the copy the list was made in anywhere in that chat. A chat linked to
        several Projects gets each list where that list's Project is linked.
        """
        with self.registry._transaction() as db:
            lists = db.execute("SELECT p.id, d.project_id FROM packages p JOIN deliverables d ON d.id = p.deliverable_id WHERE p.kind = 'list' AND p.state = 'open' ORDER BY p.rowid").fetchall()
            for list_id, project in lists:
                for chat, topic in db.execute("SELECT chat_id, topic_id FROM chat_links WHERE project_id = ? AND state = 'active' ORDER BY rowid", (project,)).fetchall():
                    covered = db.execute("SELECT 1 FROM list_copies WHERE list_id = ? AND chat_id = ? AND state = 'live' AND (? IS NULL OR topic_id = ?)", (list_id, chat, topic, topic)).fetchone()
                    if covered is None:
                        db.execute('INSERT INTO list_copies (list_id, chat_id, topic_id) VALUES (?, ?, ?)', (list_id, chat, topic))

    def _unsync(self) -> None:
        """Tell a copy once that it is no longer synced when its chat is no longer linked to the Project, then stop editing it."""
        with self.registry._transaction() as db:
            copies = db.execute(
                "SELECT c.id, c.list_id, c.notify_ref FROM list_copies c JOIN packages p ON p.id = c.list_id JOIN deliverables d ON d.id = p.deliverable_id "
                "WHERE c.state = 'live' AND p.state = 'open' AND NOT EXISTS (SELECT 1 FROM chat_links k WHERE k.project_id = d.project_id AND k.state = 'active' "
                "AND k.chat_id = c.chat_id AND (k.topic_id IS NULL OR k.topic_id = c.topic_id)) ORDER BY c.id").fetchall()
        for copy, list_id, ref in copies:
            view = self.lists.view(list_id)
            if ref is not None and view is not None:
                text = render_copy(view[0], self.limit).removesuffix(f'<i>{escape(FOOTER, quote=False)}</i>') + f'<i>{UNSYNCED}</i>'
                try:
                    self.gateway.edit(ref, text, [], f'list:unsync:{copy}')
                except GatewayRejected:
                    continue
            with self.registry._transaction() as db:
                db.execute("UPDATE list_copies SET state = 'unsynced' WHERE id = ?", (copy,))
            self.tokens.retire_all(copy)

    def _post(self) -> None:
        with self.registry._transaction() as db:
            copies = db.execute("SELECT id, list_id, chat_id, topic_id FROM list_copies WHERE notify_ref IS NULL AND state = 'live' ORDER BY id").fetchall()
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
            copies = db.execute("SELECT id, notify_ref FROM list_copies WHERE notify_ref IS NOT NULL AND message_id IS NULL AND state = 'live'").fetchall()
        for copy, ref in copies:
            try:
                state, message_id = self.gateway.state(ref)
            except GatewayRejected:
                continue
            if state == 'sent' and message_id is not None:
                with self.registry._transaction() as db:
                    db.execute('UPDATE list_copies SET message_id = ? WHERE id = ?', (message_id, copy))

    def _pin(self) -> None:
        """Pin each posted copy once. A refusal from Telegram (no pin rights, message gone) is final: it is marked -1 and not tried again."""
        with self.registry._transaction() as db:
            copies = db.execute("SELECT c.id, c.notify_ref FROM list_copies c JOIN packages p ON p.id = c.list_id WHERE c.state = 'live' AND c.pinned = 0 AND c.message_id IS NOT NULL AND p.state = 'open' ORDER BY c.id").fetchall()
        for copy, ref in copies:
            try:
                self.gateway.pin(ref, f'list:pin:{copy}')
            except GatewayRejected as refused:
                if not _final(refused):
                    continue
                pinned = -1
            else:
                pinned = 1
            with self.registry._transaction() as db:
                db.execute('UPDATE list_copies SET pinned = ? WHERE id = ?', (pinned, copy))

    def _unpin(self) -> None:
        """Unpin a copy that is no longer synced or has moved, and every copy of a closed list."""
        with self.registry._transaction() as db:
            copies = db.execute("SELECT c.id, c.notify_ref FROM list_copies c JOIN packages p ON p.id = c.list_id "
                                "WHERE c.pinned = 1 AND (c.state != 'live' OR p.state = 'closed') ORDER BY c.id").fetchall()
        for copy, ref in copies:
            try:
                self.gateway.unpin(ref, f'list:unpin:{copy}')
            except GatewayRejected as refused:
                if not _final(refused):
                    continue
            with self.registry._transaction() as db:
                db.execute('UPDATE list_copies SET pinned = 0 WHERE id = ?', (copy,))

    def _edit(self) -> None:
        """Make every posted copy show its list as it is now."""
        with self.registry._transaction() as db:
            copies = db.execute("SELECT c.id, c.list_id, c.notify_ref FROM list_copies c JOIN packages p ON p.id = c.list_id "
                                "WHERE c.notify_ref IS NOT NULL AND c.state = 'live' AND c.rendered_revision < p.revision ORDER BY c.id").fetchall()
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

    def _moved(self) -> None:
        """Edit each copy that `/up` replaced to "Moved ↓", with a link to the new copy, once the new copy has its Telegram id."""
        with self.registry._transaction() as db:
            copies = db.execute("SELECT c.id, c.list_id, c.notify_ref, n.chat_id, n.topic_id, n.message_id FROM list_copies c JOIN list_copies n ON n.id = c.moved_to "
                                "WHERE c.state = 'moved' AND c.moved_done = 0 AND c.notify_ref IS NOT NULL AND n.message_id IS NOT NULL ORDER BY c.id").fetchall()
        for copy, list_id, ref, chat, topic, message_id in copies:
            view = self.lists.view(list_id)
            if view is None:
                continue
            try:
                self.gateway.edit(ref, render_moved(view[0], _link(chat, topic, message_id)), [], f'list:moved:{copy}')
            except GatewayRejected as refused:
                if not _final(refused):
                    continue
            with self.registry._transaction() as db:
                db.execute('UPDATE list_copies SET moved_done = 1 WHERE id = ?', (copy,))
            self.tokens.retire_all(copy)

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

    def _tl_timelines(self) -> None:
        """Ask which stamped Timeline, one button each, for every new `/tl`."""
        with self.registry._transaction() as db:
            reads = db.execute("SELECT id, chat_id, topic_id, options FROM list_tl_reads WHERE state = 'pick-timeline' AND notify_ref IS NULL").fetchall()
        for read, chat, topic, options in reads:
            buttons = [[{'text': option['label'][:60], 'payload': f'list-tl:{read}:{n}'}] for n, option in enumerate(json.loads(options))]
            try:
                ref = self.gateway.notify(chat, 'Which Timeline?', buttons, f'list:tl:{read}', topic)
            except GatewayRejected:
                continue
            with self.registry._transaction() as db:
                db.execute('UPDATE list_tl_reads SET notify_ref = ? WHERE id = ?', (ref, read))
                LinkedChats._track(db, ref, chat, topic)

    def _tl_hosts(self) -> None:
        """When more than one Mac has the Project open in Resolve, ask which one reads the picked Timeline, one button each, on the
        "Which Timeline?" message."""
        with self.registry._transaction() as db:
            reads = db.execute("SELECT id, label, options, notify_ref FROM list_tl_reads WHERE state = 'pick-host'").fetchall()
        for read, label, options, ref in reads:
            buttons = [[{'text': option['label'][:60], 'payload': f'list-th:{read}:{n}'}] for n, option in enumerate(json.loads(options))]
            try:
                self.gateway.edit(ref, f'Timeline: {escape(str(label), quote=False)}\n{WHICH_MAC}', buttons, f'list:th:{read}')
            except GatewayRejected:
                continue
            with self.registry._transaction() as db:
                db.execute("UPDATE list_tl_reads SET state = 'which-host' WHERE id = ? AND state = 'pick-host'", (read,))

    def _sync_hosts(self) -> None:
        """When `/tlsync` or `/sync` found more than one Mac with the Project open, ask which one, one button each."""
        with self.registry._transaction() as db:
            asks = db.execute("SELECT id, chat_id, topic_id, options FROM list_tl_reads WHERE state = 'sync-pick-host'").fetchall()
        for ask, chat, topic, options in asks:
            buttons = [[{'text': option['label'][:60], 'payload': f'list-sh:{ask}:{n}'}] for n, option in enumerate(json.loads(options))]
            try:
                ref = self.gateway.notify(chat, WHICH_MAC, buttons, f'list:sh:{ask}', topic)
            except GatewayRejected:
                continue
            with self.registry._transaction() as db:
                db.execute("UPDATE list_tl_reads SET state = 'sync-which-host', notify_ref = ? WHERE id = ?", (ref, ask))
                LinkedChats._track(db, ref, chat, topic)

    def _sync_picked(self) -> None:
        """Replace the Mac buttons of a `/tlsync` or `/sync` question with the Mac tapped."""
        with self.registry._transaction() as db:
            asks = db.execute("SELECT id, notify_ref, summary FROM list_tl_reads WHERE state = 'sync-picked'").fetchall()
        for ask, ref, summary in asks:
            try:
                self.gateway.edit(ref, escape(str(summary), quote=False), [], f'list:sh-picked:{ask}')
            except GatewayRejected:
                continue
            with self.registry._transaction() as db:
                db.execute("UPDATE list_tl_reads SET state = 'closed' WHERE id = ?", (ask,))

    def _tl_colors(self) -> None:
        """When the T6 agent has read the markers of the picked Timeline, ask which color to import ("Cyan 22"). A read that
        failed or was dismissed, or a Timeline with no markers, is told in the chat and ends there."""
        with self.registry._transaction() as db:
            reads = db.execute("SELECT id, chat_id, topic_id, label, job_id, notify_ref FROM list_tl_reads WHERE state = 'reading'").fetchall()
        jobs = InternalJobQueue(self.registry)
        for read, chat, topic, label, job_id, picked_ref in reads:
            job = jobs.get(job_id, kind=MARKERS)
            if job is None or job.state not in ENDED:
                continue
            outcome: dict[str, Any] = cast(Any, job.result)['value'] if isinstance(job.result, dict) and isinstance(job.result.get('value'), dict) else {}
            markers: list[dict[str, Any]] = outcome['result']['markers'] if job.state == 'done' and isinstance(outcome.get('result'), dict) else []
            name = escape(str(label), quote=False)
            if not markers:
                reason = 'It has no markers.' if job.state == 'done' else escape(str(outcome.get('reason') or 'Resolve did not answer.'), quote=False)
                text, buttons, state, colors = f'Nothing to import from {name}. {reason}', [], 'failed', []
            else:
                colors = color_counts(m['color'] for m in markers)
                text = f"{name}: {' · '.join(f'{escape(color, quote=False)} {count}' for color, count in colors)}\nImport which color?"
                buttons = [[{'text': f'{color} {count}', 'payload': f'list-tc:{read}:{n}'}] for n, (color, count) in enumerate(colors)]
                state = 'pick-color'
            try:
                ref = self.gateway.notify(chat, text, buttons, f'list:tc:{read}', topic)
                self.gateway.edit(picked_ref, f'Timeline: {name}', [], f'list:tl-picked:{read}')
            except GatewayRejected:
                continue
            with self.registry._transaction() as db:
                db.execute('UPDATE list_tl_reads SET state = ?, markers = ?, colors = ?, color_ref = ? WHERE id = ?',
                           (state, json.dumps(markers), json.dumps(colors), ref, read))
                LinkedChats._track(db, ref, chat, topic)

    def _sync(self) -> None:
        """When the T6 agent has answered every read of a `/tlsync`, let the list follow the Timeline. A read that failed or was dismissed is told in
        the chat with the reason and leaves that Timeline's items as they were."""
        with self.registry._transaction() as db:
            syncs = db.execute("SELECT id, jobs FROM list_tl_syncs WHERE state = 'reading'").fetchall()
        jobs = InternalJobQueue(self.registry)
        for sync, planned in syncs:
            reads: dict[str, list[dict[str, Any]] | str] = {}
            for stamp, job_id in json.loads(planned).items():
                job = jobs.get(job_id, kind=MARKERS) if job_id is not None else None
                if job_id is None:
                    reads[stamp] = 'It is not stamped any more.'
                elif job is None or job.state not in ENDED:
                    break
                else:
                    outcome: dict[str, Any] = cast(Any, job.result)['value'] if isinstance(job.result, dict) and isinstance(job.result.get('value'), dict) else {}
                    result = outcome.get('result')
                    if job.state == 'done' and isinstance(result, dict) and isinstance(result.get('markers'), list):
                        reads[stamp] = result['markers']
                    else:
                        reads[stamp] = str(outcome.get('reason') or 'Resolve did not answer.')
            else:
                self.lists.finish_sync(sync, reads)

    def _sync_told(self) -> None:
        """Say in the chat what a `/tlsync` did."""
        with self.registry._transaction() as db:
            syncs = db.execute("SELECT id, chat_id, topic_id, summary FROM list_tl_syncs WHERE state = 'applied'").fetchall()
        for sync, chat, topic, summary in syncs:
            try:
                ref = self.gateway.notify(chat, escape(str(summary), quote=False), [], f'list:sync:{sync}', topic)
            except GatewayRejected:
                continue
            with self.registry._transaction() as db:
                db.execute("UPDATE list_tl_syncs SET state = 'closed', notify_ref = ? WHERE id = ?", (ref, sync))
                LinkedChats._track(db, ref, chat, topic)

    def _tl_done(self) -> None:
        """Replace the color buttons of an imported read with what was imported."""
        with self.registry._transaction() as db:
            reads = db.execute("SELECT id, color_ref, summary FROM list_tl_reads WHERE state = 'imported'").fetchall()
        for read, ref, summary in reads:
            try:
                self.gateway.edit(ref, escape(str(summary), quote=False), [], f'list:tl-done:{read}')
            except GatewayRejected:
                continue
            with self.registry._transaction() as db:
                db.execute("UPDATE list_tl_reads SET state = 'closed' WHERE id = ?", (read,))
