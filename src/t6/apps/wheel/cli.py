"""`t6 wheel serve`: the wheel helper in the logged-in session (spec #889). It reads no API and holds no credential."""
from __future__ import annotations

import argparse
from typing import Any

from .commands import LIMIT


def serve(args: argparse.Namespace) -> int:
    from t6.apps.agent.observe import resolve_running
    from t6.apps.agent.resolve_adapter import scriptapp

    from .server import Helper, default_home, default_log

    with Helper(default_home(), default_log(), scriptapp, resolve_running, LIMIT) as helper:
        try:
            helper.serve_forever()
        except KeyboardInterrupt:
            pass
    return 0


def add_parsers(commands: Any) -> None:
    wheel = commands.add_parser("wheel", help="The wheel menu helper for Resolve hand work")
    verbs = wheel.add_subparsers(dest="wheel_command", required=True)
    verbs.add_parser("serve", help="Serve wheel commands on a Unix socket under ~/Library/Application Support/T6/wheel/ (T6_WHEEL_HOME)"
                     ).set_defaults(local_command=serve)
