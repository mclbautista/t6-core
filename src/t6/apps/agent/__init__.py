"""The T6 agent (spec #856, #860): the one T6 process on a studio Mac.

`t6 agent run` claims this Mac's jobs of the ready kinds from the t6 API, runs each in a child process through its app's adapter,
and sends the heartbeat. Modules: `agent` (the loop), `adapter` (the contract), `resolve_adapter`, `child` (child processes and time
limits), `home` (config, pause and status files), `jobs` (the Resolve plan and apply handlers), `operations`, `session`, `state`,
`backtrack`, `premiere_probe` (the `premiere.probe` handler, for the Premiere adapter #866) and `fake_resolve` (for tests).
"""
