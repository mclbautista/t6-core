"""The time-limited, package-scoped `vfxprep_write` grant (#781, spec #771)."""
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from test_person import MemoryRegistry
from t6.person import People
from t6.preview import PreviewTokens
from t6.verbs import Done, Outcome, Preview, Refused, VERBS, PersonPermissionInput, invoke

T0 = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc).timestamp()
HOUR = 3600.0


def iso(at: float) -> str:
    return datetime.fromtimestamp(at, timezone.utc).isoformat()


class VfxprepGrantTests(unittest.TestCase):
    def setUp(self) -> None:
        env = patch.dict('os.environ', {'T6_PREVIEW_SIGNING_KEY': 'secret'})
        env.start()
        self.addCleanup(env.stop)
        self.now = T0
        self.registry = MemoryRegistry()
        self.addCleanup(self.registry.db.close)
        self.registry._clock = lambda: self.now
        with self.registry._transaction() as db:
            for person in ('owner', 'operator', 'editor', 'other'):
                db.execute("INSERT INTO persons VALUES (?, 'staff', '[]', '[]', NULL, 0, 1)", (person,))
            db.execute("INSERT INTO person_permissions VALUES ('owner', 'admin')")
            db.execute("INSERT INTO person_permissions VALUES ('operator', 'operator')")
            db.execute("INSERT INTO projects VALUES ('proj', 1, 'SHOW', 'SHOW', 'in', 0)")
            db.execute("INSERT INTO deliverables VALUES ('del', 'proj', 'FTR', NULL, NULL, NULL)")
            for package, kind in (('pkg', 'vfx_prep'), ('pkg2', 'vfx_prep'), ('delivery', 'delivery')):
                db.execute("INSERT INTO packages VALUES (?, 'del', ?, 'owner', 'x', 'owner', NULL, '{}', '[]', 'prepared', NULL, 1)", (package, kind))
        self.people = People(self.registry, PreviewTokens('secret'))

    def invoke(self, verb: str, actor: str, *, package: str | None = 'pkg', expires: float | None = T0 + 8 * HOUR,
               person: str = 'editor', key: str | None = None, token: str | None = None) -> Outcome:
        entry = next(v for v in VERBS if (v.noun, v.verb) == ('person', verb))
        inputs = PersonPermissionInput(person_id=person, permission='vfxprep_write', package=package,
                                       expires_at=None if expires is None else iso(expires), idempotency_key=key, confirm=token)
        return invoke(entry, inputs, actor=actor, people=self.people, open_notion=lambda: None)

    def write(self, verb: str, actor: str = 'owner', **kwargs: object) -> Outcome:
        preview = self.invoke(verb, actor, **kwargs)  # type: ignore[arg-type]
        if not isinstance(preview, Preview):
            return preview
        return self.invoke(verb, actor, key=preview.plan['idempotency_key'], token=preview.token, **kwargs)  # type: ignore[arg-type]

    def refusal(self, actor: str = 'editor', package: str = 'pkg') -> Refused | None:
        return self.people.vfxprep_write_refusal(actor, package)

    def actions(self) -> list[str]:
        return [a.action for a in self.registry.activity('proj') if a.subject_id == 'pkg']

    def test_write_without_a_live_grant_is_refused_with_no_grant(self) -> None:
        refusal = self.refusal()
        assert refusal is not None
        self.assertEqual(refusal.rule, 'no_grant')

    def test_grant_is_scoped_to_its_person_and_package(self) -> None:
        self.assertIsInstance(self.write('grant'), Done)
        self.assertIsNone(self.refusal())
        refusal = self.refusal(package='pkg2')
        assert refusal is not None
        self.assertEqual(refusal.rule, 'no_grant')
        self.assertEqual(self.refusal('other').rule, 'no_grant')  # type: ignore[union-attr]

    def test_grant_expires_on_time_without_any_job(self) -> None:
        self.write('grant')
        self.now = T0 + 8 * HOUR - 1
        self.assertIsNone(self.refusal())
        self.now = T0 + 8 * HOUR
        refusal = self.refusal()
        assert refusal is not None
        self.assertEqual(refusal.rule, 'no_grant')

    def test_only_the_owner_grants_or_revokes(self) -> None:
        for actor in ('operator', 'editor'):
            for verb in ('grant', 'revoke'):
                outcome = self.invoke(verb, actor)
                self.assertIsInstance(outcome, Refused, (actor, verb))
        self.write('grant')
        self.assertIsInstance(self.invoke('revoke', 'operator'), Refused)
        self.assertIsNone(self.refusal())

    def test_revoke_ends_the_grant(self) -> None:
        self.write('grant')
        self.assertIsInstance(self.write('revoke'), Done)
        self.assertEqual(self.refusal().rule, 'no_grant')  # type: ignore[union-attr]
        again = self.invoke('revoke', 'owner')
        self.assertIsInstance(again, Refused)

    def test_the_owner_needs_no_grant(self) -> None:
        self.assertIsNone(self.refusal('owner'))

    def test_grant_revoke_and_expiry_appear_in_the_package_activity(self) -> None:
        self.write('grant')
        self.now = T0 + HOUR
        self.write('revoke')
        self.write('grant', person='other', expires=T0 + 2 * HOUR)
        self.now = T0 + 3 * HOUR
        self.assertEqual(self.actions(), ['package_grant_expired', 'package_grant', 'package_revoke', 'package_grant'])
        expired = next(a for a in self.registry.activity('proj') if a.action == 'package_grant_expired')
        self.assertEqual(expired.at, T0 + 2 * HOUR)
        self.assertIn('other', expired.summary)
        self.assertEqual(self.actions().count('package_grant_expired'), 1)  # read twice: recorded once

    def test_expiry_is_recorded_when_a_write_notices_it(self) -> None:
        self.write('grant')
        self.now = T0 + 9 * HOUR
        self.refusal()
        self.refusal()
        with self.registry._transaction() as db:
            n = db.execute("SELECT COUNT(*) FROM activity WHERE action = 'package_grant_expired'").fetchone()[0]
        self.assertEqual(n, 1)

    def test_grant_needs_a_vfx_prep_package_and_a_future_expiry(self) -> None:
        for kwargs in ({'package': None}, {'package': 'nope'}, {'package': 'delivery'}, {'expires': None}, {'expires': T0}, {'expires': T0 - HOUR}):
            self.assertIsInstance(self.invoke('grant', 'owner', **kwargs), Refused, kwargs)
        bad = self.invoke('grant', 'owner', person='nobody')
        self.assertIsInstance(bad, Refused)

    def test_a_second_live_grant_for_the_same_person_and_package_is_refused(self) -> None:
        self.write('grant')
        self.assertIsInstance(self.invoke('grant', 'owner'), Refused)

    def test_package_and_expiry_belong_to_this_permission_only(self) -> None:
        entry = next(v for v in VERBS if (v.noun, v.verb) == ('person', 'grant'))
        inputs = PersonPermissionInput(person_id='editor', permission='drives', package='pkg')
        self.assertIsInstance(invoke(entry, inputs, actor='owner', people=self.people, open_notion=lambda: None), Refused)


if __name__ == '__main__':
    unittest.main()
