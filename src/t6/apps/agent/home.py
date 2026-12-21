"""The agent's folder on the Mac: `config.json`, `status.json` (the last heartbeat) and `pause.json` (spec #856 D21, D22).

Default `~/Library/Application Support/T6/agent`; `T6_AGENT_HOME` names another. Every file is written atomically (a temporary file,
then a rename), so `t6 agent status` never reads half a file.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

HOME_VARIABLE = "T6_AGENT_HOME"
DEFAULT_LIMITS = {"resolve.plan": 300.0, "resolve.apply": 1800.0, "premiere.probe": 600.0,  # D22: plan 5 min, apply 30 min, probe 10 min
                  "resolve.markers": 300.0, "resolve.observe": 300.0}  # reads, like a plan (#870, #381)


def default_home() -> Path:
    return Path(os.environ.get(HOME_VARIABLE) or Path.home() / "Library" / "Application Support" / "T6" / "agent")


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None


@dataclass(frozen=True)
class Config:
    limits: dict[str, float]
    resolve_mcp_port: int | None = None


class AgentHome:
    def __init__(self, root: Path | None = None) -> None:
        self.root = root or default_home()
        self.config_path, self.status_path, self.pause_path = (self.root / name for name in ("config.json", "status.json", "pause.json"))

    def config(self) -> Config:
        """`config.json`: `{"limits": {kind: seconds}, "resolve_mcp_port": port}`, both optional; a missing file is the defaults."""
        data = _read_json(self.config_path)
        data = {} if data is None else data
        if not isinstance(data, dict):
            raise ValueError(f"{self.config_path} is not a JSON object")
        limits = data.get("limits") or {}
        if not isinstance(limits, dict) or any(isinstance(v, bool) or not isinstance(v, (int, float)) or v <= 0 for v in limits.values()):
            raise ValueError(f"{self.config_path}: limits must map job kinds to positive seconds")
        port = data.get("resolve_mcp_port")
        if port is not None and (isinstance(port, bool) or not isinstance(port, int)):
            raise ValueError(f"{self.config_path}: resolve_mcp_port must be a port number")
        return Config({**DEFAULT_LIMITS, **{str(k): float(v) for k, v in limits.items()}}, port)

    def pause(self) -> dict[str, str] | None:
        """The pause flag `{by, at}`, or None. A pause file that cannot be read still pauses."""
        try:
            data = _read_json(self.pause_path)
        except (OSError, ValueError):
            return {"by": "unknown", "at": "unknown"}
        if data is None:
            return None
        if not isinstance(data, dict):
            return {"by": "unknown", "at": "unknown"}
        return {"by": str(data.get("by") or "unknown"), "at": str(data.get("at") or "unknown")}

    def set_pause(self, by: str, now: dt.datetime | None = None) -> dict[str, str]:
        """Pause: no new claims; a running job finishes. Survives restarts; no expiry."""
        pause = {"by": by, "at": (now or dt.datetime.now(dt.timezone.utc)).isoformat(timespec="seconds")}
        write_json(self.pause_path, pause)
        return pause

    def clear_pause(self) -> None:
        self.pause_path.unlink(missing_ok=True)

    def status(self) -> Any:
        try:
            return _read_json(self.status_path)
        except ValueError:
            return None

    def write_status(self, status: dict[str, Any]) -> None:
        write_json(self.status_path, status)
