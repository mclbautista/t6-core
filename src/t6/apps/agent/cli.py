"""`t6 agent run | pause | resume | status`: local commands on the Mac (spec #856). They call no API verb; only `run`'s loop talks to
the API, as `agent:<host>` (`T6_API_URL`, `T6_API_SECRET`). Each prints one JSON document."""
from __future__ import annotations

import argparse
import getpass
import json
from typing import Any

from .home import AgentHome


def _print(data: Any) -> int:
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0


def run(args: argparse.Namespace) -> int:
    from t6.client import Client

    from .agent import Agent
    from .observe import machine_serial
    from .resolve_adapter import ResolveAdapter

    home = AgentHome()
    Agent(Client(), [ResolveAdapter.installed(home.config().resolve_mcp_port)], home, serial=machine_serial).run_forever()
    return 0


def pause(args: argparse.Namespace) -> int:
    return _print({"pause": AgentHome().set_pause(args.by or getpass.getuser())})


def resume(args: argparse.Namespace) -> int:
    AgentHome().clear_pause()
    return _print({"pause": None})


def status(args: argparse.Namespace) -> int:
    """The last heartbeat as written to `status.json` (null before the first one) and the pause flag as it is now."""
    home = AgentHome()
    return _print({"home": str(home.root), "pause": home.pause(), "status": home.status()})


def add_parsers(commands: Any) -> None:
    """Add the local commands under `t6 agent`, next to any `agent` verbs already registered."""
    agent = commands.choices.get("agent") or commands.add_parser("agent", help="The T6 agent on this Mac, and agent verbs")
    verbs = next((a for a in agent._actions if isinstance(a, argparse._SubParsersAction)), None) \
        or agent.add_subparsers(dest="agent_verb", required=True)
    verbs.add_parser("run", help="Run the agent on this Mac: claim this Mac's ready jobs, run each in a child process, send the heartbeat",
                     description="Reads T6_API_URL and T6_API_SECRET (the agent:<host> secret), and config.json in the agent folder "
                     "(T6_AGENT_HOME, default ~/Library/Application Support/T6/agent).").set_defaults(local_command=run)
    paused = verbs.add_parser("pause", help="Stop new claims on this Mac; a running job finishes. Survives restarts")
    paused.add_argument("--by", help="who paused (default: this account)")
    paused.set_defaults(local_command=pause)
    verbs.add_parser("resume", help="Clear the pause on this Mac").set_defaults(local_command=resume)
    verbs.add_parser("status", help="Print this Mac's last heartbeat (status.json) and the pause flag").set_defaults(local_command=status)
