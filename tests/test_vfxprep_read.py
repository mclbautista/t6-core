"""`vfxprep read`: sources, cross-checks, shot list and cut diff (#787, spec #771), with in-memory fakes for every port."""
import json
import unittest

from test_person import MemoryRegistry
from t6.person import People
from t6.preview import PreviewTokens
from t6.verbs import Done, Refused
from t6.vfxprep import VfxprepReads
from t6.vfxprep_read import CopiedFile, CopiedSources, Graphic, SourceError, read_cut

T0 = 1_800_000_000.0
PROJECT_FILE, XML = CopiedFile('/copy/cut.prproj', 'aa'), CopiedFile('/copy/cut.xml', 'bb')


def g(code: str, text: str = 'remove wire', start: str = '01:00:10:00', end: str = '01:00:14:00', track: str = 'V5') -> Graphic:
    return Graphic(code, text, track, start, end)


class FakeCopier:
    def __init__(self, error: str | None = None) -> None:
        self.error = error
        self.folders: list[str] = []

    def copy(self, folder: str) -> CopiedSources:
        if self.error:
            raise SourceError(self.error)
        self.folders.append(folder)
        return CopiedSources(PROJECT_FILE, XML)


class FakeGraphics:
    def __init__(self, graphics: list[Graphic], rate: int = 24) -> None:
        self._graphics, self._rate = graphics, rate

    def graphics(self, copy: CopiedFile) -> list[Graphic]:
        return self._graphics

    def frame_rate(self, copy: CopiedFile) -> int:
        return self._rate


class FakeProbe:
    def __init__(self, graphics: list[Graphic] | None) -> None:
        self._graphics = graphics

    def latest(self, package: str) -> list[Graphic] | None:
        return self._graphics


