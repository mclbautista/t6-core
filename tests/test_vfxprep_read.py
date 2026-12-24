"""`vfxprep read` (t6-core#787): project-file copy, cross-checks, shot list, cut diff."""
from __future__ import annotations

import gzip
import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import patch
from xml.sax.saxutils import escape

from t6.ids import EntityKind, T6Id
from t6.apps.mcp import MCPServer
from t6.apps.server.app import Request
from t6.apps.server.queue import JobQueue
from t6.apps.server.verbs import VerbAPI
from t6.persons.person import People
from t6.preview import PreviewTokens
from t6.projects.registry import Registered
from t6.integrations.resolve.agent_jobs import ResolveAgentJobs, agent_identity
from t6.verbs import VERBS, Done, Preview, Refused
from t6.deliverables.vfxprep import grant as vfxprep_grant
from t6.deliverables.vfxprep.premiere import PremiereError, frames_timecode, read_project_file, read_xml, timecode_frames
from t6.deliverables.vfxprep.read import VfxprepRead
from t6.deliverables.vfxprep.rules.profile import resolve_profile
from test_person import MemoryRegistry

NOW = 1_800_000_000.0
TICKS = 254016000000 // 25
PACKAGE, PACKAGE2 = 't6k_' + 'a' * 32, 't6k_' + 'b' * 32
Graphics = list[tuple[int, int, str]]
CUT1: Graphics = [(240, 288, 'VFX_010\nremove wire'), (500, 560, 'VFX_020\nmuzzle flash'), (900, 940, 'VFX_030\nreplacement sky')]


def prproj(graphics: Graphics, name: str = 'Ep1_Locked', start: str = '01:00:00:00', track: int = 3, compressed: bool = True, ticks: int = TICKS) -> bytes:
    clips = ''.join(f'<Clip Start="{a * ticks}" End="{b * ticks}"><Text>{escape(text)}</Text></Clip>' for a, b, text in graphics)
    text = (f'<PremiereData><Project><Sequence><Name>{name}</Name><TicksPerFrame>{ticks}</TicksPerFrame><StartTimecode>{start}</StartTimecode>'
            f'<VideoTrack Index="1"><Clip Start="0" End="{ticks}"><Text>plate</Text></Clip></VideoTrack><VideoTrack Index="{track}">{clips}</VideoTrack></Sequence></Project></PremiereData>')
    return gzip.compress(text.encode()) if compressed else text.encode()


def xmeml(graphics: Graphics, name: str = 'Ep1_Locked', start: str = '01:00:00:00', timebase: int = 25, track: int = 3, parameter: bool = True) -> bytes:
    """A V1 with a plate, empty tracks up to the graphics track, and the graphics on it."""
    items = ''
    for a, b, text in graphics:
        body = f'<filter><effect><parameter><name>Source Text</name><value>{escape(text)}</value></parameter></effect></filter>' if parameter else ''
        items += f'<clipitem><name>{escape(text.split(chr(10))[0])}</name><start>{a}</start><end>{b}</end>{body}</clipitem>'
    tracks = '<track><clipitem><name>plate</name><start>0</start><end>25</end></clipitem></track>' + '<track/>' * (track - 2) + f'<track>{items}</track>'
    return (f'<xmeml version="4"><sequence><name>{name}</name><rate><timebase>{timebase}</timebase><ntsc>FALSE</ntsc></rate>'
            f'<timecode><string>{start}</string></timecode><media><video>{tracks}</video></media></sequence></xmeml>').encode()


