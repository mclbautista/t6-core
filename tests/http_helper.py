"""Shared helper for running fast ephemeral HTTP test servers."""

from __future__ import annotations

from socketserver import BaseServer
import threading

TEST_POLL_INTERVAL = 0.005


def start_test_server(server: BaseServer) -> threading.Thread:
    """Start `server.serve_forever` with a 5 ms poll interval so shutdown is near-instant."""
    thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": TEST_POLL_INTERVAL},
        daemon=True,
    )
    thread.start()
    return thread
