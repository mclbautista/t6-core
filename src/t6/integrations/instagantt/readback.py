"""What apply and reconcile share when they read the page back: wait for `In Sync`, read the whole grid, and map a
refusal to an outcome reason.

Pure logic over a `ScheduleBrowser`. It writes nothing.
"""

from __future__ import annotations

from typing import Final

from t6.integrations.instagantt.browser import ScheduleBrowser
from t6.integrations.instagantt.clock import Clock
from t6.integrations.instagantt.live import LiveScheduleSnapshot, OutcomeReason, RefusalCode, TargetScope
from t6.integrations.instagantt.live_read import read_snapshot

SYNC_ATTEMPTS: Final = 5

REFUSAL_REASON: Final[dict[RefusalCode, OutcomeReason]] = {
    "auth_expired": "auth_expired",
    "wrong_account": "wrong_account",
    "wrong_project": "wrong_project",
    "grid_incomplete": "incomplete_coverage",
    "stale_target": "stale_expectation",
}


class NotInSync(Exception):
    """The page never reached `In Sync` within the allowed waits."""


def wait_in_sync(browser: ScheduleBrowser, sync_attempts: int) -> int | None:
    """Poll the sync label. Return how many waits it took, or None if it never reached `In Sync`."""
    for waits in range(sync_attempts + 1):
        if browser.sync_state() == "in_sync":
            return waits
        if waits < sync_attempts:
            browser.settle()
    return None


def fresh_read(browser: ScheduleBrowser, scope: TargetScope, clock: Clock, sync_attempts: int) -> LiveScheduleSnapshot:
    """The whole grid, read while the page shows `In Sync` (login, project and coverage are checked by
    `read_snapshot`). Raises `WorkerRefusal`, `BrowserUnavailable` or `NotInSync`."""
    snapshot = read_snapshot(browser, scope, clock=clock)
    waited = wait_in_sync(browser, sync_attempts)
    if waited is None:
        raise NotInSync
    if waited:  # the page was still saving: what it showed may have been old
        snapshot = read_snapshot(browser, scope, clock=clock)
    return snapshot
