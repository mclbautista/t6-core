"""`t6 admin privacy-registry` builds the file that T6_READ_PRIVACY_REGISTRY names."""
import contextlib
import io
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from typing import NoReturn
from unittest.mock import patch

from t6.apps.cli import main
from t6.client import Client
from t6.integrations.notion.generated import StudiosRow
from t6.integrations.notion.testing import FakeNotion, multi_select, title
from t6.persons.person import People
from t6.preview import PreviewTokens
from t6.projects.registry.sqlite import SqliteProjectRegistry
from t6.apps.server.http import make_server
from t6.apps.server.queue import JobQueue
from t6.apps.server.verbs import VerbAPI, read_config_from_env
from t6.verbs import Done, ProjectListInput
from http_helper import start_test_server

EXPECTED = {'people': [{'name': name} for name in ('Acme Studios', 'Acme', 'Acme Co', 'Borealis Pictures')],
            'projects': [{'name': 'Show One'}, {'name': 'Acme Studios Special'}], 'ids': []}


class PrivacyRegistryCommandTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.fake = FakeNotion()
        self.fake.add_snapshot_data_source('ds-studios', 'studios')
        self.fake.add_snapshot_data_source('ds-projects', 'projects')
        name, aliases = StudiosRow.notion_name('name'), StudiosRow.notion_name('aliases')
        self.fake.add_page('ds-studios', {name: title('Acme  Studios'), aliases: multi_select('Acme', 'Acme Co')})
        self.fake.add_page('ds-studios', {name: title('Borealis Pictures'), aliases: multi_select('Acme')})
        self.fake.add_page('ds-studios', {name: title(' '), aliases: multi_select()})
        self.fake.add_page('ds-projects', {'Name': title('Show One')})
        self.fake.add_page('ds-projects', {'Name': title('Acme Studios Special')})
        self.fake.add_page('ds-projects', {'Name': title('Show One')})
        self.sources = self.dir / 'sources.json'
        self.sources.write_text('{"studios":"ds-studios","projects":"ds-projects"}', encoding='utf-8')

    def run_command(self, *args: str, env: dict[str, str] | None = None) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with patch.dict(os.environ, env if env is not None else {'T6_NOTION_TOKEN': 'fake'}, clear=True), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            status = main(['admin', 'privacy-registry', *args], open_notion=lambda _token: self.fake.client())
        return status, out.getvalue(), err.getvalue()

    def test_writes_studio_names_and_aliases_then_project_names_once_each(self) -> None:
        target = self.dir / 'names.json'
        status, out, err = self.run_command('--data-sources', str(self.sources), '--output', str(target))
        self.assertEqual((status, out), (0, ''))
        self.assertEqual(json.loads(target.read_text(encoding='utf-8')), EXPECTED)
        self.assertEqual(err.strip(), '6 names; 0 shorter than 4 characters; 1 plain words of 4 to 6 letters')
        self.assertNotIn('Show One', err)

    def test_prints_the_registry_to_stdout_without_output(self) -> None:
        status, out, _ = self.run_command(env={'T6_NOTION_TOKEN': 'fake', 'T6_READ_DATA_SOURCES': str(self.sources)})
        self.assertEqual(status, 0)
        self.assertEqual(json.loads(out), EXPECTED)

    def test_a_reload_reads_people_and_projects_and_still_loads_the_old_array(self) -> None:
        from t6.apps.server.verbs import parse_privacy_registry
        registry = parse_privacy_registry({'people': [{'name': 'Ana Cruz', 'aliases': ['Ana'], 'handles': ['@ana']}], 'projects': [{'name': 'Show A', 'code': 'SHA'}], 'ids': ['123456']})
        self.assertEqual(([p.name for p in registry.people], [p.code for p in registry.projects], list(registry.ids)), (['Ana Cruz'], ['SHA'], ['123456']))
        self.assertEqual([p.name for p in parse_privacy_registry(['Client Corp']).people], ['Client Corp'])
        for bad in ({}, {'bad': 1}, {'people': 'x'}, {'people': [3]}, 5):
            with self.assertRaises(ValueError):
                parse_privacy_registry(bad)

    def test_refuses_without_token_or_source(self) -> None:
        self.assertEqual(self.run_command('--data-sources', str(self.sources), env={})[0], 2)
        self.sources.write_text('{"projects":"ds-projects"}', encoding='utf-8')
        status, _, err = self.run_command('--data-sources', str(self.sources))
        self.assertEqual(status, 2)
        self.assertIn("'studios'", err)

    def test_the_api_loads_the_file_and_masks_with_it(self) -> None:
        target = self.dir / 'names.json'
        self.run_command('--data-sources', str(self.sources), '--output', str(target))
        _, privacy = read_config_from_env({'T6_READ_PRIVACY_REGISTRY': str(target)})
        registry = SqliteProjectRegistry(str(self.dir / 'registry'))
        api = VerbAPI(People(registry, PreviewTokens('key')), JobQueue(str(self.dir / 'queue')), {'mcp-secret': 'mcp'},
                      lambda _: self.fake.client(), privacy_registry=privacy,
                      data_sources={'projects': 'ds-projects'})
        with patch.dict(os.environ, {'T6_NOTION_TOKEN': 'fake'}):
            server = make_server(('127.0.0.1', 0), api)
            thread = start_test_server(server)
            self.addCleanup(thread.join)
            self.addCleanup(server.shutdown)
            self.addCleanup(server.server_close)
            result = Client(f'http://127.0.0.1:{server.server_port}', 'mcp-secret').project_list(ProjectListInput())
        assert isinstance(result, Done)
        text = json.dumps(result.result)
        self.assertNotIn('Acme', text)
        self.assertNotIn('Show One', text)  # Project names are in the registry too
        self.assertIn('[project 1]', text)


