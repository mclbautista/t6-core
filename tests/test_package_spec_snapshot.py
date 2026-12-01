import unittest
from typing import Any

from t6.ids import EntityKind, T6Id
from t6.notion.package_specs import PackageSpecReader
from t6.notion.testing import FakeNotion, package_spec_properties
from t6.package import PackageStore
from t6.preview import PreviewTokens
from t6.registry import Registered
from t6.verbs import Done, Preview
from test_person import MemoryRegistry


class PackageSpecSnapshotTests(unittest.TestCase):
    """A Package keeps the Package Spec it was created from (#780, ADR 0011), read through the fake Notion."""

    def setUp(self) -> None:
        self.registry = MemoryRegistry()
        self.addCleanup(self.registry.db.close)
        self.registry._new_id = lambda: str(T6Id.mint(EntityKind.PROJECT))
        project = self.registry.register(actor='setup', idempotency_key='setup', notion_page_id='project')
        assert isinstance(project, Registered)
        with self.registry._transaction() as db:
            db.execute("INSERT INTO persons VALUES ('sender', 'staff', '[]', '[]', NULL, 0, 1)")
            db.execute("INSERT INTO persons VALUES ('recipient', 'staff', '[]', '[]', NULL, 0, 1)")
            db.execute('INSERT INTO deliverables VALUES (?, ?, ?, NULL, NULL, NULL)', ('cut', project.project.id, 'FTR'))
        self.fake = FakeNotion()
        self.fake.add_snapshot_data_source('specs', 'package_specs')
        self.page = self.fake.add_page('specs', package_spec_properties(package_kind='vfx_prep', version='3', advisory_items=('Notes',), blocking_items=('Project file copied', 'Plates nested')))
        notion = self.fake.client()
        self.addCleanup(notion.close)
        self.store = PackageStore(self.registry, PreviewTokens('secret'), PackageSpecReader(notion, 'specs'))

    def prepare(self, key: str) -> str:
        values: dict[str, Any] = {'deliverable': 'cut', 'kind': 'vfx_prep', 'to': 'Vendor', 'recipient': 'recipient'}
        preview = self.store.write('prepare', values, actor='sender', idempotency_key=key)
        assert isinstance(preview, Preview)
        done = self.store.write('prepare', values, actor='sender', idempotency_key=key, confirm=preview.token)
        assert isinstance(done, Done)
        return str(done.result['package_id'])

    def get(self, package: str) -> dict[str, Any]:
        record = self.store.get(package)
        assert record is not None
        return record

    def test_the_snapshot_and_its_version_are_stored_on_the_package(self) -> None:
        record = self.get(self.prepare('one'))
        self.assertEqual((record['spec']['page_id'], record['spec']['package_kind'], record['spec']['version']), (self.page['id'], 'vfx_prep', '3'))
        self.assertEqual([i['text'] for i in record['spec']['items']], ['Notes', 'Project file copied', 'Plates nested'])
        self.assertEqual([i['text'] for i in record['checklist']], ['Notes', 'Project file copied', 'Plates nested'])

    def test_a_notion_edit_changes_only_new_packages(self) -> None:
        old = self.prepare('old')
        before = self.get(old)
        self.fake._pages[self.page['id']]['properties'] = package_spec_properties(package_kind='vfx_prep', version='4', blocking_items=('Only this',))
        after = self.get(old)
        self.assertEqual((after['spec'], after['checklist']), (before['spec'], before['checklist']))
        new = self.get(self.prepare('new'))
        self.assertEqual(new['spec']['version'], '4')
        self.assertEqual([i['text'] for i in new['checklist']], ['Only this'])
        self.assertEqual(self.get(old)['spec']['version'], '3')
