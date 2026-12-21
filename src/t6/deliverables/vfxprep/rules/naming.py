"""Per-shot names: ShotID_Category_Task_Track.

The track name is always appended (studio SOP: PL01 on V1, EL01 on V2). An empty task leaves the
track in the trailing slot, so a name never has a doubled underscore.
"""

from __future__ import annotations

import re

SLUG_LENGTH = 40
UNTAGGED = "Untagged"


def slug(text: str | None, length: int = SLUG_LENGTH) -> str:
    """Letters, digits and hyphens only; runs of anything else become one hyphen; cut at `length`."""
    return re.sub(r"[^A-Za-z0-9]+", "-", text or "").strip("-")[:length].strip("-")


def shot_name(shot_id: str, category: str | None, task: str | None, track: str) -> str:
    """The nested timeline name for one plate. `category` None names the shot Untagged."""
    parts = [shot_id, slug(category) or UNTAGGED]
    if task_slug := slug(task):
        parts.append(task_slug)
    parts.append(slug(track))
    return "_".join(parts)