class ReadTests(unittest.TestCase):
    def setUp(self) -> None:
        self.registry = MemoryRegistry()
        self.registry._clock = lambda: NOW
        self.addCleanup(self.registry.db.close)
        self.registry._new_id = lambda: str(T6Id.mint(EntityKind.PROJECT))
        project = self.registry.register(actor='setup', idempotency_key='setup', notion_page_id='project')
        assert isinstance(project, Registered)
        profile = resolve_profile('SHW', frame_rate=25)
        with self.registry._transaction() as db:
            for person in ('owner', 'editor', 'outsider'):
                db.execute("INSERT INTO persons VALUES (?, 'staff', '[]', '[]', NULL, 0, 1)", (person,))
            db.execute("INSERT INTO person_permissions VALUES ('owner', 'admin')")
            for deliverable, package in (('t6v_cut1', PACKAGE), ('t6v_cut2', PACKAGE2)):
                db.execute('INSERT INTO deliverables VALUES (?, ?, ?, NULL, NULL, NULL)', (deliverable, project.project.id, deliverable))
                db.execute("INSERT INTO packages VALUES (?, ?, 'vfx_prep', 'owner', 'x', 'owner', NULL, ?, '[]', 'prepared', NULL, 1)",
                           (package, deliverable, json.dumps({'show_profile': profile})))
        self.tokens = PreviewTokens('signing')
        self.jobs = ResolveAgentJobs(self.registry)
        self.read_store = VfxprepRead(self.registry, self.tokens, People(self.registry, self.tokens), self.jobs)
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.turnover = Path(directory.name)

    def put(self, graphics: Graphics = CUT1, *, project: bytes | None = None, xml: bytes | None = None, folder: Path | None = None, **kwargs: Any) -> Path:
        folder = folder or self.turnover
        folder.mkdir(exist_ok=True)
        (folder / 'Ep1.prproj').write_bytes(project if project is not None else prproj(graphics, **{k: v for k, v in kwargs.items() if k in ('name', 'start')}))
        (folder / 'Ep1.xml').write_bytes(xml if xml is not None else xmeml(graphics, **{k: v for k, v in kwargs.items() if k in ('name', 'start')}))
        return folder

    def read(self, package: str = PACKAGE, folder: Path | None = None, actor: str = 'owner', key: str = 'k1', **extra: Any) -> Any:
        values = {'package': package, 'turnover': str(folder or self.turnover), **extra}
        preview = self.read_store.read(values, actor=actor, idempotency_key=key)
        if not isinstance(preview, Preview):
            return preview
        return self.read_store.read(values, actor=actor, idempotency_key=key, confirm=preview.token)

    def shots(self, package: str = PACKAGE) -> dict[str, tuple[Any, ...]]:
        with self.registry._transaction() as db:
            return {row[0]: row[1:] for row in db.execute('SELECT code, id, category, task, record_in, record_out, marker_frame, graphic_index, state '
                                                          'FROM vfx_shots WHERE package_id = ?', (package,))}

    # -- the happy path ------------------------------------------------------------------------------------------------------

    def test_preview_writes_nothing_and_confirm_writes_the_shots_and_the_copies(self) -> None:
        self.put()
        values = {'package': PACKAGE, 'turnover': str(self.turnover)}
        preview = self.read_store.read(values, actor='owner', idempotency_key='k')
        assert isinstance(preview, Preview)
        self.assertEqual([s['action'] for s in preview.plan['shots']], ['created'] * 3)
        self.assertEqual(self.shots(), {})
        self.assertFalse((self.turnover / 'read').exists())
        done = self.read_store.read(values, actor='owner', idempotency_key='k', confirm=preview.token)
        assert isinstance(done, Done)
        shots = self.shots()
        self.assertEqual(list(shots), ['VFX_010', 'VFX_020', 'VFX_030'])
        shot_id, category, task, rin, rout, frame, index, state = shots['VFX_010']
        self.assertTrue(shot_id.startswith('t6f_'))
        self.assertEqual((category, task, rin, rout, frame, index, state), ('Cleanup', 'remove wire', '01:00:09:15', '01:00:11:13', 90000 + 240, 1, 'read'))
        self.assertEqual(shots['VFX_020'][1:3], ('Pyro & light FX', 'muzzle flash'))
        self.assertEqual(done.result['against'], None)
        copied = Path(done.result['copies']['project_file']['path'])
        self.assertEqual(copied.read_bytes(), (self.turnover / 'Ep1.prproj').read_bytes())
        self.assertEqual(copied.parent.parent, self.turnover / 'read')
        self.assertTrue(Path(done.result['copies']['xml']['path']).is_file())
        with self.registry._transaction() as db:
            self.assertIn('vfxprep read: 3 shots, 0 stopped', db.execute("SELECT summary FROM activity WHERE action = 'vfxprep_read'").fetchone()[0])

    def test_a_confirm_retry_returns_the_first_result_and_writes_once(self) -> None:
        self.put()
        first = self.read(key='same')
        again = self.read(key='same')
        self.assertEqual(first, again)
        self.assertEqual(len(list((self.turnover / 'read').iterdir())), 1)

    def test_a_plain_xml_project_file_reads_too(self) -> None:
        self.put(project=prproj(CUT1, compressed=False))
        self.assertIsInstance(self.read(), Done)

    # -- grant, gates, inputs ------------------------------------------------------------------------------------------------

    def test_no_grant_is_refused_and_a_live_grant_reads(self) -> None:
        self.put()
        refused = self.read(actor='editor')
        assert isinstance(refused, Refused)
        self.assertEqual(refused.rule, 'no_grant')
        with self.registry._transaction() as db:
            columns = [row[1] for row in db.execute('PRAGMA table_info(vfxprep_grants)')]
        self.assertIn('package_id', columns)
        from t6.deliverables.vfxprep import grant as vfxprep_grant
        with self.registry._transaction() as db:
            vfxprep_grant.grant(db, 'editor', PACKAGE, NOW + 3600, 'owner', NOW)
        self.assertIsInstance(self.read(actor='editor', key='k2'), Done)

    def test_open_blocking_mise_items_do_not_stop_the_read(self) -> None:
        self.put()
        with self.registry._transaction() as db:
            db.execute('UPDATE packages SET checklist = ? WHERE id = ?', (json.dumps([{'text': 'Media linked', 'kind': 'mise', 'blocking': True, 'checked_at': None, 'checked_by': None}]), PACKAGE))
        self.assertIsInstance(self.read(), Done)

    def test_input_and_source_refusals(self) -> None:
        self.put()
        for values, rule in (({'package': PACKAGE, 'turnover': 'relative'}, 'input'), ({'package': 't6k_none', 'turnover': str(self.turnover)}, 'package'),
                             ({'package': PACKAGE, 'turnover': str(self.turnover / 'missing')}, 'source'),
                             ({'package': PACKAGE, 'turnover': str(self.turnover), 'xml': '../x.xml'}, 'source'),
                             ({'package': PACKAGE, 'turnover': str(self.turnover), 'sequence': 'Other'}, 'source')):
            refused = self.read_store.read(values, actor='owner', idempotency_key='r')
            assert isinstance(refused, Refused)
            self.assertEqual(refused.rule, rule, values)
        (self.turnover / 'Second.prproj').write_bytes(b'x')
        refused = self.read_store.read({'package': PACKAGE, 'turnover': str(self.turnover)}, actor='owner', idempotency_key='r2')
        assert isinstance(refused, Refused)
        self.assertIn('2 files match', refused.reason)

    def test_a_doctype_is_not_read(self) -> None:
        self.put(xml=b'<!DOCTYPE x [<!ENTITY a "b">]><xmeml/>')
        refused = self.read()
        assert isinstance(refused, Refused)
        self.assertEqual(refused.rule, 'source')
        self.assertIn('document type', refused.reason)

    def test_a_package_that_is_not_prepared_is_not_read(self) -> None:
        self.put()
        with self.registry._transaction() as db:
            db.execute("UPDATE packages SET state = 'handed_off' WHERE id = ?", (PACKAGE,))
        refused = self.read()
        assert isinstance(refused, Refused)
        self.assertEqual(refused.rule, 'state')

    # -- cross-checks --------------------------------------------------------------------------------------------------------

    def test_an_xml_text_disagreement_stops_that_shot_and_names_the_source_and_the_difference(self) -> None:
        changed = [CUT1[0], (500, 560, 'VFX_020\nmuzzle flash and smoke'), CUT1[2]]
        self.put(xml=xmeml(changed))
        done = self.read()
        assert isinstance(done, Done)
        self.assertEqual(list(self.shots()), ['VFX_010', 'VFX_030'])
        self.assertEqual(len(done.result['stopped']), 1)
        stopped = done.result['stopped'][0]
        self.assertEqual((stopped['index'], stopped['code'], stopped['source']), (2, 'VFX_020', 'XML'))
        self.assertIn("project file 'VFX_020\\nmuzzle flash', XML 'VFX_020\\nmuzzle flash and smoke'", stopped['difference'])

    def test_an_xml_timing_disagreement_stops_that_shot(self) -> None:
        self.put(xml=xmeml([CUT1[0], CUT1[1], (900, 945, CUT1[2][2])]))
        done = self.read()
        assert isinstance(done, Done)
        self.assertEqual([(s['code'], s['source'], s['difference']) for s in done.result['stopped']], [('VFX_030', 'XML', 'timing: project file 900-940, XML 900-945')])

    def test_an_xml_without_a_text_parameter_is_checked_by_its_first_line(self) -> None:
        self.put(xml=xmeml(CUT1, parameter=False))
        done = self.read()
        assert isinstance(done, Done)
        self.assertEqual(done.result['stopped'], [])

    def test_a_sequence_level_difference_stops_every_shot(self) -> None:
        self.put(xml=xmeml(CUT1, name='Ep1_Other'))
        done = self.read()
        assert isinstance(done, Done)
        self.assertEqual(self.shots(), {})
        self.assertEqual({(s['source'], s['difference']) for s in done.result['stopped']},
                         {('XML', "sequence name: project file 'Ep1_Locked', XML 'Ep1_Other'")})
        self.assertEqual(len(done.result['stopped']), 3)

    def test_a_frame_rate_that_is_not_the_profile_stops_every_shot(self) -> None:
        self.put(project=prproj(CUT1, ticks=254016000000 // 24), xml=xmeml(CUT1, timebase=24))
        done = self.read()
        assert isinstance(done, Done)
        self.assertEqual(self.shots(), {})
        self.assertIn('frame rate: show profile 25, project file 24', done.result['stopped'][0]['difference'])

    def probe(self, structure: dict[str, Any]) -> None:
        with self.registry._transaction() as db:
            job = self.jobs.enqueue_probe(db, host='edit-a', turnover=str(self.turnover), key='probe-1')
        claim = self.jobs.claim(agent_identity('edit-a'))
        assert claim is not None
        self.jobs.report(job, claim.token, {'premiere_version': '26.0', 'structure': structure, 'xml': str(self.turnover / 'p.xml')}, agent_identity('edit-a'))

    def test_the_latest_probe_report_is_cross_checked(self) -> None:
        self.put()
        clips = [{'start': a, 'end': b} for a, b, _ in CUT1]
        self.probe({'sequence': {'id': '1', 'name': 'Ep1_Locked'}, 'tracks': [{'kind': 'video', 'index': 2, 'clips': clips}]})
        done = self.read()
        assert isinstance(done, Done)
        self.assertEqual(done.result['stopped'], [])
        self.assertEqual(done.result['probe']['premiere_version'], '26.0')

    def test_a_probe_disagreement_stops_that_shot(self) -> None:
        self.put()
        clips = [{'start': 240, 'end': 288}, {'start': 500, 'end': 561}, {'start': 900, 'end': 940}]
        self.probe({'sequence': {'id': '1', 'name': 'Ep1_Locked'}, 'tracks': [{'kind': 'video', 'index': 2, 'clips': clips}]})
        done = self.read()
        assert isinstance(done, Done)
        self.assertEqual([(s['code'], s['source']) for s in done.result['stopped']], [('VFX_020', 'probe')])
        self.assertEqual(list(self.shots()), ['VFX_010', 'VFX_030'])

    def test_a_graphic_that_does_not_start_with_a_shot_code_or_repeats_one_is_stopped(self) -> None:
        graphics: Graphics = [(100, 130, 'remove the wire'), (200, 230, 'VFX_010\na'), (300, 330, 'VFX_010\nb'), (400, 430, 'VFX_040')]
        self.put(graphics)
        done = self.read()
        assert isinstance(done, Done)
        self.assertEqual(list(self.shots()), ['VFX_040'])
        self.assertEqual(self.shots()['VFX_040'][1:3], (None, None))
        reasons = {s['index']: s['difference'] for s in done.result['stopped']}
        self.assertIn('does not start with a shot code', reasons[1])
        self.assertIn('VFX_010 is on graphics #2, #3', reasons[2])

    # -- the next cut --------------------------------------------------------------------------------------------------------

    def test_the_next_cut_diffs_against_the_previous_package_and_keeps_the_ids(self) -> None:
        self.put()
        first = self.read()
        assert isinstance(first, Done)
        before = self.shots()
        cut2: Graphics = [(240, 288, 'VFX_010\nremove wire and rig'),     # text changed
                          (520, 580, 'VFX_020\nmuzzle flash'),          # moved
                          (900, 960, 'VFX_030\nreplacement sky'),       # retimed
                          (1200, 1240, 'VFX_050\nbullet hit')]          # added; VFX_040 absent
        folder = self.put(cut2, folder=self.turnover / 'cut2')
        done = self.read(PACKAGE2, folder, key='k2')
        assert isinstance(done, Done)
        diff = done.result['diff']
        self.assertEqual(done.result['against'], 'previous_package')
        self.assertEqual(done.result['previous_package'], PACKAGE)
        self.assertEqual([a['code'] for a in diff['added']], ['VFX_050'])
        self.assertEqual(diff['removed'], [])
        self.assertEqual([(m['code'], m['from'], m['to']) for m in diff['moved']], [('VFX_020', '01:00:20:00', '01:00:20:20')])
        self.assertEqual([(m['code'], m['from'], m['to']) for m in diff['retimed']], [('VFX_030', '1.6s', '2.4s')])
        self.assertEqual([(m['code'], m['from'], m['to']) for m in diff['text_changed']], [('VFX_010', 'remove wire', 'remove wire and rig')])
        after = self.shots(PACKAGE2)
        for code in ('VFX_010', 'VFX_020', 'VFX_030'):
            self.assertEqual(after[code][0], before[code][0], code)
        self.assertTrue(after['VFX_050'][0].startswith('t6f_'))
        self.assertEqual(self.shots(PACKAGE), {})
        self.assertEqual({a['action'] for a in done.result['shots'] if a['code'] != 'VFX_050'}, {'carried'})
        # A second read of the same cut gives the same diff against the kept baseline, and nothing is carried again.
        again = self.read(PACKAGE2, folder, key='k3')
        assert isinstance(again, Done)
        self.assertEqual(again.result['diff'], diff)
        self.assertEqual({a['action'] for a in again.result['shots']}, {'unchanged'})

    def test_a_shot_missing_from_the_new_cut_is_removed_and_a_stopped_one_is_not(self) -> None:
        self.put()
        self.assertIsInstance(self.read(), Done)
        folder = self.put([CUT1[0], (500, 560, 'VFX_020\nmuzzle flash')], xml=xmeml([CUT1[0], (500, 560, 'VFX_020\nsmoke')]), folder=self.turnover / 'cut2')
        done = self.read(PACKAGE2, folder, key='k2')
        assert isinstance(done, Done)
        self.assertEqual([r['code'] for r in done.result['diff']['removed']], ['VFX_030'])
        self.assertEqual([s['code'] for s in done.result['stopped']], ['VFX_020'])
        self.assertEqual(list(self.shots(PACKAGE2)), ['VFX_010'])
        self.assertEqual(sorted(self.shots(PACKAGE)), ['VFX_020', 'VFX_030'])  # the removed and the stopped one stay in the previous cut

    def test_a_reread_of_the_first_cut_diffs_against_the_earlier_read_and_marks_gone_shots_removed(self) -> None:
        self.put()
        self.assertIsInstance(self.read(), Done)
        with self.registry._transaction() as db:
            db.execute("UPDATE vfx_shots SET state = 'marked' WHERE code IN ('VFX_010', 'VFX_020')")
        self.put([CUT1[0], (500, 570, 'VFX_020\nmuzzle flash')])
        done = self.read(key='k2')
        assert isinstance(done, Done)
        self.assertEqual(done.result['against'], 'earlier_read')
        self.assertEqual([r['code'] for r in done.result['diff']['removed']], ['VFX_030'])
        self.assertEqual([r['code'] for r in done.result['diff']['retimed']], ['VFX_020'])
        states = {code: row[-1] for code, row in self.shots().items()}
        self.assertEqual(states, {'VFX_010': 'marked', 'VFX_020': 'read', 'VFX_030': 'removed'})

    # -- the readers on their own -------------------------------------------------------------------------------------------

    def test_timecodes(self) -> None:
        self.assertEqual(timecode_frames('01:00:10:12', 25), 90262)
        self.assertEqual(frames_timecode(90262, 25), '01:00:10:12')
        for bad in ('01:00:10;12', '01:00:10:25', 'x'):
            with self.assertRaises(PremiereError):
                timecode_frames(bad, 25)

    def test_readers_name_a_sequence_when_there_are_two(self) -> None:
        two = prproj(CUT1, compressed=False).replace(b'</PremiereData>', prproj(CUT1, name='Other', compressed=False).split(b'<Project>')[1].split(b'</Project>')[0] + b'</PremiereData>')
        with self.assertRaises(PremiereError):
            read_project_file(two, 'V3')
        self.assertEqual(read_project_file(two, 'V3', 'Other').name, 'Other')
        with self.assertRaises(PremiereError):
            read_xml(b'<other/>', 'V3')

    # -- the verb surface ----------------------------------------------------------------------------------------------------

    def test_the_api_lets_the_owner_and_a_grantee_read_and_refuses_the_rest(self) -> None:
        owner, grantee, ungranted, freelancer, gone = ('t6n_' + c * 32 for c in '12345')
        with self.registry._transaction() as db:
            for person, kind, active in ((owner, 'staff', 1), (grantee, 'staff', 1), (ungranted, 'staff', 1), (freelancer, 'freelancer', 1), (gone, 'staff', 0)):
                db.execute("INSERT INTO persons VALUES (?, ?, '[]', '[]', NULL, 0, ?)", (person, kind, active))
            db.execute("INSERT INTO person_permissions VALUES (?, 'admin')", (owner,))
            for person in (grantee, freelancer, gone):  # a grant does not make up for not being active staff
                vfxprep_grant.grant(db, person, PACKAGE, NOW + 3600, owner, NOW)
        self.put()
        queue = TemporaryDirectory()
        self.addCleanup(queue.cleanup)
        secrets = {'secret-' + person: person for person in (owner, grantee, ungranted, freelancer, gone)}
        api = VerbAPI(People(self.registry, self.tokens), JobQueue(queue.name + '/queue'), secrets, lambda _: None)

        def post(person: str) -> Any:
            body = json.dumps({'package': PACKAGE, 'turnover': str(self.turnover)}).encode()
            return api(Request('POST', '/v1/vfxprep/read', {'Authorization': 'Bearer secret-' + person}, body)).body

        with patch.dict(os.environ, {'T6_PREVIEW_SIGNING_KEY': 'signing'}):
            for person in (owner, grantee):
                with self.subTest(person=person):
                    answer = post(person)
                    self.assertEqual(answer['outcome'], 'preview', answer)
                    self.assertEqual([shot['code'] for shot in answer['plan']['shots']], ['VFX_010', 'VFX_020', 'VFX_030'])
            for person, rule in ((ungranted, 'no_grant'), (freelancer, 'permission'), (gone, 'permission')):
                with self.subTest(person=person):
                    answer = post(person)
                    self.assertEqual((answer['outcome'], answer['rule']), ('refused', rule), answer)
        self.assertEqual(self.shots(), {})

    def test_read_is_a_catalogue_verb_and_not_an_mcp_tool(self) -> None:
        verb = next(v for v in VERBS if (v.noun, v.verb) == ('vfxprep', 'read'))
        self.assertFalse(verb.read_only)
        self.assertNotIn('vfxprep__read', [tool['name'] for tool in MCPServer(None).tools()])


if __name__ == '__main__':
    unittest.main()
