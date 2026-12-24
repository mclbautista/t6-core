"""An AI agent sends a file's text instead of its path (#959, spec #873): tool call, MCP server, HTTP, test API."""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Iterator
from unittest.mock import patch

from t6.apps import cli
from t6.apps.mcp import MCPServer
from t6.integrations.notion.testing import FakeNotion, package_spec_properties, show_profile_properties
from t6.verbs import FILE_TEXT_INPUTS, FILE_TEXT_MAX_BYTES, VERBS
from test_agent_changes import AgentHarness
from test_ai_agents import OWNER, STAFF

DELIVERABLE = 't6v_cut1'
PATH_INPUTS = ('file', 'data_sources', 'registry_db', 'workbook', 'tracker')  # each names a file on the API host
_OPENED: list[list[str]] = []


def _record_open(event: str, args: tuple[Any, ...]) -> None:
    if _OPENED and event == 'open' and isinstance(args[0], (str, bytes, os.PathLike)):
        _OPENED[-1].append(os.fsdecode(args[0]))


sys.addaudithook(_record_open)  # a hook cannot be removed; it records only inside `opens`


@contextlib.contextmanager
def opens() -> Iterator[list[str]]:
    """Every file the process opens inside the block."""
    _OPENED.append([])
    try:
        yield _OPENED[-1]
    finally:
        _OPENED.pop()


class FileHarness(AgentHarness):
    def __init__(self, test: unittest.TestCase) -> None:
        super().__init__(test)
        env = patch.dict(os.environ, {'T6_NOTION_TOKEN': 'fake'})
        env.start()
        test.addCleanup(env.stop)
        directory = tempfile.TemporaryDirectory()
        test.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        fake = FakeNotion()
        for source, snapshot in (('jobs', 'job_orders'), ('specs', 'package_specs'), ('profiles', 'show_profiles')):
            fake.add_snapshot_data_source(source, snapshot)
        for kind, extra in (('Color', ()), ('vfx_prep', ('mise: Notes read',))):
            fake.add_page('specs', package_spec_properties(package_kind=kind, version='1', advisory_items=extra, blocking_items=('EDL',)))
        fake.add_page('profiles', show_profile_properties(show='SHW', version='7', frame_rate=25))
        notion = fake.client()
        test.addCleanup(notion.close)
        self.api.open_notion = lambda _: fake.client()
        self.api.data_sources.update({'job_orders': 'jobs', 'package_specs': 'specs', 'show_profiles': 'profiles'})
        with self.registry._transaction() as db:
            db.execute('INSERT INTO deliverables VALUES (?, ?, ?, NULL, NULL, NULL)', (DELIVERABLE, self.project, 'FTR'))

    def brief(self, **more: Any) -> str:
        return json.dumps({'project_id': self.project, 'name': 'SHOW - AE - JO #1', 'deadline': '2026-11-20', **more})

    def write(self, name: str, text: str) -> str:
        path = self.directory / name
        path.write_text(text, encoding='utf-8')
        return str(path)

    def cli(self, *argv: str) -> dict[str, Any]:
        out = io.StringIO()
        with patch.dict(os.environ, {'T6_API_URL': self.url, 'T6_API_SECRET': 'owner-secret'}), contextlib.redirect_stdout(out):
            cli.main(list(argv))
        return dict(json.loads(out.getvalue()))

    def package(self, **more: Any) -> dict[str, Any]:
        return {'deliverable': DELIVERABLE, 'kind': 'Color', 'to': 'Color', 'recipient': STAFF, **more}


