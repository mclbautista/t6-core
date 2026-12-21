"""vfxprep writes without `host` (#862, spec #856 D7): the Mac is picked from the agents' heartbeats, else `NeedsPerson` with labelled choices."""
import json
import os
import tempfile
import unittest
from typing import Any
from unittest.mock import patch

from t6.ids import EntityKind, T6Id
from t6.persons.person import People
from t6.projects.registry import Registered
from t6.integrations.resolve.agent_heartbeats import UNOBSERVED_SECONDS, AgentHeartbeats
from t6.integrations.resolve.agent_jobs import agent_identity
from t6.client import Client
from t6.integrations.notion.testing import FakeNotion, rich_text, title
from t6.preview import PreviewTokens
from t6.projects.registry import Rotation
from t6.projects.registry.sqlite import SqliteProjectRegistry
from t6.integrations.resolve.agent_jobs import ResolveAgentJobs
from t6.apps.server.http import make_server
from t6.apps.server.queue import JobQueue
from t6.apps.server.verbs import VerbAPI
from t6.verbs import Done, NeedsPerson, Preview, Refused
from t6.deliverables.vfxprep.verbs import VfxPrepMarkInput
from t6.deliverables.vfxprep.writes import VfxprepWrites
from test_resolve_agent import HEARTBEAT
import test_vfxprep_writes as writes
from test_vfxprep_plans import state
from test_vfxprep_writes import HOST, REF
from http_helper import start_test_server
from test_person import MemoryRegistry

OTHER = 'edit-b'
OWNER = 't6n_' + '1' * 32


class Names:
    """The Notion side of the pick: `project resolve` for Resolve project names, and the Machine names from `machine list`."""

    def __init__(self, projects: dict[str, str] | None = None, machines: dict[str, str] | None = None) -> None:
        self.projects, self.machines = projects or {}, machines or {}

    def project_of(self, resolve_project: str) -> str | None:
        return self.projects.get(resolve_project)

    def machine_name(self, host: str) -> str | None:
        return self.machines.get(host)


