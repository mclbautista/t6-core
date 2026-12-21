"""The T6 agent (#860, spec #856): ready kinds before a claim, pause, heartbeat and status.json, each job in a child process with a
time limit, and the local `t6 agent` commands. Every test runs against the fake Resolve; none needs Resolve installed."""
from __future__ import annotations

import contextlib
import functools
import io
import json
import os
import socket
import tempfile
import time
import unittest
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest import mock

import agent_children
from agent_api_fake import FakeAPI
from t6.apps.agent import agent as agent_module
from t6.apps.agent.adapter import Adapter
from t6.apps.agent.agent import HEARTBEAT_SECONDS, Agent, run_inline
from t6.apps.agent.child import call_in_child, run_in_child
from t6.apps.agent.fake_resolve import FakeResolve
from t6.apps.agent.home import DEFAULT_LIMITS, HOME_VARIABLE, AgentHome
from t6.apps.agent.jobs import JobClient
from t6.apps.agent.resolve_adapter import CLOSED, ResolveAdapter, inspect_resolve
from t6.apps.cli import main
from t6.integrations.resolve.agent_heartbeats import AgentHeartbeats
from test_resolve_agent import Flow

PLAN = {"host": "edit-a", "resolve_project": "WED"}


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class AgentCase(unittest.TestCase):
    def setUp(self) -> None:
        self.host = FakeResolve(project_name="WED")
        self.api = FakeAPI()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.tmp = Path(directory.name)
        self.home = AgentHome(self.tmp / "agent")
        self.clock = Clock()

    def agent(self, adapters: list[Adapter] | None = None, runner: Any = run_inline, client: Any = None) -> Agent:
        return Agent(client or self.api, adapters if adapters is not None else [ResolveAdapter(self.host.scriptapp)], self.home,
                     runner=runner, clock=self.clock, version="0.6.28")

    def resolve_heartbeat(self) -> dict[str, Any]:
        adapter: dict[str, Any] = self.api.heartbeats[-1]["adapters"][0]
        return adapter

    def claims(self) -> list[Any]:
        return [args for call, args in self.api.calls if call == "claim"]


