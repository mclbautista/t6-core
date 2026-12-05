"""One wheel command on Resolve (spec #889 W1, W7, W8): connect, find the target clips, set, close.

`run_command` never raises: every outcome is an answer `{"ok", "action", "applied", "skipped", "error"}`. The error codes are
`resolve_not_running`, `scripting_unavailable`, `resolve_too_old`, `no_timeline`, `no_clip`, `resolve_busy`, `bad_request`.
Each command opens its own `scriptapp` connection (the agent connects per job too, so the two rarely collide), every call
runs under `limit` seconds (`t6.agent.timed`), and a Resolve that does not answer in time is busy: the command retries once.
"""
from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

from t6.agent.session import ResolveBlocked
from t6.agent.timed import timed_connect

MIN_VERSION = (21, 0, 4)
# TimelineItem CompositeMode values. Normal is 0; Difference is 3 in Resolve's composite mode order (Normal, Add, Subtract, Diff).
# Not yet measured on Bay 2: check it on the live timeline (W12).
COMPOSITE_MODES = {"normal": 0, "difference": 3}
LIMIT = 10.0  # seconds for one scripting call


def answer(action: Any, *, applied: int = 0, skipped: int = 0, error: str | None = None) -> dict[str, Any]:
    return {"ok": error is None, "action": action, "applied": applied, "skipped": skipped, "error": error}


class _Refused(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _version(text: Any) -> tuple[int, ...]:
    return tuple(int(n) for n in re.findall(r"\d+", str(text))[:3])


def _is_video(item: Any) -> bool:
    kind = item.GetTrackTypeAndIndex()
    return bool(kind) and kind[0] == "video"


def _set_composite(resolve: Any, value: int) -> tuple[int, int]:
    """(applied, skipped) on the target clips: the selected video clips, else the top video clip under the playhead."""
    project = resolve.GetProjectManager().GetCurrentProject()
    timeline = project.GetCurrentTimeline() if project is not None else None
    if timeline is None:
        raise _Refused("no_timeline")
    selected = timeline.GetSelectedClips() or []
    targets = [i for i in selected if _is_video(i)]
    skipped = len(selected) - len(targets)
    if not targets:
        under_playhead = timeline.GetCurrentVideoItem()
        if under_playhead is None:
            raise _Refused("no_clip")
        targets = [under_playhead]
    applied = sum(1 for item in targets if item.SetProperty("CompositeMode", value))
    return applied, skipped + len(targets) - applied


def _attempt(request: dict[str, Any], connect: Callable[[], Any], running: Callable[[], bool], limit: float) -> dict[str, Any]:
    action = request["action"]
    try:
        resolve = timed_connect(connect, limit)
    except ResolveBlocked:
        raise
    except Exception:  # the scripting module cannot be imported or loaded
        return answer(action, error="scripting_unavailable")
    if resolve is None:
        return answer(action, error="scripting_unavailable" if running() else "resolve_not_running")
    try:
        if _version(resolve.GetVersionString()) < MIN_VERSION:
            return answer(action, error="resolve_too_old")
        applied, skipped = _set_composite(resolve, COMPOSITE_MODES[request["mode"]])
    except _Refused as refused:
        return answer(action, error=refused.code)
    except ResolveBlocked:
        raise
    except Exception:
        return answer(action, error="scripting_unavailable")
    return answer(action, applied=applied, skipped=skipped)


def run_command(request: Any, connect: Callable[[], Any], running: Callable[[], bool], limit: float = LIMIT) -> dict[str, Any]:
    """Answer one request. `connect` makes one `scriptapp` connection (None: no answer); `running` says whether the Resolve process runs."""
    if not isinstance(request, dict) or request.get("action") != "composite.set" or request.get("mode") not in COMPOSITE_MODES:
        return answer(request.get("action") if isinstance(request, dict) else None, error="bad_request")
    try:
        return _attempt(request, connect, running, limit)
    except ResolveBlocked:
        pass
    try:  # Resolve is busy with another scripting client: one more try
        return _attempt(request, connect, running, limit)
    except ResolveBlocked:
        return answer(request["action"], error="resolve_busy")
