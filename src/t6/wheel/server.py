"""The helper's Unix socket (spec #889 W4): newline-delimited JSON, one request and one answer per line, only the owner can connect.

The socket sits in `~/Library/Application Support/T6/wheel/` (`T6_WHEEL_HOME` names another), mode 600 inside a folder of mode 700.
A bad line gets a `bad_request` answer and the helper keeps serving. One log line per command goes to `~/Library/Logs/T6/wheel.log`
(`T6_WHEEL_LOG` names another).
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import os
import socket
import socketserver
import threading
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from .commands import UndoRecord, answer, run_command
from .layout import DEFAULT_FILE, PERSONAL_FILE, layout_answer

HOME_VARIABLE, LOG_VARIABLE = "T6_WHEEL_HOME", "T6_WHEEL_LOG"
SOCKET_NAME = "wheel.sock"
READ_TIMEOUT = 5.0  # seconds a client may take to send its line


def default_home() -> Path:
    return Path(os.environ.get(HOME_VARIABLE) or Path.home() / "Library" / "Application Support" / "T6" / "wheel")


def default_log() -> Path:
    return Path(os.environ.get(LOG_VARIABLE) or Path.home() / "Library" / "Logs" / "T6" / "wheel.log")


def _logger(path: Path) -> logging.Logger:
    path.parent.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger(f"t6.wheel.{path}")
    if not logger.handlers:
        handler = logging.FileHandler(path, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(message)s"))
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        logger.propagate = False
    return logger


class Helper(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True

    def __init__(self, home: Path, log: Path, connect: Callable[[], Any], running: Callable[[], bool], limit: float,
                 layout_files: Sequence[Path] = (PERSONAL_FILE, DEFAULT_FILE)) -> None:
        home.mkdir(parents=True, exist_ok=True)
        home.chmod(0o700)
        self.path = home / SOCKET_NAME
        self.path.unlink(missing_ok=True)
        self.connect, self.running, self.limit, self.log = connect, running, limit, _logger(log)
        self.undo = UndoRecord()  # in memory only: a helper restart clears it
        self.layout_files = layout_files
        self.command_lock = threading.Lock()  # one scripting connection at a time from this helper
        old = os.umask(0o177)  # the socket file is created mode 600
        try:
            super().__init__(str(self.path), _Handler)
        finally:
            os.umask(old)
        self.path.chmod(0o600)

    def answer_line(self, line: bytes) -> dict[str, Any]:
        try:
            request = json.loads(line)
        except ValueError:
            request = None
        if isinstance(request, dict) and request.get("action") == "layout.get":  # a file read: no Resolve connection, no lock
            result = layout_answer(self.layout_files)
            self.log.info("%s layout.get result=%s", dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), result["error"] or "ok")
            return result
        with self.command_lock:
            result = run_command(request, self.connect, self.running, self.limit, self.undo) if request is not None else answer(None, error="bad_request")
        self.log.info("%s %s mode=%s applied=%d skipped=%d result=%s", dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
                      result["action"], request.get("mode") if isinstance(request, dict) else None, result["applied"], result["skipped"],
                      result["error"] or "ok")
        return result

    def server_close(self) -> None:
        super().server_close()
        self.path.unlink(missing_ok=True)


class _Handler(socketserver.StreamRequestHandler):
    server: Helper

    def handle(self) -> None:
        self.request.settimeout(READ_TIMEOUT)
        try:
            for line in self.rfile:
                if line.strip():
                    self.wfile.write(json.dumps(self.server.answer_line(line)).encode() + b"\n")
                    self.wfile.flush()
        except (socket.timeout, ConnectionError):
            pass
