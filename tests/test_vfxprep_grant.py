"""The `vfxprep_write` grant (#781): package-scoped, time-limited, owner-only, refused with `no_grant`, logged on the Package."""
import io
import json
import os
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from typing import Any
from unittest.mock import patch

from cli_api_fake import client_patch
from t6.apps.cli import main
from t6.persons.person import People
from t6.preview import PreviewTokens
from test_person import MemoryRegistry

PACKAGE = 't6k_vfxprep00000000000001'
OTHER = 't6k_vfxprep00000000000002'
NOW = 1_800_000_000.0


def iso(at: float) -> str:
    return datetime.fromtimestamp(at, timezone.utc).isoformat()


class VfxprepGrantTests(unittest.TestCase):
    def setUp(self) -> None:
        self.now = NOW
        self.registry = MemoryRegistry()
        self.registry._clock = lambda: self.now
        self.addCleanup(self.registry.db.close)
        with self.registry._transaction() as db:
            for person in ('owner', 'operator', 'editor', 'stranger'):
                db.execute("INSERT INTO persons VALUES (?, 'staff', '[]', '[]', NULL, 0, 1)", (person,))
            db.execute("INSERT INTO person_permissions VALUES ('owner', 'admin')")
            db.execute("INSERT INTO person_permissions VALUES ('operator', 'operator')")
            for package in (PACKAGE, OTHER):
                db.execute("INSERT INTO packages VALUES (?, 't6v_x', 'vfx_prep', 'owner', 'x', 'owner', NULL, '{}', '[]', 'prepared', NULL, 1)", (package,))
        self.people = People(self.registry, PreviewTokens('test'))

    def command(self, actor: str, *args: str) -> dict:  # type: ignore[type-arg]
        out, err = io.StringIO(), io.StringIO()
        env = {'T6_PREVIEW_SIGNING_KEY': 'test', 'T6_PERSON_ID': actor}
        with patch.dict(os.environ, env, clear=True), patch('t6.projects.registry.SqliteProjectRegistry', return_value=self.registry), \
             patch('t6.apps.cli._open_registry', return_value=self.registry), client_patch(lambda _token: None), \
             redirect_stdout(out), redirect_stderr(err):
            main(list(args))
        return json.loads(out.getvalue())  # type: ignore[no-any-return]

    def confirmed(self, actor: str, verb: str, *args: str) -> dict:  # type: ignore[type-arg]
        preview = self.command(actor, 'person', verb, *args)
        if preview['outcome'] != 'preview':
            return preview
        return self.command(actor, 'person', verb, *args, '--idempotency-key', preview['plan']['idempotency_key'], '--confirm', preview['token'])

    def grant(self, until: float = NOW + 3600, package: str = PACKAGE, actor: str = 'owner') -> dict:  # type: ignore[type-arg]
        return self.confirmed(actor, 'grant', 'editor', 'vfxprep_write', '--package', package, '--until', iso(until))

    def actions(self, package: str = PACKAGE) -> list[str]:
        return [entry.action for entry in reversed(self.registry.activity(package))]

    def refusal(self, person: str, package: str) -> Any:
        refused = self.people.vfxprep_write_refusal(person, package)
        assert refused is not None
        return refused

    def test_write_without_a_grant_is_refused_no_grant(self) -> None:
        refusal = self.refusal('editor', PACKAGE)
        self.assertEqual((refusal.rule, refusal.reason.startswith('editor')), ('no_grant', True))

    def test_grant_allows_that_package_only_and_the_owner_needs_none(self) -> None:
        self.assertEqual(self.grant()['outcome'], 'done')
        self.assertIsNone(self.people.vfxprep_write_refusal('editor', PACKAGE))
        self.assertEqual(self.refusal('editor', OTHER).rule, 'no_grant')
        self.assertEqual(self.refusal('stranger', PACKAGE).rule, 'no_grant')
        self.assertIsNone(self.people.vfxprep_write_refusal('owner', OTHER))

    def test_a_grant_expires_on_time_without_any_job(self) -> None:
        self.grant(until=NOW + 3600)
        self.now = NOW + 3599
        self.assertIsNone(self.people.vfxprep_write_refusal('editor', PACKAGE))
        self.now = NOW + 3600
        self.assertEqual(self.refusal('editor', PACKAGE).rule, 'no_grant')
        with self.registry._transaction() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM internal_jobs').fetchone(), (0,))

    def test_grant_revoke_and_expiry_appear_in_the_package_activity(self) -> None:
        self.grant(until=NOW + 3600)
        self.assertEqual(self.confirmed('owner', 'revoke', 'editor', 'vfxprep_write', '--package', PACKAGE)['outcome'], 'done')
        self.now = NOW + 10
        self.grant(until=NOW + 100)
        self.now = NOW + 5000  # read long after: the expiry is logged at its own time
        entries = list(reversed(self.registry.activity(PACKAGE)))
        self.assertEqual([e.action for e in entries], ['vfxprep_grant', 'vfxprep_revoke', 'vfxprep_grant', 'vfxprep_grant_expired'])
        self.assertEqual(entries[-1].at, NOW + 100)
        self.assertEqual(self.registry.activity(OTHER), ())
        self.registry.activity(PACKAGE)
        self.assertEqual(self.actions().count('vfxprep_grant_expired'), 1)

    def test_a_revoked_grant_is_not_logged_as_expired(self) -> None:
        self.grant(until=NOW + 100)
        self.confirmed('owner', 'revoke', 'editor', 'vfxprep_write', '--package', PACKAGE)
        self.now = NOW + 500
        self.assertEqual(self.refusal('editor', PACKAGE).rule, 'no_grant')
        self.assertEqual(self.actions(), ['vfxprep_grant', 'vfxprep_revoke'])

    def test_only_the_owner_can_grant_or_revoke(self) -> None:
        for actor in ('operator', 'editor', 'stranger'):
            self.assertEqual(self.grant(actor=actor)['outcome'], 'refused', actor)
        self.grant()
        for actor in ('operator', 'editor'):
            result = self.confirmed(actor, 'revoke', 'editor', 'vfxprep_write', '--package', PACKAGE)
            self.assertEqual((result['outcome'], result['rule']), ('refused', 'permission'))
        self.assertIsNone(self.people.vfxprep_write_refusal('editor', PACKAGE))

    def test_grant_is_preview_then_confirm_bound_to_the_plan(self) -> None:
        args = ('person', 'grant', 'editor', 'vfxprep_write', '--package', PACKAGE, '--until', iso(NOW + 3600))
        preview = self.command('owner', *args)
        self.assertEqual(preview['outcome'], 'preview')
        self.assertIsNotNone(self.refusal('editor', PACKAGE))
        longer = ('person', 'grant', 'editor', 'vfxprep_write', '--package', PACKAGE, '--until', iso(NOW + 7200))
        result = self.command('owner', *longer, '--idempotency-key', preview['plan']['idempotency_key'], '--confirm', preview['token'])
        self.assertEqual(result['outcome'], 'refused')

    def test_grant_needs_an_existing_package_and_a_future_offset_time(self) -> None:
        self.assertEqual(self.grant(package='t6k_missing')['rule'], 'package')
        self.assertEqual(self.grant(until=NOW - 1)['rule'], 'until')
        naive = self.command('owner', 'person', 'grant', 'editor', 'vfxprep_write', '--package', PACKAGE, '--until', '2027-01-01T00:00:00')
        self.assertEqual(naive['rule'], 'until')
        missing = self.command('owner', 'person', 'grant', 'editor', 'vfxprep_write', '--package', PACKAGE)
        self.assertEqual(missing['rule'], 'until')

    def test_revoke_without_a_live_grant_is_refused(self) -> None:
        result = self.command('owner', 'person', 'revoke', 'editor', 'vfxprep_write', '--package', PACKAGE)
        self.assertEqual(result['rule'], 'no_grant')

    def test_other_permissions_take_no_package_or_time(self) -> None:
        result = self.command('owner', 'person', 'grant', 'editor', 'bookings', '--package', PACKAGE)
        self.assertEqual(result['rule'], 'input')
        self.assertEqual(self.confirmed('owner', 'grant', 'editor', 'bookings')['outcome'], 'done')

    def test_a_plain_permission_write_sends_exactly_the_values_it_sent_before_the_grant_existed(self) -> None:
        from t6.verbs import PersonPermissionInput, person_permission
        sent: list[dict] = []  # type: ignore[type-arg]

        class Recorder:
            def write(self, verb: str, values: dict, **_: object) -> None:  # type: ignore[type-arg]
                sent.append(values)

        with patch.dict(os.environ, {'T6_PREVIEW_SIGNING_KEY': 'k'}):
            recorder: Any = Recorder()
            person_permission(recorder, 'grant', PersonPermissionInput(person_id='editor', permission='bookings'), actor='owner')
            person_permission(recorder, 'grant', PersonPermissionInput(person_id='editor', permission='vfxprep_write', package=PACKAGE, until='2030-01-01T00:00:00+00:00'),
                              actor='owner')
        self.assertEqual(sent, [{'person_id': 'editor', 'permission': 'bookings'},
                                {'person_id': 'editor', 'permission': 'vfxprep_write', 'package': PACKAGE, 'until': '2030-01-01T00:00:00+00:00'}])

    def test_scoped_grant_is_not_a_standing_permission(self) -> None:
        self.grant()
        with self.registry._transaction() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM person_permissions WHERE permission = 'vfxprep_write'").fetchone(), (0,))

    def test_services_hold_no_grant(self) -> None:
        self.assertEqual(self.refusal('gateway', PACKAGE).rule, 'no_grant')


if __name__ == '__main__':
    unittest.main()