class ReadyKindsTests(AgentCase):
    def test_with_resolve_closed_the_agent_claims_nothing_and_the_heartbeat_says_why(self) -> None:
        self.host.running = False
        self.api.queue("resolve.plan", PLAN)
        self.assertIsNone(self.agent().run_once())
        self.assertEqual(self.claims(), [])
        self.assertNotIn(1, self.api.ended)
        self.assertEqual(self.resolve_heartbeat(), {"name": "resolve", "kinds": ["resolve.plan", "resolve.apply", "resolve.markers", "resolve.observe"], "ready": False,
                                                    "reason": CLOSED, "reason_code": "resolve_not_running", "app_version": None, "mcp_up": False})
        self.assertEqual(self.api.heartbeats[-1]["projects"], {"resolve": [], "premiere": []})

    def test_once_resolve_is_open_the_queued_job_runs(self) -> None:
        self.host.running = False
        self.api.queue("resolve.plan", PLAN)
        agent = self.agent()
        agent.run_once()
        self.host.running = True
        self.assertEqual(agent.run_once(), "done")
        self.assertEqual(self.claims(), [["resolve.plan", "resolve.apply", "resolve.markers", "resolve.observe"]])
        self.assertEqual(self.api.reports[1]["state"]["project"], "WED")

    def test_no_open_project_is_not_ready(self) -> None:
        self.host.project_open = False
        self.api.queue("resolve.plan", PLAN)
        self.assertIsNone(self.agent().run_once())
        self.assertEqual(self.claims(), [])
        self.assertEqual((self.resolve_heartbeat()["ready"], self.resolve_heartbeat()["reason"]), (False, "Resolve has no open project"))
        self.assertEqual(self.resolve_heartbeat()["app_version"], "19.1.0.0013")

    def test_a_failing_scripting_test_call_is_not_ready_with_the_reason(self) -> None:
        def busy() -> Any:
            raise RuntimeError("scripting connection refused")
        self.assertIsNone(self.agent([ResolveAdapter(busy)]).run_once())
        self.assertEqual(self.claims(), [])
        self.assertIn("scripting connection refused", self.resolve_heartbeat()["reason"])

    def test_a_ready_adapter_reports_its_version_and_open_project(self) -> None:
        self.agent().run_once()
        self.assertEqual(self.resolve_heartbeat(), {"name": "resolve", "kinds": ["resolve.plan", "resolve.apply", "resolve.markers", "resolve.observe"], "ready": True,
                                                    "reason": None, "reason_code": None, "app_version": "19.1.0.0013", "mcp_up": False})
        self.assertEqual(self.api.heartbeats[-1]["projects"], {"resolve": ["WED"], "premiere": []})
        self.assertEqual(self.claims(), [["resolve.plan", "resolve.apply", "resolve.markers", "resolve.observe"]])

    def test_a_down_mcp_never_blocks_a_resolve_job_and_an_up_one_is_reported(self) -> None:
        with socket.socket() as server:
            server.bind(("127.0.0.1", 0))
            server.listen()
            port = server.getsockname()[1]
            self.agent([ResolveAdapter(self.host.scriptapp, mcp_port=port)]).run_once()
            self.assertIs(self.resolve_heartbeat()["mcp_up"], True)
        self.api.queue("resolve.plan", PLAN)
        self.assertEqual(self.agent([ResolveAdapter(self.host.scriptapp, mcp_port=port)]).run_once(), "done")
        self.assertIs(self.resolve_heartbeat()["mcp_up"], False)

    def test_the_process_check_gives_each_not_ready_resolve_its_reason_code(self) -> None:
        def busy() -> Any:
            raise RuntimeError("scripting connection refused")
        cases: tuple[tuple[str, ResolveAdapter, dict[str, bool]], ...] = (("resolve_not_running", ResolveAdapter(self.host.scriptapp, running=lambda: False), {}),
                 ("scripting_unavailable", ResolveAdapter(self.host.scriptapp, running=lambda: True), {"running": False}),  # scriptapp None, process up
                 ("scripting_unavailable", ResolveAdapter(busy, running=lambda: True), {}),
                 ("no_project_open", ResolveAdapter(self.host.scriptapp, running=lambda: True), {"project_open": False}))
        for code, adapter, state in cases:
            with self.subTest(code=code, state=state):
                self.host.running, self.host.project_open = True, True
                for name, value in state.items():
                    setattr(self.host, name, value)
                self.agent([adapter]).run_once()
                heartbeat = self.resolve_heartbeat()
                self.assertEqual((heartbeat["ready"], heartbeat["reason_code"]), (False, code))
                self.assertTrue(heartbeat["reason"])  # the readable reason stays

    def test_a_paused_agent_sends_no_reason_code(self) -> None:
        self.home.set_pause("p_editor")
        self.agent().run_once()
        self.assertEqual((self.resolve_heartbeat()["ready"], self.resolve_heartbeat()["reason_code"]), (False, None))

    def test_the_heartbeat_carries_the_serial_only_when_the_agent_has_one(self) -> None:
        self.agent().run_once()
        self.assertNotIn("serial", self.api.heartbeats[-1])
        agent = Agent(self.api, [ResolveAdapter(self.host.scriptapp)], self.home, runner=run_inline, clock=self.clock, version="0.6.28", serial=lambda: "SERIAL-A")
        agent.run_once()
        self.assertEqual(self.api.heartbeats[-1]["serial"], "SERIAL-A")

    def test_resolve_running_asks_pgrep_for_the_resolve_process(self) -> None:
        from t6.apps.agent.observe import PROCESS_CALL, resolve_running
        for code, expected in ((0, True), (1, False)):
            with self.subTest(code=code), mock.patch("t6.apps.agent.observe.subprocess.run") as run:
                run.return_value.returncode = code
                self.assertIs(resolve_running(), expected)
                self.assertEqual(run.call_args.args[0], PROCESS_CALL)
        with mock.patch("t6.apps.agent.observe.subprocess.run") as run:
            run.return_value.returncode = 2
            with self.assertRaises(RuntimeError):
                resolve_running()

    def test_a_claimed_kind_no_adapter_runs_fails_the_job(self) -> None:
        class Everything(FakeAPI):
            def agent_claim(self, kinds: Any = None) -> dict[str, Any] | None:
                return super().agent_claim(None)
        api = Everything()
        api.queue("premiere.probe", {"host": "edit-a"})
        self.assertEqual(self.agent(client=api).run_once(), "failed")
        self.assertIn("does not run jobs of kind 'premiere.probe'", api.failures[1][0])

    def test_the_readiness_test_can_run_in_a_child_process(self) -> None:
        adapter = ResolveAdapter(self.host.scriptapp, inspect=functools.partial(call_in_child, inspect_resolve, self.host.scriptapp, timeout=30))
        ready = adapter.ready()
        self.assertEqual((ready.ready, ready.app_version, ready.projects), (True, "19.1.0.0013", ["WED"]))


