"""The worker side of ad-hoc lists (spec #739): post each copy, keep it equal to its list, react 👍 to commands.

`ListCopies.tick()` is one pass over the work the `list` verbs left in the database. Every step is safe to run again: a
send has a key from the copy, an edit a key from the copy and the revision it shows, a reaction a key from the command.
A gateway refusal of one item is left for the next tick and does not stop the others.

Later tickets add their steps here or beside it: the copies in every linked chat, pin and unpin (#743), "Moved ↓" (#747),
the closed notice (#744). `/tl` (#751) has three steps below: ask which Timeline, ask which marker color once the Resolve
worker's read is done, and close the conversation with what was imported. Each one reads the same `list_copies` rows, and every text comes from `render_copy`.
"""
from __future__ import annotations

import json
from html import escape
from typing import Any, cast

from t6.domain.list_rules import color_counts, render_copy
from t6.lists import Lists
from t6.registry.sqlite import SqliteProjectRegistry
from t6.resolve.stamp_jobs import QUEUE as RESOLVE_QUEUE
from t6.worker.gateway import GatewayClient, GatewayRejected
from t6.worker.internal_queue import InternalJobQueue
from t6.worker.linked_chats import LinkedChats


class ListCopies:
    def __init__(self, registry: SqliteProjectRegistry, gateway: GatewayClient) -> None:
        self.registry, self.gateway = registry, gateway
        self.lists = Lists(registry)

    def tick(self) -> None:
        for step in (self._drafts, self._post, self._message_ids, self._edit, self._acks, self._tl_timelines, self._tl_colors, self._tl_done, self._sync, self._sync_told):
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
                ref = self.gateway.notify(chat, render_copy(view[0]), [], f'list:post:{copy}', topic)
            except GatewayRejected:
                continue
            with self.registry._transaction() as db:
                db.execute('UPDATE list_copies SET notify_ref = ?, rendered_revision = ? WHERE id = ?', (ref, view[1], copy))
                LinkedChats._track(db, ref, chat, topic)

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
                self.gateway.edit(ref, render_copy(view[0]), [], f'list:edit:{copy}:{view[1]}')
            except GatewayRejected:
                continue
            with self.registry._transaction() as db:
                db.execute('UPDATE list_copies SET rendered_revision = ? WHERE id = ?', (view[1], copy))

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

    def _tl_colors(self) -> None:
        """When the Resolve worker has read the markers of the picked Timeline, ask which color to import ("Cyan 22"). A read that
        failed, or a Timeline with no markers, is told in the chat and ends there."""
        with self.registry._transaction() as db:
            reads = db.execute("SELECT id, chat_id, topic_id, label, job_id, notify_ref FROM list_tl_reads WHERE state = 'reading'").fetchall()
        jobs = InternalJobQueue(self.registry)
        for read, chat, topic, label, job_id, picked_ref in reads:
            job = jobs.get(job_id, queue=RESOLVE_QUEUE)
            if job is None or job.state not in ('done', 'dead'):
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
        """When the Resolve worker has answered every read of a `/tlsync`, let the list follow the Timeline. A read that failed is told in
        the chat with the reason and leaves that Timeline's items as they were."""
        with self.registry._transaction() as db:
            syncs = db.execute("SELECT id, jobs FROM list_tl_syncs WHERE state = 'reading'").fetchall()
        jobs = InternalJobQueue(self.registry)
        for sync, planned in syncs:
            reads: dict[str, list[dict[str, Any]] | str] = {}
            for stamp, job_id in json.loads(planned).items():
                job = jobs.get(job_id, queue=RESOLVE_QUEUE) if job_id is not None else None
                if job_id is None:
                    reads[stamp] = 'It is not stamped any more.'
                elif job is None or job.state not in ('done', 'dead'):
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
