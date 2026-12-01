import json
import unittest
from typing import Any

from t6.ids import EntityKind, T6Id
from t6.notion.package_specs import ChecklistItem
from t6.package import PackageStore
from t6.preview import PreviewTokens
from t6.registry import Registered
from t6.verbs import Done, Preview, Refused
from test_person import MemoryRegistry


def item(text: str, kind: str | None, blocking: bool, **more: Any) -> dict[str, Any]:
    found = {'text': text, 'blocking': blocking, 'checked_by': None, 'checked_at': None, **more}
    if kind:
        found['kind'] = kind
    return found


class PackageGateTests(unittest.TestCase):
    """Checklist kinds and gates (#779, ADR 0011), through the Package verbs."""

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
        self.store = PackageStore(self.registry, PreviewTokens('secret'))

    def package(self, name: str, checklist: list[dict[str, Any]], kind: str = 'vfx_prep') -> str:
        with self.registry._transaction() as db:
            db.execute("INSERT INTO packages VALUES (?, 'cut', ?, 'sender', 'Vendor', 'recipient', NULL, '{}', ?, 'prepared', NULL, 1)", (name, kind, json.dumps(checklist)))
        return name

    def write(self, verb: str, values: dict[str, Any], key: str) -> Any:
        preview = self.store.write(verb, values, actor='sender', idempotency_key=key)
        assert isinstance(preview, Preview)
        result = self.store.write(verb, values, actor='sender', idempotency_key=key, confirm=preview.token)
        assert isinstance(result, Done)
        return result.result

    def test_an_open_blocking_mise_item_stops_the_pipeline(self) -> None:
        package = self.package('p1', [item('Project file copied', 'mise', True), item('Open advisory', 'mise', False), item('Plates nested', 'pipeline', True)])
        refused = self.store.write('check', {'package': package, 'item': 'Plates nested'}, actor='sender')
        assert isinstance(refused, Refused)
        self.assertEqual(refused.rule, 'gate_mise')
        self.assertIn('Project file copied', refused.reason)
        self.assertNotIn('Open advisory', refused.reason)
        self.write('check', {'package': package, 'item': 'Project file copied'}, 'mise')
        self.write('check', {'package': package, 'item': 'Plates nested'}, 'pipeline')

    def test_an_advisory_mise_item_never_stops_anything(self) -> None:
        package = self.package('p2', [item('Nice to have', 'mise', False), item('Plates nested', 'pipeline', True)])
        self.write('check', {'package': package, 'item': 'Plates nested'}, 'pipeline')
        self.write('handoff', {'package': package}, 'handoff')

    def test_a_handoff_with_an_open_blocking_pipeline_item_is_refused(self) -> None:
        package = self.package('p3', [item('Plates nested', 'pipeline', True), item('Vendor email', 'handoff', True)])
        refused = self.store.write('handoff', {'package': package}, actor='sender')
        assert isinstance(refused, Refused)
        self.assertEqual(refused.rule, 'gate_pipeline')
        self.assertIn('Plates nested', refused.reason)
        self.assertNotIn('Vendor email', refused.reason)
        self.write('check', {'package': package, 'item': 'Plates nested'}, 'pipeline')
        again = self.store.write('handoff', {'package': package}, actor='sender')
        assert isinstance(again, Refused)
        self.assertEqual(again.rule, 'checklist')  # the Kasado rule still holds: every blocking item ticked
        self.write('check', {'package': package, 'item': 'Vendor email'}, 'email')
        self.write('handoff', {'package': package}, 'handoff')

    def test_evidence_and_automated_by_are_kept_and_read_back(self) -> None:
        package = self.package('p4', [item('Plates nested', 'pipeline', True, evidence='https://example.test/log', automated_by='vfxprep nest')])
        record = self.store.get(package)
        assert record
        self.assertEqual((record['checklist'][0]['evidence'], record['checklist'][0]['automated_by']), ('https://example.test/log', 'vfxprep nest'))

    def test_a_package_with_no_kinds_reads_and_gates_as_before(self) -> None:
        legacy = [{'text': 'EDL', 'blocking': True, 'checked_by': None, 'checked_at': None}, {'text': 'Reference', 'blocking': False, 'checked_by': None, 'checked_at': None}]
        package = self.package('p5', legacy, kind='delivery')
        record = self.store.get(package)
        assert record
        self.assertEqual(record['checklist'], legacy)
        self.assertFalse(record['kasado'])
        refused = self.store.write('handoff', {'package': package}, actor='sender')
        assert isinstance(refused, Refused)
        self.assertEqual((refused.rule, refused.reason), ('checklist', 'Missing blocking items: EDL'))
        self.write('check', {'package': package, 'item': 'EDL'}, 'edl')
        self.write('handoff', {'package': package}, 'handoff')

    def test_a_spec_item_carries_kind_evidence_and_automated_by(self) -> None:
        self.assertEqual(ChecklistItem('x', True, 'mise', None, 'vfxprep read').kind, 'mise')


if __name__ == '__main__':
    unittest.main()
