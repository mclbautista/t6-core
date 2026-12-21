"""Every Resolve scripting call under a time limit (#579 rule 2, #863).

A `fusionscript` call can block for good: `LoadProject` behind a modal prompt on another Mac, `SaveProject` in a read-only session.
`timed_connect` wraps one `scriptapp` connection so that each call runs on one worker thread and the job waits at most `limit` seconds
for its answer. Past the limit the call raises `ResolveBlocked` with the reason `resolve_blocked`, and every later call on that
connection raises it at once, so the job fails with that reason and nothing retries the call. The blocked thread is left behind; the
job's child process ends with it (`t6.apps.agent.child`). Objects Resolve returns (timelines, clips, folders) come back wrapped the same
way and are unwrapped when they are passed back to Resolve.
"""
from __future__ import annotations

import queue
import threading
import weakref
from collections.abc import Callable
from typing import Any

from .session import ResolveBlocked

_PLAIN = (str, bytes, int, float, bool, type(None))


def _work(tasks: "queue.SimpleQueue[Callable[[], None] | None]") -> None:
    while (task := tasks.get()) is not None:
        task()


class _Caller:
    """The worker thread of one connection, and whether a call on it has blocked."""

    def __init__(self, limit: float) -> None:
        self.limit = limit
        self.blocked: str | None = None
        self.tasks: queue.SimpleQueue[Callable[[], None] | None] = queue.SimpleQueue()
        threading.Thread(target=_work, args=(self.tasks,), name="t6-resolve-calls", daemon=True).start()
        weakref.finalize(self, self.tasks.put, None)  # the thread ends with the connection

    def call(self, name: str, function: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        if self.blocked is not None:
            raise ResolveBlocked(self.blocked)
        done = threading.Event()
        answer: dict[str, Any] = {}

        def task() -> None:
            try:
                answer["value"] = function(*args, **kwargs)
            except BaseException as error:  # handed back to the job's thread
                answer["error"] = error
            finally:
                done.set()
        self.tasks.put(task)
        if not done.wait(self.limit):
            self.blocked = f"resolve_blocked: Resolve did not answer {name} within {self.limit:g} s; the job stops and is not retried"
            raise ResolveBlocked(self.blocked)
        if "error" in answer:
            raise answer["error"]
        return _wrap(self, answer["value"])


class _Timed:
    """A Resolve scripting object whose method calls go through its connection's `_Caller`."""

    __slots__ = ("_target", "_caller")

    def __init__(self, target: Any, caller: _Caller) -> None:
        self._target, self._caller = target, caller

    def __getattr__(self, name: str) -> Any:
        value = getattr(self._target, name)
        if not callable(value):
            return _wrap(self._caller, value)

        def call(*args: Any, **kwargs: Any) -> Any:
            return self._caller.call(name, value, *_unwrap(args), **_unwrap(kwargs))
        return call


def _wrap(caller: _Caller, value: Any) -> Any:
    if isinstance(value, _PLAIN):
        return value
    if isinstance(value, (list, tuple)):
        return type(value)(_wrap(caller, v) for v in value)
    if isinstance(value, dict):
        return {k: _wrap(caller, v) for k, v in value.items()}
    return _Timed(value, caller)


def _unwrap(value: Any) -> Any:
    if isinstance(value, _Timed):
        return value._target
    if isinstance(value, (list, tuple)):
        return type(value)(_unwrap(v) for v in value)
    if isinstance(value, dict):
        return {k: _unwrap(v) for k, v in value.items()}
    return value


def timed_connect(connect: Callable[[], Any], limit: float) -> Any:
    """`connect()` (one `scriptapp` connection, or None), with it and every call on what it returns limited to `limit` seconds."""
    return _Caller(limit).call("scriptapp", connect)
