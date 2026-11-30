"""`ScheduleWorker` over a browser driver. Read only for now: `apply` lands with #822 and #823."""

from __future__ import annotations

from t6.instagantt.browser import ScheduleBrowser
from t6.instagantt.live import ApplyResult, LiveScheduleSnapshot, PlanPayload, TargetScope
from t6.instagantt.live_read import read_snapshot


class BrowserScheduleWorker:
    """Implements `ScheduleWorker`. The driver holds the browser session and credentials; callers never see it."""

    def __init__(self, browser: ScheduleBrowser) -> None:
        self._browser = browser

    def read(self, scope: TargetScope, min_revision: str | None = None) -> LiveScheduleSnapshot:
        return read_snapshot(self._browser, scope, min_revision)

    def apply(self, plan: PlanPayload) -> ApplyResult:
        raise NotImplementedError("apply is built in #822 (edits) and #823 (additions)")