class PauseTests(AgentCase):
    def test_a_paused_agent_claims_nothing_and_the_pause_survives_a_restart(self) -> None:
        self.api.queue("resolve.plan", PLAN)
        pause = self.home.set_pause("ana")
        self.assertIsNone(self.agent().run_once())
        self.home = AgentHome(self.tmp / "agent")  # a restart reads the same folder
        self.assertIsNone(self.agent().run_once())
        self.assertEqual(self.claims(), [])
        self.assertEqual(self.api.heartbeats[-1]["pause"], {"who": "ana", "when": pause["at"]})
        self.assertEqual((self.resolve_heartbeat()["ready"], self.resolve_heartbeat()["reason"]), (False, f"Paused by ana at {pause['at']}"))
        self.home.clear_pause()
        self.assertEqual(self.agent().run_once(), "done")
        self.assertIsNone(self.api.heartbeats[-1]["pause"])

    def test_a_pause_while_a_job_runs_lets_it_finish_and_stops_the_next_claim(self) -> None:
        self.api.queue("resolve.plan", PLAN)
        self.api.queue("resolve.plan", PLAN)

        def pause_then_run(adapter: Adapter, data: dict[str, Any], client: JobClient, *, limit: float, tick: Callable[[], None]) -> str:
            self.home.set_pause("ana")
            return run_inline(adapter, data, client, limit=limit, tick=tick)
        agent = self.agent(runner=pause_then_run)
        self.assertEqual(agent.run_once(), "done")
        self.assertIn(1, self.api.reports)
        self.assertIsNone(agent.run_once())
        self.assertEqual(len(self.claims()), 1)
        self.assertNotIn(2, self.api.ended)

    def test_a_pause_file_that_cannot_be_read_still_pauses(self) -> None:
        self.home.root.mkdir(parents=True)
        self.home.pause_path.write_text("{not json")
        self.assertEqual(self.home.pause(), {"by": "unknown", "at": "unknown"})


class HeartbeatTests(AgentCase):
    def status(self) -> dict[str, Any]:
        status: dict[str, Any] = json.loads(self.home.status_path.read_text())
        return status

    def test_status_json_matches_the_last_heartbeat(self) -> None:
        self.api.queue("resolve.plan", PLAN)
        self.agent().run_once()
        self.assertEqual(self.status()["heartbeat"], self.api.heartbeats[-1])
        self.assertIs(self.status()["delivered"], True)

    def test_status_json_is_written_when_the_heartbeat_cannot_be_sent(self) -> None:
        self.api.heartbeat_down = True
        agent = self.agent()
        agent.run_once()
        self.assertEqual(self.status()["heartbeat"], agent.report())
        self.assertEqual((self.status()["delivered"], self.status()["error"]), (False, "API unreachable"))

    def test_the_heartbeat_names_the_current_job_while_it_runs(self) -> None:
        self.api.queue("resolve.plan", PLAN)
        self.agent().run_once()
        self.assertEqual([beat["current_job"] for beat in self.api.heartbeats], [None, 1, None])

    def test_heartbeats_go_out_every_30_seconds(self) -> None:
        agent = self.agent()
        agent.run_once()
        agent.run_once()
        self.assertEqual(len(self.api.heartbeats), 1)
        self.clock.now += HEARTBEAT_SECONDS
        agent.run_once()
        self.assertEqual(len(self.api.heartbeats), 2)

    def test_while_a_job_runs_its_ticks_send_heartbeats_without_asking_the_adapter(self) -> None:
        self.api.queue("resolve.plan", PLAN)
        adapter = ResolveAdapter(self.host.scriptapp)

        def ticking(adapter: Adapter, data: dict[str, Any], client: JobClient, *, limit: float, tick: Callable[[], None]) -> str:
            self.host.running = False  # a heartbeat during the job reports the readiness from before it
            self.clock.now += HEARTBEAT_SECONDS
            tick()
            self.host.running = True
            return run_inline(adapter, data, client, limit=limit, tick=tick)
        self.agent([adapter], runner=ticking).run_once()
        during = self.api.heartbeats[2]
        self.assertEqual((during["current_job"], during["adapters"][0]["ready"]), (1, True))

    def test_the_heartbeat_is_accepted_by_the_agent_api(self) -> None:
        flow = Flow(self)
        self.home.set_pause("ana")
        Agent(flow.a.client, [ResolveAdapter(self.host.scriptapp)], self.home, runner=run_inline, version="0.6.28").run_once()
        self.assertIs(self.status()["delivered"], True)  # a paused heartbeat is accepted too
        self.home.clear_pause()
        Agent(flow.a.client, [ResolveAdapter(self.host.scriptapp)], self.home, runner=run_inline, version="0.6.28").run_once()
        self.assertIs(self.status()["delivered"], True)
        row = AgentHeartbeats(flow.registry).get("edit-a")
        assert row is not None
        sent = self.status()["heartbeat"]
        self.assertEqual({k: row[k] for k in sent}, sent)
        self.assertEqual(row["projects"], {"resolve": ["WED"], "premiere": []})


