"""The one clock and the one ID helper the worker shares. Every place that needs the time or a fresh run ID takes
a `Clock` or an ID function with these as the default, so a test can inject a fixed one."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import datetime, timezone

Clock = Callable[[], datetime]


def now() -> datetime:
    return datetime.now(timezone.utc)


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:16]}"


def new_run_id() -> str:
    return new_id("run")


def new_reconcile_id() -> str:
    return new_id("reconcile")
