# Instagantt apply: the edits stage

Spec: #696, ticket #822. Code: `t6.integrations.instagantt.apply` (logic), `t6.integrations.instagantt.worker` (`BrowserScheduleWorker.apply`),
`t6.integrations.instagantt.checkpoint` (confirmed outcomes and the writer lock), `t6.integrations.instagantt.aside` (the real driver).
`apply(plan, approval_ref)` takes a `ChangePlan/v1` and returns `ApplyResult/v1`. Only `edits` run here; additions are below (#823). `noops`, `conflicts` and `held` are never executed and get no outcome.

## Per edit

Each edit starts from a fresh full read, so an earlier edit's cascade is seen by the next one.

1. Read the grid (workbook, project, complete coverage) and require `In Sync`.
2. The target and every `downstream_scope` task are in the read.
3. The target already shows the proposed pair: `skipped_already_correct`, zero writes.
4. The target shows `expected_live` and each scope task shows its `expected_live`, else `blocked` `stale_expectation`.
5. Everything that moves with the target (dependents, transitively; the children of a rollup parent) is in `downstream_scope`, else `blocked` `unexpected_cascade`.
6. Choose Start (a draft), check the Due picker belongs to this task, check the saved dates under it did not change, choose Due.
7. Cancel any picker left open, wait for `In Sync`, reload, wait again, read the whole grid.
8. Verify: same task IDs and titles; no task outside the scope moved; both endpoints equal the proposal; scope tasks still dated.

| Status | Meaning |
| --- | --- |
| `verified` | Step 8 passed. Evidence: accepted pair, watched effects (each with `within_scope` and its dates before and after the write), reloaded read, `In Sync`. |
| `skipped_already_correct` | Step 3. |
| `blocked` | Nothing was written (steps 1-5, approval, writer allowlist). |
| `failed` | The write ran and the read-back shows the target still at `expected_live`. |
| `uncertain` | The write may have landed or been disturbed: disconnect, teammate edit under the picker or after the commit, a third value, an unauthorized cascade, a renamed or missing task, not `In Sync`, an unreadable read-back. |
| `not_attempted` | Not tried because the run stopped. |

No blind retry and no rollback: an edit is tried once per run. A disconnect or a sync that does not settle stops the run
(the remaining edits are `not_attempted`). Every other stop ends only that edit; later edits go on if their own
preconditions hold. Only `verified` and `skipped_already_correct` are checkpointed.

## Guards outside the plan

- Approval: `ApprovalCheck.is_valid(approval_ref, plan)` (the #816 contract). Not valid: every edit `blocked` `approval_invalid`, the page is not touched.
- Writer allowlist: the worker writes only to project IDs it was built with (none by default). For #696 that is the QA project `gS7oSXLixstHMZZNmHTv`. Any other project: `blocked` `wrong_project`.
- One writer per project: a `flock` on `<store>/<project_id>.lock`. A second apply raises `WriterBusy` before it touches the page. The lock dies with the process. It is per store directory and per host: use one store directory per worker host, and never run two workers for one project on different hosts or directories.

## Races that cannot be excluded

The page has no revision and no compare-and-set. These cannot be ruled out; each ends `uncertain` or is caught at read-back, never `verified` on trust:

- A teammate edits the target between the last read and our Start selection. Caught only if the saved dates show under the open picker (the driver may not be able to read them; then step 8 decides). If they land on the same pair we proposed, we cannot tell, and the result is `verified` with their value: the end state is what the plan asked for.
- A teammate edit at the moment of the Due selection: our pair wins, theirs is lost. Not detectable.
- A teammate edit after the commit and before the read-back: a third value, so `uncertain`. If it equals our proposal, `verified`.
- A teammate moves a task outside the scope during the sequence: seen as an unexpected cascade, `uncertain`, although we did not cause it.
- The save is accepted by the page but dropped by the server: caught by the reload, `failed`.
- A cascade through a link the grid does not show (a dependency cell the read cannot see) is found only after the write, as an unexpected cascade. It is not undone.
- `In Sync` appears before the complete view renders after a reload: the read-back waits for settled rows and compares whole-grid state, but a label that lies cannot be excluded.
- The simulated teammate in the QA runs is the same browser profile (#812: the Team plan upgrade was declined), so these races are tested on the fake only.

## Checkpoint file

`<store>/<project_id>.jsonl`, one line per confirmed outcome (`ApplyCheckpoint/v1`, see `t6.integrations.instagantt.checkpoint`). Readers skip
kinds they do not know. Before the first page step of each edit an `attempt` line is written (stage, operation ID, run ID, plan ID and digest,
target, `expected_live`, `proposed`, time); #823 reuses it for creations and #824 reconciles from it. If the attempt cannot be
written the edit is `blocked` `checkpoint_failed` and nothing is written to the page. If the confirmed outcome cannot be written after
a verified write the edit is `uncertain` `checkpoint_failed`. Either stops the run; earlier outcomes are kept and `apply` does not raise.
Re-running the same plan then finds the target at the proposed pair and skips it. A torn last line (a crash mid-write) is ignored by
readers and reported by `torn_tail()` / `damaged_lines()`; the next record starts on a fresh line.

## What the live run still needs

Verified live on the QA project (2026-12-01, Aside profile passed with `--profile`; details in `qa-project-dom.md`, "LIVE verified"):
the read selectors, project ID (selected sidebar project; the URL is only `/r/`), workbook, row numbers, dependency and subtask cells,
the row count, the `In Sync` label and the picker's DOM (react-datepicker; the open cell has class `editing` and names the row and
the endpoint). The Instagantt page does not show the signed-in account, so the Aside driver checks none: identity is the configured Aside profile, and the workbook and project ID are checked on the page. `TargetScope.account` stays as a caller label and `wrong_account` stays in the contract, but the Aside driver never produces it.
The first live edit attempt stopped at `uncertain` / `stale_expectation` before any value changed (the Due picker opened, the saved Start
read as the draft); the driver now reports the saved pair under our own draft. Still unverified: the picker after a committed Due,
the sync label in a not-in-sync state, `page.keyboard.press` and `page.reload` in `aside repl`. Each unknown makes the step refuse, never guess.
Smoke test: `tests/test_instagantt_edit_smoke.py`, skipped unless `T6_INSTAGANTT_LIVE_WRITE_SMOKE=1`.

## Additions stage (#823)

Runs in the same writer lock, after the edits, only when every edit is `verified` or `skipped_already_correct` and the run was not stopped. Otherwise each addition is `not_attempted` `gate_not_met` and nothing is created (also after an invalid approval or an unlisted project, where the reason is left empty because the stage was never reached).

One addition at a time, in plan order, each on a fresh read:

1. An `attempt` line for this operation ID with no later `outcome` or `resolution` line: `uncertain` `uncertain_save`, no submit. This is the crash-after-submit and retry-after-timeout rule: a creation is never repeated on a retry, a title or a date alone. Only reconcile (#824) can resolve it.
2. Pre-read (login, workbook, project, complete grid, `In Sync`). The `after_task` placement task must exist (else `blocked` `incomplete_coverage`). No task in the project may have the title, ignoring case and spacing (else `blocked` `expected_absence_failed`). The whole project is checked, not only the placement: this is stricter than the plan's `no_same_title_at_placement` and fails closed.
3. `attempt` line (stage `additions`, `target_task_id` null, `title`, `proposed`) BEFORE the submit. Not writable: `blocked` `checkpoint_failed`, nothing submitted.
4. `ScheduleBrowser.create_task(operation_id, title, start, due, after_task_id)` once. `BrowserUnavailable` (a timeout or disconnect): `uncertain` `disconnected`, no read-back. `WriteNotPossible`: still read back, never resubmitted.
5. `In Sync`, reload, whole-grid read. `verified` only if the old tasks are unchanged (titles, dates, order, links) and exactly one new task ID exists with the planned title, the planned date pair and the planned place. Zero, several or a differently titled new task: `uncertain` `target_not_unique`. Other dates or place: `uncertain` `verification_failed` carrying that `target_id`. A moved old task: `uncertain` `unexpected_cascade`.
6. The verified outcome is checkpointed. The assigned task ID exists only in that `outcome` line and in the `ApplyResult`. If it cannot be written: `uncertain` `checkpoint_failed` (with `target_id`), and a re-run sees an open attempt and creates nothing.

Any outcome that is not `verified` (blocked included) stops the stage; the additions not yet tried are `not_attempted` with no reason. No rollback and no delete exist: a created task that ends `uncertain` stays on the page for reconcile.

A torn or damaged line cannot be tied to an operation (the file does not say which). `unresolved_attempts` does not count it, so the additions stage fails closed instead (#824): any damaged or torn line in the project's file makes every addition `blocked` `checkpoint_failed` before any read or write, and reconcile refuses to resolve (see below). The file is repaired by hand, in this order. There is no automatic way out, by design.

   1. List the damaged lines: `CheckpointStore.damaged_lines(project_id)` (1-based line numbers, a torn tail included) and `torn_tail(project_id)`.
   2. Read each line in the file and decide whether it was an `attempt` or an `outcome` of an operation. A line that cannot be read as either is noise.
   3. For an `attempt` line, look at the Instagantt page: did that edit or creation land? Compare the page with the `proposed` values and, for a creation, with the `title`.
   4. Edit the file: delete a line that was noise or that you re-created, or replace it with a valid line for what you found. Do not leave a damaged line behind.
   5. Run `reconcile` for the project. With the file clean it decides every open attempt from a fresh read.

   A torn tail (the last line has no newline) is always safe to drop. An `attempt` line is written before the first page step, so a cut-off attempt means the page was never touched. A cut-off `outcome` line leaves its earlier `attempt` open, and reconcile decides that attempt from the page.

Placement the driver cannot do (`ScheduleBrowser.supports_placement(after_task_id)` is False; today `after_task` in the Aside driver) is `blocked` `unsupported_placement` BEFORE the attempt line is written, so no open attempt is left behind.

Unverified live (all in `t6.integrations.instagantt.aside`): the create control, the new row's DOM, how a row is placed after another task (not supported: `WriteNotPossible`), and whether a new task can be dated with the same picker steps as an edit (a task with no dates may take both endpoints from one Start selection). Smoke test `tests/test_instagantt_add_smoke.py`, skipped unless `T6_INSTAGANTT_LIVE_ADD_SMOKE=1`; it leaves one `QA Smoke Add ...` task behind because the worker cannot delete.

## Reconcile and replay (#824)

Code: `t6.integrations.instagantt.reconcile` (`reconcile(...)`, `BrowserScheduleWorker.reconcile(scope)`), `CheckpointStore.verified_outcome`, `record_resolution`.

Reconcile decides every open attempt (an `attempt` line with no later `outcome` or `resolution` line) from a fresh read. It reloads the page, reads the whole grid, requires `In Sync`, and never writes to the page. It holds the project's writer lock (`WriterBusy` when an apply is running) and writes only its own decisions to the checkpoint file.

| Result for the attempt | Meaning | Durable record |
| --- | --- | --- |
| `verified` | It landed, with read-back evidence (and `target_id` for an addition). | An ordinary `outcome` line, `run_id` and `plan_digest` of the attempt, `resolved_by` = the reconcile run. Its `approval_ref` field holds the reconcile run ID: nobody approved this write, and the value must not be read as an approval. |
| `not_attempted` (no reason) | It did not land. The page is as before. Safe to re-plan and apply again with a new approval. | A `resolution` line (`not_landed`). It closes the attempt. |
| `uncertain` | Still open. The reason says why. | Nothing. |

Edits: target shows the proposed pair -> `verified`. Still shows `expected_live` -> `not_attempted`. Any other value, or the task is gone -> `uncertain` `verification_failed`.

Additions are never decided by title alone. A candidate is a task on the page now that was not there before the attempt (`known_task_ids` on the attempt line) and that no confirmed outcome already claims. Exactly one candidate with the title, the planned dates and the planned place (end of project: no earlier-known task after it; or right after the placement task) -> `verified` with its `target_id`. No candidate with the title and none with the planned dates -> `not_attempted`. Two or more with the title -> `uncertain` `target_not_unique`. One with the title but other dates or place, or the planned dates under another title -> `uncertain` `verification_failed`. An attempt written before #824 has no `known_task_ids` -> `uncertain` `uncertain_save`.

Nothing is decided, and the result says so, when: the checkpoint file has a torn or damaged line (`checkpoint_damaged`, `damaged_lines`, `torn_tail`; every open attempt `uncertain` `checkpoint_failed`, page untouched); the read is refused or does not settle (`auth_expired`, `wrong_account`, `wrong_project`, `incomplete_coverage`, `not_in_sync`); or the browser is gone (`disconnected`). A decision the store cannot write is `uncertain` `checkpoint_failed`, never reported as decided.

Baseline advance is the caller's decision (#818). The worker only reports. `ReconcileResult.verified(plan_digest=...)` lists what reconcile confirmed; `ApplyResult` and `CheckpointStore.confirmed(project_id, plan_digest)` carry the rest. A partial result is explicit: each outcome has its own status, and the gate keeps additions `not_attempted` `gate_not_met` while an edit is not verified or skipped.

### Replay

Applying a plan again re-reads before each operation and acts only on what is not confirmed.

- Edit already showing the proposed pair: `skipped_already_correct`, zero writes (as in #822).
- Addition with a confirmed outcome line (by this run's apply or by reconcile) for the same operation ID, no attempt after it: verified again, zero creates, only if the checkpointed `target_id` is still on the page with the accepted dates and the planned title, and the plan still asks for those dates. The evidence says `reloaded: false`: the page was read now, nothing was written now. If the task is gone or changed: `blocked` `stale_expectation`, and still nothing is created. A same-title task with no checkpoint is never taken as ours (`expected_absence_failed`).
- An operation reconcile resolved as `not_attempted` is tried normally again, under a fresh approval.
- A revised plan version (new digest, same operation IDs) replays the same way. The checkpoint is matched by operation ID and accepted values, not by digest.

### Residual risks of reconcile

- A `not_attempted` (not landed) decision can be wrong. An edit reads as not landed while the target still shows `expected_live`; if the save landed but the page read lags (not yet showing it), reconcile closes the attempt as not landed. An addition reads as not landed when no new task has the title and none has the planned dates; if the task landed and a teammate renamed it before the read, reconcile closes the attempt, and a later apply creates a second task. The `In Sync` check and the reload narrow the lag; they cannot remove it.
- A reconcile-verified edit checks only the accepted pair of the target. It does not check cascades: reconcile has no before-read of the other tasks, so a dependent that moved too is not compared with the plan's `downstream_scope` and no `watched_effects` are reported.

### Known limit

The page cannot tie a row to an operation ID. If our create silently did nothing (the submit returned and no row appeared), and a teammate then adds exactly one task with the same title, the same dates and the same place, reconcile (and the read-back of a later attempt) reads it as ours and reports `verified` with that task's ID. The checks that narrow this: the task must be new since the attempt, unclaimed by another operation, and unique. They cannot remove it. The cost is a wrong `verified` for a task someone else made; nothing is created or deleted because of it.

### Live

The Aside profile for the QA account was not connected, so reconcile has not run live. The #824 live smoke (force a reload mid-sequence in the QA project `gS7oSXLixstHMZZNmHTv`, then reconcile) is pending and needs the #822 and #823 live smoke tests to pass first.