class HostPickTests(unittest.TestCase):
    def setUp(self) -> None:
        self.registry = MemoryRegistry()
        self.addCleanup(self.registry.db.close)
        self.registry._new_id = lambda: str(T6Id.mint(EntityKind.PROJECT))
        project = self.registry.register(actor='setup', idempotency_key='setup', notion_page_id='project')
        assert isinstance(project, Registered)
        self.project = project.project.id
        with self.registry._transaction() as db:
            for person in ('owner', 'editor'):
                db.execute("INSERT INTO persons VALUES (?, 'staff', '[]', '[]', NULL, 0, 1)", (person,))
            db.execute("INSERT INTO person_permissions VALUES ('owner', 'admin')")
            db.execute('INSERT INTO deliverables VALUES (?, ?, ?, NULL, NULL, NULL)', ('t6v_x', self.project, 'FTR'))
            db.execute("INSERT INTO media_locations VALUES ('t6m_r', ?, ?, 'resolve-project', ?, 'resolve-project', 1, NULL)", (self.project, self.project, REF))
            checklist = [{'text': 'Premiere read checked', 'kind': 'mise', 'blocking': True, 'checked_at': 1.0, 'checked_by': 'owner'}]
            db.execute("INSERT INTO packages VALUES (?, 't6v_x', 'vfx_prep', 'owner', 'x', 'owner', NULL, ?, ?, 'prepared', NULL, 1)",
                       (writes.PACKAGE, json.dumps({'read': {'sequence': 'Ep1_Locked'}}), json.dumps(checklist)))
            writes.WritesTests.add_shot(db, writes.SHOT, 'VFX_010', 'remove wire', 240, 3, 'read')
        self.tokens = PreviewTokens('signing')
        self.jobs = ResolveAgentJobs(self.registry)

    def plan_job(self) -> int:
        with self.registry._transaction() as db:
            job = self.jobs.enqueue_plan(db, host=HOST, resolve_project=REF, key='plan-1')
        claim = self.jobs.claim(agent_identity(HOST))
        assert claim is not None
        self.jobs.report(job, claim.token, {'resolve_version': '20.2', 'state': state()}, agent_identity(HOST))
        return job

    def values(self) -> dict[str, Any]:
        return {'package': writes.PACKAGE, 'host': HOST, 'resolve_project': REF, 'plan_job': self.plan_job(), 'turnover': '/Turnover/Ep1'}

    def apply_jobs(self) -> int:
        with self.registry._transaction() as db:
            return int(db.execute("SELECT COUNT(*) FROM internal_jobs WHERE kind = 'resolve.apply'").fetchone()[0])

    def beat(self, host: str, *resolve_projects: str) -> None:
        AgentHeartbeats(self.registry).record(agent_identity(host), {**HEARTBEAT, 'projects': {'resolve': list(resolve_projects), 'premiere': []}})

    def picker(self, names: Names | None = None) -> VfxprepWrites:
        return VfxprepWrites(self.registry, self.tokens, People(self.registry, self.tokens), self.jobs,
                             names=names or Names(machines={HOST: 'Deco 202', OTHER: 'Deco 203'}))

    def without_host(self) -> dict[str, Any]:
        values = self.values()
        del values['host']
        return values

    def test_one_mac_with_the_project_open_gets_the_job_without_a_host(self) -> None:
        self.beat(HOST, REF)
        self.beat(OTHER, 'Local/Other/Ep9')
        writes, values = self.picker(), self.without_host()
        preview = writes.write('mark', values, actor='owner', idempotency_key='k-pick')
        assert isinstance(preview, Preview), preview
        self.assertEqual(preview.plan['host'], HOST)
        done = writes.write('mark', values, actor='owner', idempotency_key='k-pick', confirm=preview.token)
        assert isinstance(done, Done), done
        job = self.jobs.job(done.result['apply_job'])
        assert job is not None
        self.assertEqual((job.queue, job.payload['host']), ('agent-' + HOST, HOST))

    def test_a_resolve_project_with_no_media_location_is_mapped_with_project_resolve(self) -> None:
        self.beat(HOST, 'Local/Show/Ep1 copy')
        self.beat(OTHER, 'Local/Other/Ep9')
        preview = self.picker(Names(projects={'Local/Show/Ep1 copy': self.project})).write('mark', self.without_host(), actor='owner')
        assert isinstance(preview, Preview), preview
        self.assertEqual(preview.plan['host'], HOST)

    def test_two_macs_with_the_project_open_need_a_person_with_each_labelled(self) -> None:
        self.beat(HOST, REF)
        self.beat(OTHER, REF)
        answer = self.picker().write('mark', self.without_host(), actor='owner')
        assert isinstance(answer, NeedsPerson), answer
        self.assertEqual(answer.choices, [{'host': HOST, 'label': 'Deco 202'}, {'host': OTHER, 'label': 'Deco 203'}])
        self.assertEqual(self.apply_jobs(), 0)

    def test_no_mac_with_the_project_open_needs_a_person_choosing_among_the_resolve_macs(self) -> None:
        self.beat(HOST, 'Local/Other/Ep9')
        AgentHeartbeats(self.registry).record(agent_identity(OTHER), {**HEARTBEAT, 'adapters': [HEARTBEAT['adapters'][1]], 'projects': {'resolve': [], 'premiere': ['Ep1.prproj']}})  # Premiere only
        answer = self.picker(Names(machines={HOST: 'Deco 202'})).write('mark', self.without_host(), actor='owner')
        assert isinstance(answer, NeedsPerson), answer
        self.assertEqual(answer.choices, [{'host': HOST, 'label': 'Deco 202'}])

    def test_a_mac_with_no_machine_name_is_labelled_by_its_host(self) -> None:
        self.beat(HOST, REF)
        self.beat(OTHER, REF)
        answer = self.picker(Names()).write('mark', self.without_host(), actor='owner')
        assert isinstance(answer, NeedsPerson), answer
        self.assertEqual([choice['label'] for choice in answer.choices or []], [HOST, OTHER])

    def test_an_unobserved_mac_is_never_picked(self) -> None:
        self.beat(OTHER, REF)
        now = self.registry._clock()
        self.registry._clock = lambda: now + UNOBSERVED_SECONDS + 1
        self.beat(HOST, 'Local/Other/Ep9')
        answer = self.picker().write('mark', self.without_host(), actor='owner')
        assert isinstance(answer, NeedsPerson), answer
        self.assertEqual(answer.choices, [{'host': HOST, 'label': 'Deco 202'}])

    def test_an_explicit_host_still_works_whatever_the_heartbeats_say(self) -> None:
        self.beat(OTHER, REF)
        values = self.values()
        preview = self.picker().write('mark', values, actor='owner')
        assert isinstance(preview, Preview), preview
        self.assertEqual(preview.plan['host'], HOST)

    def test_without_the_grant_the_pick_is_refused_before_any_mac_is_named(self) -> None:
        self.beat(HOST, REF)
        self.beat(OTHER, REF)
        refused = self.picker().write('mark', self.without_host(), actor='editor')
        self.assertEqual(refused.rule if isinstance(refused, Refused) else None, 'no_grant')


