"""`drive approve undo` through the HTTP verbs; all records and photos are synthetic (#829)."""
import base64
import contextlib
import io
import json
import os
import struct
import unittest
import zlib
from typing import Any
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import test_drive_guesses as guess_tests
from test_drive_reload import HEADER
from test_llm_drive_photo import photo

from t6.apps.cli import _build_parser, main

POSTS = {'picked': 'OUT SYN D01\nR: Synthetic recipient', 'typed': 'OUT Unmatched zebra\nR: Synthetic recipient',
         'new': 'OUT Unmatched unicorn\nR: Synthetic recipient', 'not_a_drive': 'OUT Unmatched kettle\nR: Synthetic recipient'}


class DriveApproveUndoTests(guess_tests.DriveGuessFixture):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(patch.dict(os.environ, {'T6_DRIVE_PHOTO_DIR': str(self.folder / 'photos')}))
        self.workbook({'SYNTHETIC SHOW': [HEADER, ['SYN D01', 'SAMPLE-01'], ['SYN D02', 'SAMPLE-02']]})
        self.reload()
        self.writes = 0
        ids = self.inventory()
        self.first, self.second = ids['SYN D01']['id'], ids['SYN D02']['id']

    def send(self, path: str, secret: str = 'synthetic-keeper', **values: Any) -> dict[str, Any]:
        request = Request(f'http://127.0.0.1:{self.server.server_port}/v1/{path}', data=json.dumps(values).encode(),
                          headers={'Authorization': 'Bearer ' + secret})
        try:
            response = urlopen(request)
        except HTTPError as error:
            response = error
        with response:
            return dict(json.load(response))

    def confirmed(self, path: str, **values: Any) -> None:
        self.writes += 1
        values['idempotency_key'] = f'synthetic-write-{self.writes}'
        preview = self.send(path, **values)
        self.assertEqual(preview['outcome'], 'preview', preview)
        done = self.send(path, **values, confirm=preview['token'])
        self.assertEqual(done['outcome'], 'done', done)

    def state(self) -> dict[str, Any]:
        """Everything an Approval may change on the Drives, without the history that stays."""
        found = {}
        for drive in (self.first, self.second):
            detail = self.http('drive/get', drive=drive)
            found[drive] = (detail['drive'], detail['assignments'], detail['short_names'], detail['reference_photo'])
        return found

    def log(self) -> list[dict[str, Any]]:
        return list(self.http('movement/list')['movements'])

    def undo(self, capture: str, item: int = 0) -> dict[str, Any]:
        return self.http('drive/approve/undo', capture=capture, item=item)

    def refused(self, capture: str, rule: str, *wording: str) -> None:
        before = (self.state(), self.log(), self.inbox(), self.http('drive/matches'))
        answer = self.send('drive/approve/undo', capture=capture, item=0)
        self.assertEqual((answer['outcome'], answer.get('rule')), ('refused', rule), answer)
        for words in wording:
            self.assertIn(words, answer['reason'])
        self.assertEqual((self.state(), self.log(), self.inbox(), self.http('drive/matches')), before)

    def choice(self, kind: str) -> dict[str, Any]:
        return {'picked': {'choice': 'drive', 'drive': self.first}, 'typed': {'choice': 'drive', 'typed': 'SAMPLE-02'},
                'new': {'choice': 'new', 'label': 'Synthetic new box', 'serial': 'SAMPLE-NEW'},
                'not_a_drive': {'choice': 'not_a_drive'}}[kind]

    def test_each_settling_choice_is_undone_and_the_item_and_drives_are_as_before(self) -> None:
        self.confirmed('drive/edit', drive=self.first, office_location='TABLE')
        self.confirmed('drive/edit', drive=self.second, office_location='SHELF')
        for kind in POSTS:
            with self.subTest(kind=kind):
                capture = self.capture(POSTS[kind], photo='')['capture']
                inbox, state, log = self.inbox(), self.state(), self.log()
                self.http('drive/approve', capture=capture, item=0, **self.choice(kind))
                approved = self.log()
                undone = self.undo(capture)
                self.assertEqual((undone['capture'], undone['item'], undone['state']), (capture, 0, 'open'))
                self.assertEqual(self.inbox(), inbox)
                self.assertEqual(self.state(), state)
                added = [m for m in self.log() if m['id'] not in {old['id'] for old in approved}]
                if kind == 'not_a_drive':
                    self.assertEqual((added, self.log()), ([], approved))
                else:
                    (made,) = [m for m in approved if m['id'] not in {old['id'] for old in log}]
                    (correction,) = added
                    self.assertEqual((correction['corrects'], correction['drive']), (made['id'], None))
                    self.assertIn(made['id'], [m['id'] for m in self.log()])
                self.http('drive/capture/undo', capture=capture)

    def test_undoing_an_approved_guess_keeps_its_movement_to_review(self) -> None:
        capture = self.capture('OUT SYN D01\nR: Synthetic recipient')['capture']
        (guessed,) = self.log()
        inbox, state = self.inbox(), self.state()
        self.assertTrue(guessed['to_review'])
        self.http('drive/approve', capture=capture, item=0, choice='drive', drive=self.first)
        self.assertFalse(self.log()[0]['to_review'])
        self.undo(capture)
        self.assertEqual(self.log(), [guessed])
        self.assertEqual((self.inbox(), self.state()), (inbox, state))

    def test_undoing_a_switch_or_not_a_drive_puts_guess_one_back_in_effect(self) -> None:
        for values in ({'choice': 'drive', 'typed': 'SAMPLE-02'}, {'choice': 'not_a_drive'},
                       {'choice': 'new', 'label': 'Synthetic new box'}):
            with self.subTest(choice=values['choice']):
                capture = self.capture('OUT SYN D01\nR: Synthetic recipient')['capture']
                guessed = self.log()[-1]
                inbox, state = self.inbox(), self.state()
                self.assertEqual(guessed['drive'], self.first)
                self.http('drive/approve', capture=capture, item=0, **values)
                switched = self.log()[-1]
                result = self.undo(capture)
                restored = self.log()[-1]
                self.assertEqual((restored['corrects'], restored['drive'], restored['to_review']), (switched['id'], self.first, True))
                self.assertEqual((result['drive'], result['movement']), (self.first, restored['id']))
                for key in ('label', 'on', 'direction', 'person', 'project', 'capture', 'posted_at'):
                    self.assertEqual(restored[key], guessed[key], key)
                self.assertIn(guessed['id'], [m['id'] for m in self.log()])
                self.assertEqual((self.inbox(), self.state()), (inbox, state))
                self.http('drive/capture/undo', capture=capture)

    def test_undoing_new_removes_the_drive_and_frees_its_serial(self) -> None:
        capture = self.capture(POSTS['new'], photo='')['capture']
        values = dict(capture=capture, item=0, **self.choice('new'))
        made = self.http('drive/approve', **values)['drive']
        self.undo(capture)
        self.assertNotIn(made, [d['id'] for d in self.http('drive/list')['drives']])
        self.assertEqual(self.http('drive/find', serial='SAMPLE-NEW')['matches'], [])
        self.assertEqual(self.http('drive/shipments')['shipments'], [])
        with self.registry._transaction() as db:  # no verb reads the audit log
            actions = [row[0] for row in db.execute('SELECT action FROM audit WHERE project_id=? ORDER BY id', (made,))]
        self.assertEqual(actions, ['drive_add', 'drive_remove'])
        again = self.http('drive/approve', **values)
        self.assertEqual(again['state'], 'approved')
        self.assertEqual(self.http('drive/get', drive=again['drive'])['drive']['serial'], 'SAMPLE-NEW')

    def image(self, comment: str) -> str:
        data = photo(str(self.folder)).data
        chunk = b'tEXt' + b'Comment\x00' + comment.encode()
        return base64.b64encode(data[:-12] + struct.pack('>I', len(chunk) - 4) + chunk
                                + struct.pack('>I', zlib.crc32(chunk)) + data[-12:]).decode()

    def approve_photo(self, comment: str) -> str:
        capture = self.capture('OUT MC7 D21\nR: Synthetic recipient', photo=self.image(comment))['capture']
        self.http('drive/approve', capture=capture, item=0, choice='drive', drive=self.first)
        return str(capture)

    def test_undo_takes_back_the_short_name_and_reference_photo(self) -> None:
        first = self.approve_photo('first')
        self.undo(first)
        self.assertEqual((self.state()[self.first][2], self.state()[self.first][3]), ([], None))
        self.http('drive/capture/undo', capture=first)
        self.approve_photo('second')
        names = self.state()[self.first][2]
        image = self.http('drive/reference-photo', drive=self.first)
        third = self.approve_photo('third')
        self.undo(third)
        self.assertEqual(self.state()[self.first][2], names)
        self.assertEqual(self.http('drive/reference-photo', drive=self.first), image)
        self.assertEqual(len(list((self.folder / 'photos').rglob('*.png'))), 1)

    def test_replaced_photo_files_are_dropped_once_no_undo_needs_them(self) -> None:
        for number in range(4):
            self.approve_photo(f'photo {number}')
        self.assertEqual(len(list((self.folder / 'photos').rglob('*.png'))), 2)

    def test_accuracy_log_leaves_out_an_undone_approval(self) -> None:
        capture = self.capture(POSTS['typed'], photo='')['capture']
        self.http('drive/approve', capture=capture, item=0, choice='none')
        kept = self.http('drive/matches')
        self.http('drive/approve', capture=capture, item=0, **self.choice('typed'))
        self.undo(capture)
        self.assertEqual(self.http('drive/matches'), kept)

    def test_anything_newer_on_a_touched_drive_refuses_the_undo(self) -> None:
        project = self.project('Synthetic Nebula', 'SNB')

        def later_movement() -> None:
            other = self.capture('OUT Unmatched other\nR: Synthetic recipient', photo='')['capture']
            self.http('drive/approve', capture=other, item=0, choice='drive', drive=self.second)

        def later_edit() -> None:
            self.confirmed('drive/edit', drive=self.second, remarks='Synthetic remark')

        def later_assignment() -> None:
            self.confirmed('drive/assign', drive=self.second, project=project, label='Synthetic use', role='swing')

        def later_scan() -> None:
            self.confirmed('drive/catalog-snapshot', drive=self.second, captured_on='2026-11-25', entries=[], root_path='/synthetic')

        def later_custody() -> None:
            self.confirmed('drive/retire', drive=self.second, project=project, reason='lost')

        for later, wording in ((later_movement, 'Movement'), (later_edit, 'drive edit'), (later_assignment, 'Assignment'),
                               (later_scan, 'scan'), (later_custody, 'custody event')):
            with self.subTest(wording=wording):
                self.reload(f'synthetic-newer-{self.sequence}')
                capture = self.capture('OUT SYN D01\nR: Synthetic recipient')['capture']
                # the Approval switches from guess 1, so it touches both Drives; only the picked one gets something newer
                self.second = self.inventory()['SYN D02']['id']
                self.first = self.inventory()['SYN D01']['id']
                self.http('drive/approve', capture=capture, item=0, choice='drive', drive=self.second)
                later()
                self.refused(capture, 'newer', wording)

    def test_a_later_confirmation_of_a_guess_on_the_drive_refuses_the_undo(self) -> None:
        one = self.capture('OUT SYN D01\nR: Synthetic recipient')['capture']
        two = self.capture('OUT SYN D01\nR: Synthetic recipient')['capture']
        self.http('drive/approve', capture=one, item=0, choice='drive', drive=self.first)
        self.http('drive/approve', capture=two, item=0, choice='drive', drive=self.first)
        self.refused(one, 'newer', 'Approval')

    def test_an_approval_without_a_kept_state_none_or_no_approval_is_refused(self) -> None:
        capture = self.capture(POSTS['typed'], photo='')['capture']
        self.refused(capture, 'approval', 'no Approval')
        self.http('drive/approve', capture=capture, item=0, choice='none')
        self.refused(capture, 'approval', 'None')
        self.http('drive/approve', capture=capture, item=0, **self.choice('typed'))
        with self.registry._transaction() as db:  # as an Approval made before this verb was left
            db.execute('UPDATE drive_match_approvals SET earlier=NULL')
        self.refused(capture, 'approval', 'not kept')
        self.assertEqual(self.send('drive/approve/undo', capture=capture, item=7)['rule'], 'item')
        self.assertEqual(self.send('drive/approve/undo', capture='capture_missing', item=0)['rule'], 'capture')

    def test_undo_twice_writes_nothing_more_and_the_item_can_be_approved_again(self) -> None:
        capture = self.capture(POSTS['typed'], photo='')['capture']
        values = dict(capture=capture, item=0, **self.choice('typed'))
        self.http('drive/approve', **values)
        first = self.undo(capture)
        log = self.log()
        self.assertEqual(self.undo(capture), first)
        self.assertEqual(self.log(), log)
        self.assertEqual(self.http('drive/approve', **values)['state'], 'approved')
        self.assertEqual(len(self.log()), len(log) + 1)
        self.assertEqual(self.undo(capture)['state'], 'open')

    def test_retries_neither_move_twice_nor_revive_or_undo_again(self) -> None:
        capture = self.capture(POSTS['typed'], photo='')['capture']
        values = dict(capture=capture, item=0, idempotency_key='synthetic-approve', **self.choice('typed'))
        approved = self.http('drive/approve', **values)
        log = self.log()
        self.assertEqual(self.http('drive/approve', **values), approved)
        self.assertEqual(self.log(), log)
        undo = dict(capture=capture, item=0, idempotency_key='synthetic-undo')
        undone = self.http('drive/approve/undo', **undo)
        log = self.log()
        self.http('drive/approve', **values)  # the late retry of the undone Approval
        self.assertEqual((self.log(), [i['capture'] for i in self.inbox()]), (log, [capture]))
        other = self.send('drive/approve', **{**values, 'choice': 'not_a_drive'})
        self.assertEqual(other['rule'], 'idempotency_key')
        self.http('drive/approve', **{**values, 'idempotency_key': 'synthetic-approve-again'})
        log = self.log()
        self.assertEqual(self.http('drive/approve/undo', **undo), undone)
        self.assertEqual((self.log(), self.inbox()), (log, []))

    def test_capture_undo_after_an_undone_approval_ends_the_separate_undo(self) -> None:
        original = self.state()[self.first]
        capture = self.capture('OUT SYN D01\nR: Synthetic recipient')['capture']
        before = self.state()[self.second]
        self.http('drive/approve', capture=capture, item=0, choice='drive', drive=self.second)
        self.undo(capture)
        self.assertEqual(self.http('drive/capture/undo', capture=capture)['state'], 'undone')
        self.assertEqual(self.state()[self.second], before)
        self.assertEqual(self.state()[self.first], original)  # guess 1 is back as before the Capture
        self.assertEqual(self.inbox(), [])
        self.refused(capture, 'capture_undone', 'Capture was undone')

    def test_only_a_drives_caller_undoes(self) -> None:
        capture = self.capture(POSTS['typed'], photo='')['capture']
        self.http('drive/approve', capture=capture, item=0, **self.choice('typed'))
        answer = self.send('drive/approve/undo', 'synthetic-gateway', capture=capture, item=0)
        self.assertEqual(answer['outcome'], 'refused', answer)
        self.assertEqual(self.inbox(), [])


class DriveApproveUndoCLITests(unittest.TestCase):
    def test_the_undo_is_typed_as_drive_approve_undo(self) -> None:
        parser = _build_parser()
        args = parser.parse_args(['drive', 'approve', 'undo', '--capture', 'capture_synthetic', '--item', '0'])
        self.assertEqual((args.registered_verb.noun, args.registered_verb.verb), ('drive', 'approve undo'))
        self.assertEqual((args.capture, args.item), ('capture_synthetic', 0))
        approve = parser.parse_args(['drive', 'approve', '--capture', 'capture_synthetic', '--item', '0', '--choice', 'none'])
        self.assertEqual(approve.registered_verb.verb, 'approve')

    def test_approve_still_requires_its_arguments(self) -> None:
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            status = main(['drive', 'approve', '--capture', 'capture_synthetic', '--item', '0'])
        self.assertEqual(status, 2)
        self.assertIn('--choice', errors.getvalue())

