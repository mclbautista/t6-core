"""The scheduled stamp observation (#381, spec #856 D11): every `T6_BAY_STAMP_OBSERVE_SECONDS` (default 6 hours, `0` is off) the API queues a
read-only `resolve.observe` job for each agent host whose latest heartbeat shows an open Resolve project. It runs on the clock's boundaries,
never at start, and only ever queues the read kind: the agent reads the open project and writes nothing."""
from __future__ import annotations

import sys
import time as clocks
from collections.abc import Callable, Mapping
from typing import Any

from t6.integrations.resolve.agent_jobs import ResolveAgentJobs

DEFAULT_SECONDS = 6 * 3600


def observe_every(environ: Mapping[str, str]) -> float | None:
    """The seconds between scheduled observations, or None when they are off."""
    seconds = float(environ.get('T6_BAY_STAMP_OBSERVE_SECONDS', DEFAULT_SECONDS) or DEFAULT_SECONDS)
    return seconds if seconds > 0 else None


def run_forever(registry: Any, every: float, *, clock: Callable[[], float] = clocks.time, sleep: Callable[[float], None] = clocks.sleep) -> None:
    """Queue the observations at each multiple of `every` seconds; the first is the next boundary. A failed run waits for the next one."""
    while True:
        slot = int(clock() // every) + 1
        sleep(max(1.0, slot * every - clock()))
        try:
            ResolveAgentJobs(registry).enqueue_observations(f'slot-{slot}')
        except Exception as error:  # one bad run must not stop the next
            print(f't6.server: bay stamp observation failed: {type(error).__name__}', file=sys.stderr, flush=True)
