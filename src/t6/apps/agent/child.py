"""Each job in its own child process with a time limit (spec #856 D4, D22).

The child runs `adapter.run(job)` and makes no API call itself: its four job calls (extend, check, report, fail) go over a pipe to
the agent, which makes them with its own client. While the child runs, the agent extends the 300 s lease every `EXTEND_SECONDS` and
calls `tick` (the heartbeat). A child past its limit is killed and the job failed with the reason and whatever the child recorded
(the restore point, once written). The agent keeps running.

The limit counts from when the child has started, not from when the agent asked to start it: a `spawn` child boots a fresh
interpreter and imports its modules, which on a busy machine can take longer than a short limit. The child sends `started` once its
arguments are loaded and before the job's code runs. Until then a separate, generous `START_SECONDS` applies, so a child that never
starts still ends its job failed, with a reason that says so.

The context is `spawn`, so a child imports its app's scripting module itself: each job gets a fresh `scriptapp`, and a hung
`fusionscript` call kills one job, not the agent. `call_in_child` runs one function the same way (the adapter's readiness test).
"""
from __future__ import annotations

import multiprocessing
import time
from collections.abc import Callable
from multiprocessing.connection import Connection
from typing import Any, TypeVar

from t6.client import APIError

from .adapter import Adapter
from .jobs import Job, JobClient, run_job

EXTEND_SECONDS = 60.0
START_SECONDS = 120.0
_CALLS = ("agent_extend", "agent_check", "agent_report", "agent_fail")
_context = multiprocessing.get_context("spawn")
T = TypeVar("T")


class _PipeClient:
    """The child's side of the job calls: each goes to the agent, which answers `ok` or the API error to raise again here."""

    def __init__(self, conn: Connection) -> None:
        self.conn = conn

    def _call(self, name: str, *args: Any) -> None:
        self.conn.send(("call", name, args))
        answer = self.conn.recv()
        if answer[0] == "error":
            raise APIError(answer[2], answer[1])

    def agent_extend(self, job_id: int, token: str) -> None:
        self._call("agent_extend", job_id, token)

    def agent_check(self, job_id: int, token: str, state: dict[str, Any]) -> None:
        self._call("agent_check", job_id, token, state)

    def agent_report(self, job_id: int, token: str, data: dict[str, Any]) -> None:
        self._call("agent_report", job_id, token, data)

    def agent_fail(self, job_id: int, token: str, reason: str, data: dict[str, Any] | None = None) -> None:
        self._call("agent_fail", job_id, token, reason, data)


def _job_child(adapter: Adapter, data: dict[str, Any], conn: Connection) -> None:
    conn.send(("started",))
    job = Job(data, _PipeClient(conn), note=lambda recorded: conn.send(("note", recorded)))
    conn.send(("outcome", run_job(adapter.run, job)))


def _serve(client: JobClient, name: str, args: tuple[Any, ...]) -> tuple[Any, ...]:
    if name not in _CALLS:
        return ("error", None, f"the child asked for {name!r}")
    try:
        getattr(client, name)(*args)
    except APIError as error:
        return ("error", error.status, str(error))
    return ("ok",)


def _stop(process: Any, grace: float = 0) -> None:
    """End the child: wait up to `grace` seconds for it to exit, then kill it."""
    process.join(grace)
    if process.is_alive():
        process.kill()
    process.join(5)


def run_in_child(adapter: Adapter, data: dict[str, Any], client: JobClient, *, limit: float, tick: Callable[[], None] = lambda: None,
                 start_limit: float = START_SECONDS, extend_every: float = EXTEND_SECONDS, clock: Callable[[], float] = time.monotonic,
                 poll: float = 0.2) -> str:
    """Run one claimed job in a child process: its outcome word, `killed` past `limit` seconds from the child's start or when the child
    has not started within `start_limit` seconds (the job failed with the reason), or `lost` when an extend finds the claim gone (the
    child is killed and writes nothing more)."""
    job = Job(data, client)
    parent, child = _context.Pipe()
    process = _context.Process(target=_job_child, args=(adapter, data, child), name=f"t6-agent-job-{job.id}", daemon=True)
    process.start()
    child.close()
    spawned = extended = clock()
    started: float | None = None
    recorded: dict[str, Any] = {}
    try:
        while True:
            message = None
            if parent.poll(poll):
                try:
                    message = parent.recv()
                except EOFError:
                    message = ("exited",)
            if message is not None:
                if message[0] == "started":
                    started = clock()
                elif message[0] == "call":
                    parent.send(_serve(client, message[1], message[2]))
                elif message[0] == "note":
                    recorded.update(message[1])
                elif message[0] == "outcome":
                    return str(message[1])
                else:
                    process.join(5)
                    job.fail(f"The job's process ended without an outcome (exit code {process.exitcode})", recorded or None)
                    return "failed"
            now = clock()
            if started is None and now - spawned > start_limit:
                _stop(process)
                job.fail(f"Killed: the {job.kind} job's process did not start within {start_limit:g} s", recorded or None)
                return "killed"
            if started is not None and now - started > limit:
                _stop(process)
                job.fail(f"Killed: the {job.kind} job ran past its time limit of {limit:g} s", recorded or None)
                return "killed"
            if now - extended >= extend_every:
                try:
                    client.agent_extend(job.id, job.token)
                except APIError as error:
                    if error.status == 409:
                        _stop(process)
                        return "lost"
                extended = now
            tick()
    finally:
        _stop(process, grace=2)
        parent.close()


def _call_child(function: Callable[..., Any], args: tuple[Any, ...], conn: Connection) -> None:
    try:
        conn.send(("ok", function(*args)))
    except Exception as error:
        conn.send(("error", f"{type(error).__name__}: {error}"))


def call_in_child(function: Callable[..., T], *args: Any, timeout: float) -> T:
    """`function(*args)` in a child process; raises `TimeoutError` past `timeout` seconds (the child is killed) and `RuntimeError`
    with the child's error."""
    parent, child = _context.Pipe()
    process = _context.Process(target=_call_child, args=(function, args, child), daemon=True)
    process.start()
    child.close()
    try:
        if not parent.poll(timeout):
            _stop(process)
            raise TimeoutError(f"no answer in {timeout:g} s")
        try:
            answer = parent.recv()
        except EOFError:
            process.join(5)
            raise RuntimeError(f"the process ended without an answer (exit code {process.exitcode})") from None
        if answer[0] == "error":
            raise RuntimeError(answer[1])
        result: T = answer[1]
        return result
    finally:
        _stop(process, grace=2)
        parent.close()