# Made-up names. "The Summer" and "Show" are ordinary words; "Vex" is too short.
REGISTRY = {
    'people': [{'name': 'Zorvela  Quint', 'aliases': ['Zorvela', 'Vex', 'The Summer'], 'handles': ['@zorvq', '@ab']},
               {'name': 'Brimwald Pictures', 'aliases': ['zorvela', 'Show']}, 'Ostrek\tLune'],
    'projects': [{'name': 'Kestrivane Nights', 'code': 'KSTV26'}, {'name': 'The  Summer', 'code': 'GLDSM'}, 'Zorvela Quint'],
    'ids': ['99887766'],
}
DENYLIST = ['Brimwald Pictures', 'Kestrivane Nights', 'Ostrek Lune', 'Zorvela', 'Zorvela Quint', 'zorvq']


class PrivacyRegistryDenylistTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.file = Path(self.tmp.name) / 'privacy_registry.json'

    def run_command(self, content: str | None = None, *args: str) -> tuple[int, str, str]:
        if content is not None:
            self.file.write_text(content, encoding='utf-8')

        def no_notion(_token: str) -> NoReturn:
            raise AssertionError('--denylist-from must not contact Notion')

        out, err = io.StringIO(), io.StringIO()
        with patch.dict(os.environ, {}, clear=True), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            status = main(['admin', 'privacy-registry', '--denylist-from', str(self.file), *args], open_notion=no_notion)
        return status, out.getvalue(), err.getvalue()

    def assert_no_name(self, text: str) -> None:
        for name in ('Zorvela', 'zorv', 'Brimwald', 'Ostrek', 'Kestrivane', 'Summer', 'Show', 'Vex', 'KSTV26', 'GLDSM'):
            self.assertNotIn(name, text)

    def test_prints_each_name_alias_handle_and_project_name_once_sorted(self) -> None:
        status, out, err = self.run_command(json.dumps(REGISTRY))
        self.assertEqual(status, 0)
        self.assertEqual(out, ''.join(f'{name}\n' for name in DENYLIST))
        self.assertEqual(err.strip(), '6 names kept; left out: 2 shorter than 4 characters, 2 only ordinary words, 2 project codes')
        self.assert_no_name(err)

    def test_reads_the_old_array_format(self) -> None:
        status, out, err = self.run_command('["Zorvela Quint", "Brimwald  Pictures", "Vex"]')
        self.assertEqual((status, out), (0, 'Brimwald Pictures\nZorvela Quint\n'))
        self.assert_no_name(err)

    def test_a_missing_damaged_or_empty_result_fails_and_prints_no_list(self) -> None:
        cases = (None, '{"people": ["Zorvela Quint"', '{"people": ["Zorvela Quint"], "projects": [3]}', '{"Zorvela Quint": []}',
                 '[]', '{"people": ["Vex", "Show"], "projects": [], "ids": []}')
        for content in cases:
            with self.subTest(content=content):
                status, out, err = self.run_command(content)
                self.assertEqual((status, out), (2, ''))
                self.assertIn('"error"', err)
                self.assert_no_name(err)

    def test_refuses_output_with_the_denylist(self) -> None:
        with self.assertRaises(SystemExit):
            self.run_command('["Zorvela Quint"]', '--output', str(self.file.with_name('out.json')))

    def test_building_still_requires_data_sources(self) -> None:
        err = io.StringIO()
        with patch.dict(os.environ, {'T6_NOTION_TOKEN': 'fake'}, clear=True), contextlib.redirect_stderr(err), \
                self.assertRaises(SystemExit) as stopped:
            main(['admin', 'privacy-registry'])
        self.assertEqual(stopped.exception.code, 2)
        self.assertIn('the following arguments are required: --data-sources', err.getvalue())
