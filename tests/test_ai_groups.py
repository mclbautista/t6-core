"""Every write verb declares what an AI agent may do with it (#954, groups of spec #873)."""
import contextlib
import io
import json
import unittest
from dataclasses import replace
from unittest.mock import patch

from t6 import verbs
from t6.apps import cli


def _group(groups: str) -> set[str]:
    """'noun: verb, verb; noun: verb' as {'noun verb', ...}."""
    return {f'{noun.strip()} {verb.strip()}' for part in groups.split(';') for noun, names in [part.split(':')] for verb in names.split(',')}


# The list the owner accepted in #873, with `drive approve` and `drive approve undo` in `alone` (#954, after #829).
GROUPS = {
    'alone': _group(
        'list: make, add, tick, untick, drop, copy, sync, resync, detach; transcript: create, speakers, translate;'
        'drive: mapping propose, receive, release, return, assign, unassign, add, edit, promote-serial, catalog-snapshot, approve, approve undo;'
        'movement: correct; contact: create; swing: assign, unassign, return; media: unlink; bay: book, stamps refresh; booking: move, extend;'
        'version: add; jo: draft, raise, assign, reassign, note, submit, block, unblock, delay, format; deliverable: define, edit;'
        'meeting-notes: append; person: shift; crm: snooze, unsnooze, log, update, done, cancel; package: prepare; lead: capture, defer, undo; bill: add, update, remove, undo;'
        'concern: record-message, raise, note, resolve, reopen; camera: enrich; vfxprep: plan, job, read; change: confirm'),
    'tap': _group(
        'list: up, owner, close; drive: mapping apply, reload, retire, recycle; media: link; frameio: project link, project unlink;'
        'timeline: link, restamp; booking: cancel; abang: request, cancel; version: lock; approval: request;'
        'deliverable: milestone record, miss, delay, deliver, rebind; meeting-notes: trash, mark-sent;'
        'person: add, create, master-brief, assign, unassign; machine: edit;'
        'project: link-chat, unlink-chat, start, archive, hold, resume; queue: dismiss; package: check, handoff, accept, reject;'
        'jo: close, cancel; vfxprep: prepare, export, mark, nest, rename, check, undo; lead: move'),
    'never': _group('abang: accept; approval: grant, deny; person: rebind, set-google, set-telegram, classify, grant, revoke; vfxprep: restore'),
    'not_offered': _group(
        'list: import; drive: capture, capture undo, capture photo, reference-photo; movement: photo-add, photo-get, photo-delete;'
        'bay: scan report; schedule: snapshot; meeting-notes: create; llm: run, decide, filter; machine: sync; concern: scan, observe'),
}


def _name(entry: verbs.Verb) -> str:
    return f'{entry.noun} {entry.verb}'


class AIGroupTests(unittest.TestCase):
    def test_every_write_verb_has_a_group(self) -> None:
        missing = [_name(v) for v in verbs.VERBS if not v.read_only and v.ai_group is None]
        self.assertEqual(missing, [], 'give each a group: see ADR 0005, "AI agent groups"')

    def test_write_verbs_have_the_accepted_groups(self) -> None:
        for group, expected in GROUPS.items():
            with self.subTest(group=group):
                self.assertEqual({_name(v) for v in verbs.VERBS if v.ai_group == group}, expected)

    def test_read_verbs_have_no_group(self) -> None:
        self.assertEqual([_name(v) for v in verbs.VERBS if v.read_only and v.ai_group is not None], [])

    def test_t6_commands_shows_the_group(self) -> None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(['commands', '--json']), 0)
        shown = {(e['noun'], e['verb']): e['ai_group'] for e in json.loads(out.getvalue())}
        self.assertEqual(shown['jo', 'note'], 'alone')
        self.assertEqual(shown['jo', 'close'], 'tap')
        self.assertEqual(shown['person', 'grant'], 'never')
        self.assertEqual(shown['llm', 'run'], 'not_offered')
        self.assertIsNone(shown['jo', 'get'])

    def test_a_write_verb_without_a_group_is_closed(self) -> None:
        new = replace(next(v for v in verbs.VERBS if _name(v) == 'jo note'), verb='new-write', ai_group=None)
        with patch.object(verbs, 'VERBS', (*verbs.VERBS, new)):
            shown = {(e['noun'], e['verb']): e['ai_group'] for e in verbs.catalogue()}
        self.assertEqual(shown['jo', 'new-write'], 'not_offered')
