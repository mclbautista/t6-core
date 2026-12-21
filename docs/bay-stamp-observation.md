# Bay stamp observation (#381)

Status: **accepted** (owner, 2026-12-03, in the decision on #381). Parent: #18. Input to #274. Built in #381.

The bay scanner stays projects-only ([ADR 0008](adr/0008-bay-scanner-boundary.md), decision 7). This is the Resolve-running path that
decision calls for: it reads timeline stamps from a Resolve that is running on a bay. It goes through the T6 agent (spec #856), not
through an Ansible playbook over SSH: ADR 0016 (t6-munki-repo#139) replaces Resolve script runs through Ansible with the agent.

## What it reports

For each bay, one **observation** per project copy it could read, and one explicit result for everything it could not.

Per project copy read:

- the Bay (from the machine serial, ADR 0008 decision 4) and the project copy: the Resolve project name and the project unique
  ID from `Project.GetUniqueId()`. When Resolve has no such call, or answers nothing, the unique ID is null and the copy is
  **matched by name** (`matched_by: name`, otherwise `unique_id`);
- for each timeline: name, Resolve unique ID (a hint only) and the stamp read from the first-frame marker custom data
  (`stamp`, result `stamped`), or the explicit result `no_stamp`. A first-frame marker whose custom data is not a `t6t_` stamp is
  `no_stamp`;
- duplicate stamps are kept as read (two timelines, one stamp), and a renamed timeline keeps its stamp;
- `observed_at`, the Resolve version and the host of the agent that read it.

Per bay, a **coverage** record says what the last try read, and why anything was not read. None of these is ever shown as
`no_stamp`:

| Result | Meaning |
|---|---|
| `observed` | The open project was read; each timeline has a stamp or `no_stamp`. |
| `not_inspected: resolve_not_running` | No Resolve to talk to. Nothing was read. |
| `not_inspected: no_project_open` | Resolve is running with no project open. |
| `not_inspected: scripting_unavailable` | Resolve is running but the scripting API does not answer (free version, scripting set to None, a failed import of `fusionscript`). |
| `not_inspected: other_copies` | Project copies that exist on the bay's disk (the scanner knows them) but were not open, so nobody read them. Added by t6, never by the agent. |
| `failed: scripting_not_ready` | A call that must return a value answered `None` (a Resolve just woken from sleep does). Never an empty result, never `no_stamp`. |
| `failed: <reason>` | A read raised an error, or a scripting call did not answer in time (`resolve_blocked`); the reason is kept. |
| `stale` | The latest observation is older than 3 days (the threshold of ADR 0008 decision 5). It keeps its timelines. |
| `no_observation` | The Bay has no observation of the project. Never "no stamps". |

No absence of evidence is a clean scan. A Bay that was never observed, or whose Mac sent no heartbeat, reads `no_observation`
or `stale`; the old `unreachable` result (an SSH idea) does not exist on the agent route.

**From the heartbeat.** A Mac whose Resolve adapter is not ready never runs the job, so its result comes from its heartbeat
instead. Each heartbeat carries the Mac's serial and, for a Resolve adapter that is not ready, a reason code next to the readable
reason: `resolve_not_running` (the Resolve process is not running), `scripting_unavailable` (the process runs, but scripting does
not answer, is not set to Local or the test call fails) or `no_project_open`. A Bay whose Mac sent an observed heartbeat (within
90 s) with one of these codes reads `not_inspected: <code>`. The heartbeat is tied to the Bay by its serial, through the same
mapping as a report (ADR 0008 decision 4), never by host name; a heartbeat with no serial (an older agent) or a serial that maps to
no Bay changes nothing. A read copy of the project that is not `stale` still wins: its stamps hold for 3 days. The heartbeat
replaces `no_observation`, `stale` and the result of any earlier try, whatever its time, because it says what the Mac is doing now. A paused agent, or
one that has not checked yet, sends no code, and its Bay reads as before.

## Access: only the project that is already open

A Resolve-running path can read a project only through the scripting API, and loading a project makes it the editor's current
project, locks it and closes the one they had open. That disturbs an editor at work. The job therefore:

1. **Reads only the currently open project** (`GetCurrentProject`, then each timeline). It never loads, switches, opens or
   saves a project, and never changes the current database or the current timeline.
2. Treats every other project copy the scanner knows on the bay as `not_inspected: other_copies`. Coverage is partial by design,
   and the read says so. A bay's full set of copies stays the scanner's job (projects-only).
3. Runs only when the agent's Resolve adapter is ready (Resolve is running, a scripting test call succeeds, a project is open).
   This is the opposite of the scanner, which skips when Resolve is open, so the two paths never read the same moment. When the
   adapter is not ready, the heartbeat's reason code gives the Bay its `not_inspected` result (above).

If the owner later wants to read copies that are not open, that is a separate decision with an approved window and a named bay.

## Safety

- The job makes read calls only: `GetVersionString`, `GetProjectManager`, `GetCurrentProject`, `GetName`, `GetUniqueId`,
  `GetTimelineCount`, `GetTimelineByIndex`, `GetMarkers` and `GetMarkerCustomData`. No `AddMarker`, `Update*`, `Delete*`, `Save*`,
  `Load*`, `Import*`, `Export*`, `Archive*` or render call. A test over the fake Resolve answers only those calls and fails on any
  other. (`ArchiveProject` with two arguments crashed Resolve on the 202 Mac Pro; it is never called.)
- It does not start Resolve, does not change scripting preferences, writes no stamp and does no fix. Stamping stays the agent's
  `timeline.stamp` operation behind a person's Confirm (ADR 0002 rule 10 and its amendment).
- The agent runs it as a child process with the read-kind time limit (5 minutes, like `resolve.plan`), and each scripting call is
  under the 120 s call limit. The agent never claims it when Resolve is not ready, so a job waits queued instead of failing, and
  the heartbeat's reason code shows the Bay as `not_inspected` with the reason. If Resolve stops between the readiness test and the
  job, the job reports the matching `not_inspected` result: a connection that answers nothing is `resolve_not_running` when the
  Resolve process is gone and `scripting_unavailable` while it still runs. It never fails silently.
- A `None` from a call that should return a value is `failed: scripting_not_ready`.
- The first-frame stamp is read both ways (`GetMarkers` and `GetMarkerCustomData`, #579 rule 4). If they disagree the job is
  `failed`; a `None` from `GetMarkerCustomData` in a read-only session is not read as "no stamp".

## Delivery: the T6 agent

The kind is **`resolve.observe`**, a read-only job kind on the Resolve adapter of `t6.apps.agent` (spec #856, #860).

1. **Agent side.** The adapter reads the open project (`t6.apps.agent.observe`) and reports `{serial, observed_at, resolve_version,
   result, reason, project, timelines}`. The serial is the Mac's `IOPlatformSerialNumber`. The report goes through
   `/v1/agent/report` with the agent's own `agent:<host>` identity: **no new credential and no new write verb**.
2. **API side.** The report is tied to a Bay through the serial and the Machine to Bays mapping, as a bay scan report is (ADR 0008
   decision 4); a serial that maps to no Bay ends the job refused with rule `no_bay` and stores nothing. t6 keeps the latest
   coverage per Bay and the latest read of each project copy per Bay (migration 84), each with `observed_at`. An older report
   changes nothing.
3. **Queueing.** `resolve.observe` is a read kind (spec #856 D11), so schedules may queue it:
   - on a schedule (every 6 hours; `T6_BAY_STAMP_OBSERVE_SECONDS` changes it, `0` turns it off) for each observed agent host whose
     latest heartbeat shows an open Resolve project and an adapter that runs the kind;
   - on demand by `bay stamps refresh <project>`, on each observed Mac with the Project open. A job already queued or claimed on a
     Mac is reused.
4. **Reading.** `bay stamps <project>` (reader, also a `t6 mcp` tool) lists, per Bay, the project copies read with their
   timelines, the Bay's coverage, the not-ready `heartbeat` that set its result (or null) and `other_copies`. Replies hold project names, so they are masked like `bay scan list`. Both
   verbs are in `t6 commands --json`. The name `bay scan timelines` is not used, because the source is a running Resolve and not
   the scanner.

A claim whose `kinds` leave out `resolve.observe` never returns one.

## Bay prerequisites are readiness results, not code blockers

These are checked at the pilot, bay by bay, with the owner's yes. Until they are met a bay reports a result and never a clean one:

| Prerequisite | Until it is met |
|---|---|
| Resolve Studio with external scripting set to Local | `not_inspected: scripting_unavailable` (the adapter is not ready, so nothing is claimed; the heartbeat's reason code gives the result) |
| The `t6` base Python can import `fusionscript` | `not_inspected: scripting_unavailable` |
| `Project.GetUniqueId()` exists in the bay's Resolve version | the project unique ID is null and the copy is matched by name |
| A Resolve woken from sleep answers `None` for about 10 minutes (#579, 175 Mac mini, Resolve 20.0.0.49) | `failed: scripting_not_ready` |

## Approval

[ADR 0008](adr/0008-bay-scanner-boundary.md) carries an amendment for this path (2026-12-03, owner). Nothing here runs under
munki ADR 0014: the agent is the delivery path, and the job is a read kind.

## Out of scope

- Reading stamps from a closed disk database (not shown to work; revisit only with an approved stamped control).
- Writing, fixing or re-stamping (the agent's `timeline.stamp`, #863, behind a person's Confirm).
- Loading other projects on a bay.
- Comparing stamps across Bays or finding timeline conflicts: `timeline conflicts <project>` (#274, `t6.bays.timeline_conflicts`) reads these observations and the bay scan reports, reports duplicates and observed `no_stamp` timelines with honest coverage, and never fixes anything.

## Acceptance criteria (from #381), and where they land

- Stamped, unstamped and duplicate-stamp timelines are reported with their Bay and project copy intact: `tests/test_bay_stamps.py`,
  `tests/test_agent_observe.py` (the fake Resolve).
- A stamp round-trips unchanged through the report and storage, and a renamed timeline keeps its stamp: `tests/test_bay_stamps.py`.
- `not_inspected` (each reason), `failed`, `failed: scripting_not_ready` and `stale` are distinct from `no_stamp`; a Bay with no
  observation reads `no_observation`: `tests/test_bay_stamps.py`.
- The fake-Resolve test fails on any write, load, switch, save, import, export, archive or render call: `tests/test_agent_observe.py`.
- A claim with `kinds` that leave out `resolve.observe` never returns one: `tests/test_bay_stamps.py`.
- `bay stamps` and `bay stamps refresh` are in `t6 commands --json`: `tests/test_bay_stamps.py`.
