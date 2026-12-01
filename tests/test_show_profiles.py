import unittest
from typing import Any

from t6.ids import EntityKind, T6Id
from t6.domain.vfxprep_rules import CategoryRule
from t6.notion.package_specs import PackageSpecReader
from t6.notion.show_profiles import ShowProfileReader, studio_profile
from t6.notion.testing import FakeNotion, package_spec_properties, show_profile_properties
from t6.package import PackageStore
from t6.preview import PreviewTokens
from t6.registry import Registered
from t6.verbs import Ambiguous, Done, Preview, Refused
from test_person import MemoryRegistry

SHOW = 'aaaaaaaa-0000-0000-0000-000000000001'


class ShowProfileReaderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fake = FakeNotion()
        self.fake.add_snapshot_data_source('profiles', 'show_profiles')
        notion = self.fake.client()
        self.addCleanup(notion.close)
        self.reader = ShowProfileReader(notion, 'profiles')

    def test_a_show_with_no_page_gets_no_profile_and_the_studio_sop_applies(self) -> None:
        self.assertEqual(self.reader.find(SHOW), ())
        self.assertEqual(studio_profile().track_names, (('V1', 'PL01'), ('V2', 'EL01')))

    def test_empty_fields_take_the_studio_defaults(self) -> None:
        page = self.fake.add_page('profiles', show_profile_properties(version='1', project=SHOW))
        profile, = self.reader.find(SHOW)
        self.assertEqual(profile.page_id, page['id'])
        self.assertEqual(profile.version, '1')
        self.assertEqual({**vars_of(profile), 'page_id': None, 'version': 'sop'}, vars_of(studio_profile()))

    def test_filled_fields_win_over_the_defaults(self) -> None:
        self.fake.add_page('profiles', show_profile_properties(
            version='2', project=SHOW, graphics_track='V5', track_names='V1=BG01\nV3 = EL01', shot_code_pattern=r'[A-Z]{3}\d{4}',
            frame_rate='23.976', naming_pattern='{shot}_{track}', category_rules='CLEANUP | 2 | red | wire, rig\n\nSTUNT | 1 | blue | fall',
            default_category='GEN'))
        profile, = self.reader.find(SHOW)
        self.assertEqual((profile.graphics_track, profile.track_names, profile.shot_code_pattern, profile.frame_rate), ('V5', (('V1', 'BG01'), ('V3', 'EL01')), r'[A-Z]{3}\d{4}', '23.976'))
        self.assertEqual((profile.naming_pattern, profile.default_category), ('{shot}_{track}', 'GEN'))
        self.assertEqual(profile.category_rules, (CategoryRule('CLEANUP', ('wire', 'rig'), 2, 'red'), CategoryRule('STUNT', ('fall',), 1, 'blue')))

    def test_other_shows_and_archived_pages_are_not_read(self) -> None:
        self.fake.add_page('profiles', show_profile_properties(version='1', project='bbbbbbbb-0000-0000-0000-000000000002'))
        gone = self.fake.add_page('profiles', show_profile_properties(version='1', project=SHOW))
        self.fake._pages[gone['id']]['archived'] = True
        self.assertEqual(self.reader.find(SHOW), ())

    def test_a_bad_page_is_refused_not_repaired(self) -> None:
        for bad in ({'version': ' '}, {'version': '1', 'track_names': 'V1'}, {'version': '1', 'category_rules': 'A | x | red | w'},
                    {'version': '1', 'shot_code_pattern': '('}, {'version': '1', 'frame_rate': 'fast'}):
            page = self.fake.add_page('profiles', show_profile_properties(project=SHOW, **bad))
            with self.assertRaises(ValueError, msg=bad):
                self.reader.find(SHOW)
            self.fake._pages[page['id']]['archived'] = True


def vars_of(profile: Any) -> dict[str, Any]:
    return {name: getattr(profile, name) for name in profile.__slots__}