class ChildProcessTests(AgentCase):
    def child_agent(self, limit: float) -> Agent:
        self.home.root.mkdir(parents=True)
        self.home.config_path.write_text(json.dumps({"limits": {agent_children.KIND: limit}}))
        return Agent(self.api, [agent_children.ScriptedAdapter()], self.home, version="0.6.28")  # run_in_child, the real clock

    def test_a_job_past_its_limit_is_killed_and_failed_with_the_reason_and_the_agent_keeps_running(self) -> None:
        self.api.queue(agent_children.KIND, {"step": "sleep"})
        self.api.queue(agent_children.KIND, {"step": "report"})
        agent = self.child_agent(1)
        started = time.monotonic()
        self.assertEqual(agent.run_once(), "killed")
        self.assertLess(time.monotonic() - started, 30)
        self.assertEqual(self.api.failures[1], ("Killed: the test.job job ran past its time limit of 1 s", None))
        self.assertEqual(agent.run_once(), "done")
        self.assertNotEqual(self.api.reports[2]["pid"], os.getpid())  # the job ran in a child process
        self.assertIsNone(self.api.heartbeats[-1]["current_job"])

    def test_a_kill_fails_the_job_with_the_restore_point_already_written(self) -> None:
        self.api.queue(agent_children.KIND, {"step": "restore_then_sleep"})
        self.assertEqual(self.child_agent(1).run_once(), "killed")
        reason, data = self.api.failures[1]
        self.assertIn("time limit", reason)
        self.assertEqual(data, {"resolve_version": "19.1", "restore_point": agent_children.RESTORE})

    def test_a_child_that_dies_without_an_outcome_fails_the_job(self) -> None:
        self.api.queue(agent_children.KIND, {"step": "exit"})
        self.assertEqual(self.child_agent(30).run_once(), "failed")
        self.assertIn("exit code 3", self.api.failures[1][0])

    def test_the_child_calls_the_api_through_the_agent(self) -> None:
        self.api.queue(agent_children.KIND, {"step": "extend"})
        self.assertEqual(self.child_agent(30).run_once(), "done")
        self.assertIn(("extend", 1), self.api.calls)

    def test_the_lease_is_extended_while_the_child_runs_and_a_lost_claim_kills_it(self) -> None:
        job = self.api.queue(agent_children.KIND, {"step": "sleep"})
        data = self.api.agent_claim()
        assert data is not None
        ticks = 0

        def tick() -> None:
            nonlocal ticks
            ticks += 1
            if ticks == 5:  # about a second in: the claim is gone
                self.api.claim_lost = True
        outcome = run_in_child(agent_children.ScriptedAdapter(), data, self.api, limit=30, extend_every=0.3, tick=tick)
        self.assertEqual(outcome, "lost")
        self.assertGreaterEqual(len([c for c in self.api.calls if c == ("extend", job)]), 2)
        self.assertNotIn(job, self.api.ended)

    def test_the_limit_counts_from_when_the_child_has_started(self) -> None:
        job = self.api.queue(agent_children.KIND, {"step": "report"})
        data = self.api.agent_claim()
        assert data is not None
        outcome = run_in_child(agent_children.SlowToStartAdapter(2), data, self.api, limit=1)  # starting takes longer than the limit
        self.assertEqual(outcome, "done")
        self.assertNotEqual(self.api.reports[job]["pid"], os.getpid())

    def test_a_child_that_never_starts_fails_the_job_with_its_own_reason(self) -> None:
        job = self.api.queue(agent_children.KIND, {"step": "report"})
        data = self.api.agent_claim()
        assert data is not None
        started = time.monotonic()
        outcome = run_in_child(agent_children.SlowToStartAdapter(120), data, self.api, limit=30, start_limit=1)
        self.assertEqual(outcome, "killed")
        self.assertLess(time.monotonic() - started, 30)
        self.assertEqual(self.api.failures[job], ("Killed: the test.job job's process did not start within 1 s", None))
        self.assertNotIn(job, self.api.reports)

    def test_a_plan_job_runs_in_a_child_process_against_the_fake_resolve(self) -> None:
        self.api.queue("resolve.plan", PLAN)
        agent = Agent(self.api, [ResolveAdapter(self.host.scriptapp)], self.home, version="0.6.28")
        self.assertEqual(agent.run_once(), "done")
        self.assertEqual(self.api.reports[1]["state"]["main"], "MAIN")

    def test_call_in_child(self) -> None:
        self.assertEqual(call_in_child(agent_children.answer, 21, timeout=30), 42)
        with self.assertRaisesRegex(RuntimeError, "ValueError: bad value 1"):
            call_in_child(agent_children.broken, 1, timeout=30)
        with self.assertRaises(TimeoutError):
            call_in_child(agent_children.hang, 1, timeout=0.5)


class HomeAndCommandTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name) / "agent"
        patcher = mock.patch.dict(os.environ, {HOME_VARIABLE: str(self.root)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def t6(self, *argv: str) -> Any:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(main(["agent", *argv]), 0)
        return json.loads(out.getvalue())

    def test_limits_default_to_plan_and_markers_5_apply_30_probe_10_minutes_and_config_overrides_them(self) -> None:
        home = AgentHome()
        self.assertEqual(home.root, self.root)
        self.assertEqual(home.config().limits, {"resolve.plan": 300, "resolve.apply": 1800, "premiere.probe": 600, "resolve.markers": 300, "resolve.observe": 300})
        self.assertEqual(DEFAULT_LIMITS["resolve.apply"], 1800)
        self.root.mkdir(parents=True)
        home.config_path.write_text(json.dumps({"limits": {"resolve.apply": 60}, "resolve_mcp_port": 9000}))
        self.assertEqual((home.config().limits["resolve.apply"], home.config().limits["resolve.plan"], home.config().resolve_mcp_port), (60, 300, 9000))
        bads: list[Any] = [{"limits": {"resolve.apply": 0}}, {"limits": {"resolve.apply": "1"}}, {"resolve_mcp_port": "9000"}, []]
        for bad in bads:
            home.config_path.write_text(json.dumps(bad))
            with self.assertRaises(ValueError):
                home.config()

    def test_pause_resume_and_status(self) -> None:
        self.assertEqual(self.t6("status"), {"home": str(self.root), "pause": None, "status": None})
        paused = self.t6("pause", "--by", "ana")["pause"]
        self.assertEqual(paused["by"], "ana")
        self.assertEqual(json.loads((self.root / "pause.json").read_text()), paused)
        self.assertEqual(self.t6("status")["pause"], paused)
        self.assertEqual(self.t6("resume"), {"pause": None})
        self.assertFalse((self.root / "pause.json").exists())
        self.assertIsNone(self.t6("status")["pause"])

    def test_pause_records_this_account_by_default(self) -> None:
        with mock.patch("getpass.getuser", return_value="editor"):
            self.assertEqual(self.t6("pause")["pause"]["by"], "editor")

    def test_status_shows_the_last_heartbeat(self) -> None:
        api, home = FakeAPI(), AgentHome()
        Agent(api, [ResolveAdapter(FakeResolve(project_name="WED").scriptapp)], home, runner=run_inline, version="0.6.28").run_once()
        self.assertEqual(self.t6("status")["status"]["heartbeat"], api.heartbeats[-1])

    def test_run_starts_the_loop_with_the_resolve_adapter(self) -> None:
        with mock.patch.object(agent_module.Agent, "run_forever") as run_forever, mock.patch.dict(os.environ, {"T6_API_URL": "http://api.test", "T6_API_SECRET": "s"}):
            self.assertEqual(main(["agent", "run"]), 0)
        run_forever.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