class FileToolTests(unittest.TestCase):
    def setUp(self) -> None:
        self.h = FileHarness(self)
        self.tools = {tool['name']: tool for tool in MCPServer(self.h.client('named-secret')).tools()}

    def test_a_file_tool_takes_the_text_in_place_of_the_path(self) -> None:
        schema = self.tools['jo__raise']['inputSchema']
        self.assertEqual(schema['properties']['file_contents']['type'], 'string')
        self.assertEqual(schema['properties']['file_contents']['maxLength'], FILE_TEXT_MAX_BYTES)
        self.assertIn(str(FILE_TEXT_MAX_BYTES), schema['properties']['file_contents']['description'])
        self.assertNotIn('file', schema['properties'])
        self.assertEqual(self.tools['transcript__speakers']['inputSchema']['properties']['csv']['maxLength'], FILE_TEXT_MAX_BYTES)

    def test_every_verb_that_reads_a_file_has_a_text_field(self) -> None:
        # `drive mapping propose` writes its `file`; it reads none.
        reads_a_file = {(v.noun, v.verb) for v in VERBS if 'file' in v.input_model.model_fields} - {('drive', 'mapping propose')}
        self.assertEqual(reads_a_file, {key for key, field in FILE_TEXT_INPUTS.items() if field == 'file_contents'})
        for verb in (v for v in VERBS if (v.noun, v.verb) in reads_a_file):
            schema = MCPServer._write_tool(MCPServer._name(verb.noun, verb.verb), verb)['inputSchema']
            self.assertIn('file_contents', schema['properties'])
            self.assertEqual('file_contents' in schema.get('required', []), verb.input_model.model_fields['file'].is_required())
            self.assertNotIn('file', schema.get('required', []))

    def test_no_tool_offers_a_photo_a_data_source_field_or_a_path(self) -> None:
        for name, tool in self.tools.items():
            with self.subTest(name):
                self.assertEqual({'photo', 'data_sources', 'data_sources_contents', 'registry_db'} & set(tool['inputSchema'].get('properties', {})), set())
        propose = next(v for v in VERBS if (v.noun, v.verb) == ('drive', 'mapping propose'))
        self.assertEqual(set(MCPServer._write_tool('drive__mapping__propose', propose)['inputSchema']['properties']), set())

    def test_the_text_gives_the_same_plan_as_the_file_through_the_t6_command(self) -> None:
        from_file = self.h.cli('jo', 'raise', '--file', self.h.write('brief.json', self.h.brief()))
        from_text = self.h.tool('named-secret', 'jo__raise', {'file_contents': self.h.brief()})
        self.assertEqual((from_file['outcome'], from_text['outcome']), ('preview', 'preview'), from_text)
        self.assertEqual(from_text['plan']['fields'], from_file['plan']['fields'])
        done = self.h.confirm(from_text['change'])
        self.assertEqual(done['outcome'], 'done', done)

    def test_jo_format_gives_the_same_result_for_the_text_as_for_the_file(self) -> None:
        line = 'HBR grade the trailer for Maya'
        from_file = self.h.cli('jo', 'format', '--file', self.h.write('line.txt', line), '--date', '2026-11-25')
        from_text = self.h.tool('named-secret', 'jo__format', {'file_contents': line, 'date': '2026-11-25'})
        self.assertEqual(from_text['outcome'], 'done', from_text)
        self.assertEqual(from_text['result'], from_file)  # `t6 jo format` prints the result alone

    def test_transcript_speakers_gives_the_same_job_for_the_text_as_for_the_file(self) -> None:
        csv = 'source,speaker,name\nA001.wav,speaker_0,Sample Person\n'
        media = self.h.tool('named-secret', 'media__list', {'owner': self.h.project})['result']['locations'][0]
        transcript = 't6x_' + '1' * 32
        with self.h.registry._transaction() as db:
            db.execute("INSERT INTO transcripts VALUES (?, ?, NULL, ?, '{}', 'done', '{}', '{}')", (transcript, media['id'], self.h.project))
        from_file = self.h.cli('transcript', 'speakers', transcript, self.h.write('speakers.csv', csv))
        from_text = self.h.tool('named-secret', 'transcript__speakers', {'transcript': transcript, 'csv': csv})
        self.assertEqual((from_file['outcome'], from_text['outcome']), ('done', 'preview'), (from_file, from_text))
        with self.h.registry._transaction() as db:
            jobs = [json.loads(row[0]) for row in db.execute("SELECT payload FROM internal_jobs WHERE kind = 'transcript.speakers.preview' ORDER BY id")]
        self.assertEqual(len(jobs), 2)
        self.assertEqual(jobs[1], jobs[0])  # what the worker is given to plan from


