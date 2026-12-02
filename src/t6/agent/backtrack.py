"""The backtrack point: .drp, .drt and .otio into the package's turnover folder before any write."""
from __future__ import annotations

import datetime as dt
import re
from pathlib import Path

from .session import Refused, ResolveBlocked, Session


def _safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("_") or "x"


def write_restore_point(session: Session, turnover: str, verb: str, now: dt.datetime) -> dict[str, str]:
    """Export into `<turnover>/backups/<timestamp>_<verb>/`; the paths as `{drp, drt, otio}`. Raises `Refused` if a file is missing or empty."""
    root = Path(turnover)
    if not root.is_absolute() or not root.is_dir():
        raise Refused("turnover is not an existing absolute folder")
    folder = root / "backups" / f"{now.astimezone(dt.timezone.utc):%Y%m%dT%H%M%SZ}_{_safe(verb)}"
    folder.mkdir(parents=True, exist_ok=True)
    project, timeline = session.project.GetName(), session.main
    paths = {"drp": folder / f"{_safe(project)}.drp", "drt": folder / f"{_safe(session.main_name)}.drt",
             "otio": folder / f"{_safe(session.main_name)}.otio"}
    try:
        results = {"drp": session.manager.ExportProject(project, str(paths["drp"]), True),
                   "drt": timeline.Export(str(paths["drt"]), session.resolve.EXPORT_DRT),
                   "otio": timeline.Export(str(paths["otio"]), session.resolve.EXPORT_OTIO)}
    except ResolveBlocked:
        raise
    except Exception as error:
        raise Refused(f"Backtrack point failed, nothing was written: {error}") from error
    for name, path in paths.items():
        if not results[name] or not path.is_file() or path.stat().st_size == 0:
            raise Refused(f"Backtrack point failed ({name} not written), nothing was written")
    return {name: str(path) for name, path in paths.items()}