class ServerPickTests(unittest.TestCase):
    """Through the API: the server maps Resolve project names with `project resolve` and labels the Macs with their Bays names."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.notion = FakeNotion()
        for source in ('projects', 'bays'):
            self.notion.add_snapshot_data_source(source, source)
        page = self.notion.add_page('projects', {'Name': title('Example Show')})
        self.notion.add_page('bays', {'Name': title('Deco 202'), 'Hostname': rich_text('Deco-202')})
        self.notion.add_page('bays', {'Name': title('Deco 203'), 'Hostname': rich_text('Deco-203')})
        self.registry = registry = SqliteProjectRegistry(tmp.name + '/registry')
        registered = registry.register(actor='setup', idempotency_key='p', notion_page_id=page['id'], code='EXS', rotation=Rotation.IN)
        assert isinstance(registered, Registered)
        with registry._transaction() as db:
            db.execute("INSERT INTO persons VALUES (?, 'staff', '[]', '[]', NULL, 0, 1)", (OWNER,))
            db.execute("INSERT INTO person_permissions VALUES (?, 'admin')", (OWNER,))
            db.execute('INSERT INTO deliverables VALUES (?, ?, ?, NULL, NULL, NULL)', ('t6v_x', registered.project.id, 'FTR'))
            db.execute("INSERT INTO packages VALUES (?, 't6v_x', 'vfx_prep', ?, 'x', ?, NULL, '{}', '[]', 'prepared', NULL, 1)", (writes.PACKAGE, OWNER, OWNER))
        api = VerbAPI(People(registry, PreviewTokens('key')), JobQueue(tmp.name + '/queue'), {'owner-secret': OWNER}, lambda _: self.notion.client(),
                      data_sources={'projects': 'projects', 'bays': 'bays'})
        env = patch.dict(os.environ, {'T6_NOTION_TOKEN': 'fake', 'T6_PREVIEW_SIGNING_KEY': 'key'})
        env.start()
        self.addCleanup(env.stop)
        server = make_server(('127.0.0.1', 0), api)
        thread = start_test_server(server)
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.client = Client(f'http://127.0.0.1:{server.server_port}', 'owner-secret')
        jobs = ResolveAgentJobs(registry)
        with registry._transaction() as db:
            self.plan = jobs.enqueue_plan(db, host='deco-202', resolve_project='Local/Shows/EXS_Ep1_Online', key='plan-1')

    def beat(self, host: str, *resolve_projects: str) -> None:
        AgentHeartbeats(self.registry).record(agent_identity(host), {**HEARTBEAT, 'projects': {'resolve': list(resolve_projects), 'premiere': []}})

    def mark(self) -> Any:
        return self.client.vfxprep_mark(VfxPrepMarkInput(package=writes.PACKAGE, resolve_project='Local/Shows/EXS_Ep1_Online', plan_job=self.plan,
                                                         turnover='/Turnover/Ep1'))

    def test_the_project_code_in_the_open_resolve_project_name_picks_the_mac(self) -> None:
        self.beat('deco-202', 'Local/Shows/EXS_Ep1_Online')
        self.beat('deco-203', 'Local/Shows/Another_Show')
        refused = self.mark()  # the plan job is not finished, so the write stops there: past the pick, on deco-202
        self.assertEqual((refused.outcome, getattr(refused, 'rule', None)), ('refused', 'plan_job'))

    def test_two_macs_with_the_project_open_are_offered_by_their_bays_names(self) -> None:
        self.beat('deco-202', 'Local/Shows/EXS_Ep1_Online')
        self.beat('deco-203', 'Local/Shows/EXS_Ep1_Online')
        answer = self.mark()
        assert isinstance(answer, NeedsPerson), answer
        self.assertEqual(answer.choices, [{'host': 'deco-202', 'label': 'Deco 202'}, {'host': 'deco-203', 'label': 'Deco 203'}])


if __name__ == '__main__':
    unittest.main()
