"""`t6 vfxprep mark|nest|rename|check|undo|restore` through the verb surface (t6-core#788, #790): preview, confirm, `no_grant`, owner-only restore."""
from __future__ import annotations

import io
import json
import os
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import patch

import test_vfxprep_writes as base
from test_vfxprep_plans import state
from cli_api_fake import client_patch
from t6.cli import main
from t6.client import Client
from t6.mcp import MCPServer
from t6.resolve.agent_jobs import agent_identity
from t6.verbs import VERBS, Done, Preview, Refused
from t6.vfxprep_verbs import VfxPrepCheckInput, VfxPrepMarkInput, VfxPrepRecoveryInput, VfxPrepRenameInput

WRITES = ('mark', 'nest', 'rename', 'check', 'undo', 'restore')


class VfxPrepWriteVerbTests(base.WritesTests):
    """Reuses the store tests' fixture (so their own tests run again here, harmlessly); the new tests go through the verb surface."""
    POINT = base.RecoveryTests.POINT

    def call(self, actor: str, verb: str, inputs: Any) -> Any:
        env = {'T6_PREVIEW_SIGNING_KEY': 'signing', 'T6_PERSON_ID': actor}
        with patch.dict(os.environ, env, clear=True), patch('t6.cli._open_registry', return_value=self.registry), client_patch(lambda _t: None):
            return getattr(Client(), 'vfxprep_' + verb)(inputs)

    def mark_inputs(self, plan: int, **extra: Any) -> VfxPrepMarkInput:
        return VfxPrepMarkInput(package=base.PACKAGE, host=base.HOST, resolve_project=base.REF, plan_job=plan, turnover='/Turnover/Ep1',
                                shots=[base.SHOT_INPUT], **extra)

    def grant(self, person: str = 'editor') -> None:
        with self.registry._transaction() as db:
            db.execute("INSERT INTO vfxprep_grants VALUES (?, ?, 'owner', 0, 9e12, NULL, 0)", (person, base.PACKAGE))

    def test_the_six_verbs_are_catalogued_and_none_is_an_mcp_tool(self) -> None:
        listed = {entry.verb for entry in VERBS if entry.noun == 'vfxprep'}
        self.assertTrue(set(WRITES) <= listed)
        for entry in VERBS:
            if entry.noun == 'vfxprep' and entry.verb in WRITES:
                self.assertFalse(entry.read_only)
        tools = {tool['name'] for tool in MCPServer(None).tools()}
        self.assertFalse({f'vfxprep__{verb}' for verb in WRITES} & tools)

    def test_mark_previews_then_confirms_for_the_owner_and_replays(self) -> None:
        plan = self.plan_job()
        inputs = self.mark_inputs(plan, idempotency_key='k')
        preview = self.call('owner', 'mark', inputs)
        self.assertIsInstance(preview, Preview)
        self.assertEqual(preview.plan['operations'][0]['op'], 'marker.add')
        done = self.call('owner', 'mark', inputs.model_copy(update={'confirm': preview.token}))
        self.assertIsInstance(done, Done)
        self.assertEqual(done.result['verb'], 'mark')
        again = self.call('owner', 'mark', inputs.model_copy(update={'confirm': preview.token}))
        self.assertEqual(again.result['apply_job'], done.result['apply_job'])

    def test_a_grantee_may_mark_but_a_person_without_a_grant_is_refused_no_grant(self) -> None:
        plan = self.plan_job()
        refused = self.call('editor', 'mark', self.mark_inputs(plan, idempotency_key='k'))
        self.assertEqual((type(refused), refused.rule), (Refused, 'no_grant'))
        self.grant()
        self.assertIsInstance(self.call('editor', 'mark', self.mark_inputs(plan, idempotency_key='k')), Preview)

    def test_rename_takes_the_sheet_text(self) -> None:
        refused = self.call('editor', 'rename', VfxPrepRenameInput(package=base.PACKAGE, host=base.HOST, resolve_project=base.REF,
                                                                  plan_job=self.plan_job(), turnover='/T', sheet='a,b'))
        self.assertEqual(refused.rule, 'no_grant')

    def test_restore_is_refused_to_a_grantee_and_previews_for_the_owner(self) -> None:
        plan = self.plan_job()
        inputs = self.mark_inputs(plan, idempotency_key='k-1')
        preview = self.call('owner', 'mark', inputs)
        done = self.call('owner', 'mark', inputs.model_copy(update={'confirm': preview.token}))
        job = done.result['apply_job']
        claim = self.jobs.claim(agent_identity(base.HOST))
        assert claim is not None
        self.jobs.check(job, claim.token, state(), agent_identity(base.HOST))
        self.jobs.report(job, claim.token, {'resolve_version': '20.2', 'restore_point': self.POINT, 'validation': {'ok': True}}, agent_identity(base.HOST))
        self.grant()
        recover = VfxPrepRecoveryInput(package=base.PACKAGE, host=base.HOST, resolve_project=base.REF, plan_job=self.plan_job(key='plan-2'),
                                       turnover='/Turnover/Ep1', apply_job=job, idempotency_key='k-r')
        refused = self.call('editor', 'restore', recover)
        self.assertEqual((type(refused), refused.rule), (Refused, 'owner_only'))
        undone = self.call('editor', 'undo', recover)  # a grant reaches undo: it is refused for the plan (nothing to reverse), not for the person
        self.assertNotIn(undone.rule if isinstance(undone, Refused) else None, ('no_grant', 'owner_only'))
        self.assertIsInstance(self.call('owner', 'restore', recover), Preview)

    def test_check_ticks_an_item_through_the_verb(self) -> None:
        project = self._project()
        with self.registry._transaction() as db:
            db.execute('UPDATE packages SET checklist = ?', (json.dumps([{**self.checklist[0], 'text': 'Picture checked', 'kind': 'pipeline', 'checked_at': None}]),))
            db.execute('INSERT INTO deliverables VALUES (?, ?, ?, NULL, NULL, NULL)', ('t6v_x', project, 'FTR'))
        inputs = VfxPrepCheckInput(package=base.PACKAGE, item='Picture checked', idempotency_key='k-c')
        preview = self.call('editor', 'check', inputs)
        self.assertIsInstance(preview, Preview)
        done = self.call('editor', 'check', inputs.model_copy(update={'confirm': preview.token}))
        self.assertIsInstance(done, Done)

    def _project(self) -> str:
        from t6.ids import EntityKind, T6Id
        from t6.registry import Registered
        self.registry._new_id = lambda: str(T6Id.mint(EntityKind.PROJECT))
        project = self.registry.register(actor='setup', idempotency_key='setup', notion_page_id='project')
        assert isinstance(project, Registered)
        return project.project.id

    def test_the_cli_reads_shots_from_a_json_file(self) -> None:
        plan = self.plan_job()
        with TemporaryDirectory() as directory:
            shots = Path(directory) / 'shots.json'
            shots.write_text(json.dumps([base.SHOT_INPUT]))
            out = io.StringIO()
            env = {'T6_PREVIEW_SIGNING_KEY': 'signing', 'T6_PERSON_ID': 'editor'}
            with patch.dict(os.environ, env, clear=True), patch('t6.cli._open_registry', return_value=self.registry), \
                 client_patch(lambda _t: None), redirect_stdout(out), redirect_stderr(io.StringIO()):
                main(['vfxprep', 'mark', '--package', base.PACKAGE, '--host', base.HOST, '--resolve-project', base.REF, '--plan-job', str(plan),
                      '--turnover', '/Turnover/Ep1', '--shots', str(shots), '--idempotency-key', 'k'])
        self.assertEqual(json.loads(out.getvalue())['rule'], 'no_grant')


if __name__ == '__main__':
    unittest.main()