class PathRefusalTests(unittest.TestCase):
    def setUp(self) -> None:
        self.h = FileHarness(self)
        self.secret = self.h.write('private.json', self.h.brief(name='Private'))

    def refused(self, name: str, path: str, body: dict[str, Any], rule: str) -> None:
        opened: list[str] = []
        read_text = Path.read_text

        def spy(target: Path, *args: Any, **kwargs: Any) -> str:
            opened.append(str(target))
            return read_text(target, *args, **kwargs)
        with patch.object(Path, 'read_text', spy):
            direct = self.h.post('named-secret', path, body).body
            through_mcp = self.h.tool('named-secret', name, body)
        self.assertEqual((direct['outcome'], direct['rule']), ('refused', rule), direct)
        self.assertEqual(through_mcp['outcome'], 'refused', through_mcp)
        self.assertNotIn(self.secret, opened)

    def test_a_file_path_is_refused_through_mcp_and_the_api_and_no_file_is_opened(self) -> None:
        self.refused('jo__raise', '/v1/jo/raise', {'file': self.secret}, 'ai_agent_file_path')
        self.refused('jo__raise', '/v1/jo/raise', {'file': self.secret, 'file_contents': self.h.brief()}, 'ai_agent_file_path')
        self.refused('jo__raise', '/v1/jo/raise', {'data_sources': self.secret, 'file_contents': self.h.brief()}, 'ai_agent_file_path')
        self.refused('package__prepare', '/v1/package/prepare', self.h.package(data_sources=self.secret), 'ai_agent_file_path')

    def test_every_path_input_of_every_write_verb_is_refused_and_no_file_is_opened(self) -> None:
        swept = [(path, verb, name) for path, verb in self.h.api.routes.items() if not verb.read_only
                 for name in PATH_INPUTS if name in verb.input_model.model_fields]
        self.assertLessEqual({('drive', 'reload', 'workbook'), ('drive', 'reload', 'tracker'), ('drive', 'mapping propose', 'workbook')},
                             {(verb.noun, verb.verb, name) for _, verb, name in swept})
        with self.h.registry._transaction() as db:
            db.executemany('INSERT OR IGNORE INTO person_permissions VALUES (?, ?)', [(OWNER, role) for role in ('drives', 'operator')])
        offered = self.h.names('named-secret')
        for path, verb, name in swept:
            tool = MCPServer._name(verb.noun, verb.verb)
            with self.subTest(verb=tool, field=name), opens() as opened:
                direct = self.h.post('named-secret', path, {name: self.secret}).body
                self.assertEqual(direct['outcome'], 'refused', direct)
                if tool in offered:
                    self.assertEqual(direct['rule'], 'ai_agent_file_path', direct)
                    through_mcp = self.h.tool('named-secret', tool, {name: self.secret})
                    self.assertEqual(through_mcp['outcome'], 'refused', through_mcp)
                    # `t6 mcp` itself turns down the fields it knows before the API sees them.
                    self.assertIn(through_mcp['rule'], ('ai_agent_file_path', 'no local file reads over MCP'))
                self.assertNotIn(self.secret, opened)

    def test_vfxprep_read_takes_no_folder_or_file_name_from_an_agent_and_opens_no_file(self) -> None:
        with self.h.registry._transaction() as db:  # past the role check, so that only the path rule stands before the files
            db.execute("INSERT INTO person_permissions VALUES (?, 'person')", (OWNER,))
        folder = str(self.h.directory)
        # The verb needs a turnover, so no call of an agent could work: it is not a tool.
        self.assertNotIn('vfxprep__read', self.h.names('named-secret'))
        listed = self.h.post('named-secret', '/v1/commands', method='GET').body
        self.assertEqual([item['offered'] for item in listed if (item['noun'], item['verb']) == ('vfxprep', 'read')], [False])
        for name in ('turnover', 'project_file', 'xml'):
            body = {'package': 't6k_' + '1' * 32, 'turnover': folder, name: folder if name == 'turnover' else 'private.json'}
            with self.subTest(field=name), opens() as opened:
                direct = self.h.post('named-secret', '/v1/vfxprep/read', body).body
                through_mcp = self.h.tool('named-secret', 'vfxprep__read', body)
                self.assertEqual((direct['outcome'], direct['rule']), ('refused', 'ai_agent_file_path'), direct)
                self.assertEqual((through_mcp['outcome'], through_mcp['rule']), ('refused', 'ai_agent_file_path'), through_mcp)
                self.assertNotIn(self.secret, opened)

    def test_the_vfxprep_writes_take_no_turnover_folder_from_an_agent(self) -> None:
        offered = self.h.names('named-secret')
        for verb in ('mark', 'nest', 'rename', 'undo'):
            tool = f'vfxprep__{verb}'
            body = {'package': 't6k_' + '1' * 32, 'resolve_project': 'x', 'plan_job': 1, 'turnover': str(self.h.directory),
                    **({'sheet': 'x'} if verb == 'rename' else {}), **({'apply_job': 1} if verb == 'undo' else {})}
            with self.subTest(verb=verb):
                self.assertIn(tool, offered)
                direct = self.h.post('named-secret', f'/v1/vfxprep/{verb}', body).body
                through_mcp = self.h.tool('named-secret', tool, body)
                self.assertEqual((direct['outcome'], direct['rule']), ('refused', 'ai_agent_file_path'), direct)
                self.assertEqual((through_mcp['outcome'], through_mcp['rule']), ('refused', 'ai_agent_file_path'), through_mcp)
                listed = next(t for t in MCPServer(self.h.client('named-secret')).tools() if t['name'] == tool)
                self.assertNotIn('turnover', listed['inputSchema']['properties'])

    def test_no_other_input_is_a_path(self) -> None:
        # A new `Path` input of a write must be in the sweep above.
        paths = {name for verb in VERBS if not verb.read_only for name, field in verb.input_model.model_fields.items()
                 if 'Path' in str(field.annotation)}
        self.assertLessEqual(paths, set(PATH_INPUTS))

    def test_an_agent_cannot_send_data_source_settings(self) -> None:
        body = self.h.post('named-secret', '/v1/package/prepare', self.h.package(data_sources_contents='{}')).body
        self.assertEqual((body['outcome'], body['rule']), ('refused', 'ai_agent_data_sources'))