class ReadCutTests(unittest.TestCase):
    def setUp(self) -> None:
        self.registry = MemoryRegistry()
        self.addCleanup(self.registry.db.close)
        self.registry._clock = lambda: T0
        with self.registry._transaction() as db:
            for person in ('owner', 'editor'):
                db.execute("INSERT INTO persons VALUES (?, 'staff', '[]', '[]', NULL, 0, 1)", (person,))
            db.execute("INSERT INTO person_permissions VALUES ('owner', 'admin')")
            db.execute("INSERT INTO projects VALUES ('proj', 1, 'SHOW', 'SHOW', 'in', 0)")
            db.execute("INSERT INTO deliverables VALUES ('cut', 'proj', 'FTR', NULL, NULL, NULL)")
        self.people = People(self.registry, PreviewTokens('secret'))
        self.copier = FakeCopier()

    def package(self, package: str, checklist: list[dict[str, object]] | None = None) -> str:
        spec = {'profile': {'category_rules': [{'category': 'CLEANUP', 'words': ['wire'], 'priority': 1, 'colour': 'Green'}], 'default_category': 'MISC', 'frame_rate': None}}
        with self.registry._transaction() as db:
            db.execute("INSERT INTO packages VALUES (?, 'cut', 'vfx_prep', 'owner', 'Vendor', 'editor', NULL, ?, ?, 'prepared', NULL, 1)",
                       (package, json.dumps(spec), json.dumps(checklist or [])))
        return package

    def read(self, package: str, graphics: list[Graphic], xml: list[Graphic] | None = None, probe: list[Graphic] | None = None, actor: str = 'owner'):  # type: ignore[no-untyped-def]
        return read_cut(self.people, package, '/turnover/cut2', actor=actor, copier=self.copier, project_file=FakeGraphics(graphics),
                        xml=FakeGraphics(graphics if xml is None else xml), probe=FakeProbe(probe))

    def test_writes_the_shot_list_and_records_the_copy(self) -> None:
        package = self.package('k1')
        done = self.read(package, [g('A010'), g('A020', 'phone screen')])
        assert isinstance(done, Done)
        shots = VfxprepReads(self.registry).shots(package)
        assert shots is not None
        self.assertEqual([(s['shot_code'], s['category'], s['task'], s['graphic_index'], s['state']) for s in shots],
                         [('A010', 'CLEANUP', 'remove wire', 0, 'read'), ('A020', 'MISC', 'phone screen', 1, 'read')])
        self.assertEqual(self.copier.folders, ['/turnover/cut2'])
        self.assertEqual(done.result['copied']['project_file'], {'path': '/copy/cut.prproj', 'sha256': 'aa'})
        summary = VfxprepReads(self.registry).activity(package)[0]['summary']  # type: ignore[index]
        self.assertIn('/copy/cut.prproj sha256 aa', summary)

    def test_xml_disagreement_stops_that_shot_and_names_source_field_and_values(self) -> None:
        package = self.package('k1')
        done = self.read(package, [g('A010'), g('A020')], xml=[g('A010'), g('A020', end='01:00:15:00')])
        assert isinstance(done, Done)
        self.assertEqual(done.result['stopped'], [{'shot_code': 'A020', 'source': 'xml', 'field': 'record_out', 'project_file': '01:00:14:00', 'other': '01:00:15:00'}])
        self.assertEqual([s['shot_code'] for s in VfxprepReads(self.registry).shots(package) or []], ['A010'])

    def test_probe_disagreement_stops_the_shot_and_a_missing_shot_is_one_too(self) -> None:
        done = self.read(self.package('k1'), [g('A010'), g('A020')], probe=[g('A010', text='other')])
        assert isinstance(done, Done)
        self.assertEqual({(s['shot_code'], s['source'], s['field']) for s in done.result['stopped']}, {('A010', 'probe', 'text'), ('A020', 'probe', 'shot_code')})
        self.assertEqual(done.result['shots'], {})

    def test_no_probe_report_is_not_a_disagreement(self) -> None:
        done = self.read(self.package('k1'), [g('A010')], probe=None)
        assert isinstance(done, Done)
        self.assertFalse(done.result['probe'])
        self.assertEqual(done.result['stopped'], [])

    def test_diff_lists_added_removed_moved_retimed_text_changed_and_keeps_ids(self) -> None:
        first = self.package('k1')
        before = self.read(first, [g('A010'), g('A020'), g('A030'), g('A040'), g('A050')])
        assert isinstance(before, Done)
        second = self.package('k2')
        done = self.read(second, [g('A010'), g('A020', start='01:00:20:00', end='01:00:24:00'), g('A030', end='01:00:16:00'),
                                  g('A040', text='new words'), g('A060')])
        assert isinstance(done, Done)
        self.assertEqual(done.result['previous'], 'k1')
        self.assertEqual(done.result['diff'], {'added': ['A060'], 'removed': ['A050'], 'moved': ['A020'], 'retimed': ['A030'], 'text_changed': ['A040']})
        for code in ('A010', 'A020', 'A030', 'A040'):
            self.assertEqual(done.result['shots'][code], before.result['shots'][code])
        self.assertNotIn('A060', before.result['shots'])

    def test_a_shot_can_carry_several_changes(self) -> None:
        self.read(self.package('k1'), [g('A010')])
        done = self.read(self.package('k2'), [g('A010', text='x', end='01:00:20:00')])
        assert isinstance(done, Done)
        self.assertEqual((done.result['diff']['retimed'], done.result['diff']['text_changed']), (['A010'], ['A010']))

    def test_refusals(self) -> None:
        package = self.package('k1')
        refused = self.read(package, [g('A010')], actor='editor')
        assert isinstance(refused, Refused)
        self.assertEqual(refused.rule, 'no_grant')
        gated = self.package('k2', [{'text': 'Project file copied', 'kind': 'mise', 'blocking': True, 'checked_by': None, 'checked_at': None}])
        refused = self.read(gated, [g('A010')])
        assert isinstance(refused, Refused)
        self.assertEqual(refused.rule, 'gate_mise')
        self.copier = FakeCopier('no project file in the folder')
        refused = self.read(package, [g('A010')])
        assert isinstance(refused, Refused)
        self.assertEqual((refused.rule, refused.reason), ('source', 'no project file in the folder'))
        self.copier = FakeCopier()
        self.read(package, [g('A010')])
        refused = self.read(package, [g('A010')])
        assert isinstance(refused, Refused)
        self.assertEqual(refused.rule, 'state')
        refused = self.read('nope', [])
        assert isinstance(refused, Refused)
        self.assertEqual(refused.rule, 'package')

    def test_duplicate_shot_code_in_the_project_file_stops_it(self) -> None:
        done = self.read(self.package('k1'), [g('A010'), g('A010', text='again')])
        assert isinstance(done, Done)
        self.assertEqual(done.result['stopped'][0]['shot_code'], 'A010')
        self.assertEqual(done.result['shots'], {})


if __name__ == '__main__':
    unittest.main()