class ShowProfileSnapshotTests(unittest.TestCase):
    """`prepare` of a vfx_prep Package pins the show's profile and its version in the Package's spec (#784)."""

    def setUp(self) -> None:
        self.registry = MemoryRegistry()
        self.addCleanup(self.registry.db.close)
        self.registry._new_id = lambda: str(T6Id.mint(EntityKind.PROJECT))
        project = self.registry.register(actor='setup', idempotency_key='setup', notion_page_id=SHOW)
        assert isinstance(project, Registered)
        with self.registry._transaction() as db:
            db.execute("INSERT INTO persons VALUES ('sender', 'staff', '[]', '[]', NULL, 0, 1)")
            db.execute("INSERT INTO persons VALUES ('recipient', 'staff', '[]', '[]', NULL, 0, 1)")
            db.execute('INSERT INTO deliverables VALUES (?, ?, ?, NULL, NULL, NULL)', ('cut', project.project.id, 'FTR'))
        self.fake = FakeNotion()
        self.fake.add_snapshot_data_source('specs', 'package_specs')
        self.fake.add_snapshot_data_source('profiles', 'show_profiles')
        self.fake.add_page('specs', package_spec_properties(package_kind='vfx_prep', version='1', blocking_items=('Plates nested',)))
        self.fake.add_page('specs', package_spec_properties(package_kind='delivery', version='1'))
        notion = self.fake.client()
        self.addCleanup(notion.close)
        self.store = PackageStore(self.registry, PreviewTokens('secret'), PackageSpecReader(notion, 'specs'), ShowProfileReader(notion, 'profiles'))

    def prepare(self, key: str, kind: str = 'vfx_prep') -> Any:
        values: dict[str, Any] = {'deliverable': 'cut', 'kind': kind, 'to': 'Vendor', 'recipient': 'recipient'}
        preview = self.store.write('prepare', values, actor='sender', idempotency_key=key)
        if not isinstance(preview, Preview):
            return preview
        done = self.store.write('prepare', values, actor='sender', idempotency_key=key, confirm=preview.token)
        assert isinstance(done, Done)
        record = self.store.get(str(done.result['package_id']))
        assert record is not None
        return record

    def test_the_profile_and_its_version_are_stored_on_the_package(self) -> None:
        page = self.fake.add_page('profiles', show_profile_properties(version='7', project=SHOW, graphics_track='V4', track_names='V1=BG01'))
        profile = self.prepare('one')['spec']['profile']
        self.assertEqual((profile['page_id'], profile['version'], profile['graphics_track'], profile['track_names']), (page['id'], '7', 'V4', [['V1', 'BG01']]))
        self.assertEqual(profile['naming_pattern'], '{shot}_{category}_{task}_{track}')

    def test_a_show_with_no_page_pins_the_studio_defaults(self) -> None:
        profile = self.prepare('one')['spec']['profile']
        self.assertEqual((profile['page_id'], profile['version'], profile['track_names']), (None, 'sop', [['V1', 'PL01'], ['V2', 'EL01']]))

    def test_a_later_edit_changes_only_new_packages(self) -> None:
        page = self.fake.add_page('profiles', show_profile_properties(version='1', project=SHOW, graphics_track='V4'))
        old = self.prepare('old')
        self.fake._pages[page['id']]['properties'] = show_profile_properties(version='2', project=SHOW, graphics_track='V6')
        self.assertEqual(self.store.get(old['id'])['spec']['profile']['version'], '1')  # type: ignore[index]
        new = self.prepare('new')['spec']['profile']
        self.assertEqual((new['version'], new['graphics_track']), ('2', 'V6'))

    def test_two_profile_pages_are_ambiguous_and_a_bad_one_is_refused(self) -> None:
        first = self.fake.add_page('profiles', show_profile_properties(version='1', project=SHOW))
        second = self.fake.add_page('profiles', show_profile_properties(version='1', project=SHOW))
        result = self.prepare('two')
        assert isinstance(result, Ambiguous)
        self.assertEqual(sorted(result.candidates), sorted([first['id'], second['id']]))
        self.fake._pages[second['id']]['properties'] = show_profile_properties(version='', project=SHOW)
        refused = self.prepare('bad')
        assert isinstance(refused, Refused)
        self.assertEqual(refused.rule, 'profile')

    def test_other_package_kinds_carry_no_profile(self) -> None:
        self.fake.add_page('profiles', show_profile_properties(version='1', project=SHOW))
        self.assertNotIn('profile', self.prepare('d', 'delivery')['spec'])