class SizeLimitTests(unittest.TestCase):
    def setUp(self) -> None:
        self.h = FileHarness(self)

    def test_text_over_the_limit_is_refused_with_the_limit(self) -> None:
        over = 'é' * (FILE_TEXT_MAX_BYTES // 2 + 1)  # the limit counts bytes
        for body, path, name in (({'file_contents': over}, '/v1/jo/raise', 'jo__raise'),
                                 ({'transcript': 't6x', 'csv': over}, '/v1/transcript/speakers', 'transcript__speakers')):
            for answer in (self.h.post('named-secret', path, body).body, self.h.tool('named-secret', name, body)):
                with self.subTest(name):
                    self.assertEqual((answer['outcome'], answer['rule']), ('refused', 'ai_agent_file_size'))
                    self.assertIn(f'{FILE_TEXT_MAX_BYTES} bytes', answer['reason'])

    def test_text_past_the_request_limit_is_refused_with_the_limit_through_mcp(self) -> None:
        answer = self.h.tool('named-secret', 'jo__raise', {'file_contents': 'a' * 2_000_000})
        self.assertEqual(answer['rule'], 'ai_agent_file_size')
        self.assertIn(f'{FILE_TEXT_MAX_BYTES} bytes', answer['reason'])

    def test_text_at_the_limit_is_taken(self) -> None:
        text = self.h.brief()
        answer = self.h.tool('named-secret', 'jo__raise', {'file_contents': text + ' ' * (FILE_TEXT_MAX_BYTES - len(text))})
        self.assertEqual(answer['outcome'], 'preview', answer)


class ServerDataSourceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.h = FileHarness(self)

    def test_an_agent_prepares_a_package_with_no_data_source_settings(self) -> None:
        preview = self.h.tool('named-secret', 'package__prepare', self.h.package())
        self.assertEqual(preview['outcome'], 'preview', preview)
        self.assertEqual(self.h.confirm(preview['change'])['outcome'], 'done')

    def test_the_t6_command_prepares_a_package_with_and_without_data_sources(self) -> None:
        argv = ('package', 'prepare', DELIVERABLE, 'Color', '--to', 'Color', '--recipient', STAFF)
        self.assertEqual(self.h.cli(*argv)['outcome'], 'preview')
        settings = self.h.write('sources.json', json.dumps({'package_specs': 'specs'}))
        self.h.api.data_sources.pop('package_specs')
        self.assertEqual(self.h.cli(*argv, '--data-sources', settings)['outcome'], 'preview')
        refused = self.h.cli(*argv)
        self.assertEqual((refused['outcome'], refused['rule']), ('refused', 'config'))

    def test_vfxprep_prepare_uses_the_api_settings(self) -> None:
        argv = ('vfxprep', 'prepare', '--deliverable', DELIVERABLE, '--show', 'SHW')
        preview = self.h.cli(*argv, '--idempotency-key', 'k')
        self.assertEqual(preview['outcome'], 'preview', preview)
        self.assertEqual(self.h.cli(*argv, '--idempotency-key', 'k', '--confirm', preview['token'])['outcome'], 'done')


if __name__ == '__main__':
    unittest.main()
