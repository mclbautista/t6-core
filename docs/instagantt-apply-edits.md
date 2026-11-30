# Instagantt apply: the edits stage

Spec: #696, ticket #822. Code: `t6.instagantt.apply` (logic), `t6.instagantt.worker` (`BrowserScheduleWorker.apply`),
`t6.instagantt.checkpoint` (confirmed outcomes and the writer lock), `t6.instagantt.aside` (the real driver).
`apply(plan, approval_ref)` takes a `ChangePlan/v1` and returns `ApplyResult/v1`. Only `edits` run. Additions come back
`not_attempted` (#823). `noops`, `conflicts` and `held` are never executed and get no outcome.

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
| `verified` | Step 8 passed. Evidence: accepted pair, watched effects (each with `within_scope`), reloaded read, `In Sync`. |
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

`<store>/<project_id>.jsonl`, one line per confirmed outcome (`ApplyCheckpoint/v1`, see `t6.instagantt.checkpoint`). Readers skip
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

1. An `attempt` line for this operation ID with no later `outcome` line: `uncertain` `uncertain_save`, no submit. This is the crash-after-submit and retry-after-timeout rule: a creation is never repeated on a retry, a title or a date alone. Only reconcile (#824) can resolve it.
2. Pre-read (login, workbook, project, complete grid, `In Sync`). The `after_task` placement task must exist (else `blocked` `incomplete_coverage`). No task in the project may have the title, ignoring case and spacing (else `blocked` `expected_absence_failed`). The whole project is checked, not only the placement: this is stricter than the plan's `no_same_title_at_placement` and fails closed.
3. `attempt` line (stage `additions`, `target_task_id` null, `title`, `proposed`) BEFORE the submit. Not writable: `blocked` `checkpoint_failed`, nothing submitted.
4. `ScheduleBrowser.create_task(operation_id, title, start, due, after_task_id)` once. `BrowserUnavailable` (a timeout or disconnect): `uncertain` `disconnected`, no read-back. `WriteNotPossible`: still read back, never resubmitted.
5. `In Sync`, reload, whole-grid read. `verified` only if the old tasks are unchanged (titles, dates, order, links) and exactly one new task ID exists with the planned title, the planned date pair and the planned place. Zero, several or a differently titled new task: `uncertain` `target_not_unique`. Other dates or place: `uncertain` `verification_failed` carrying that `target_id`. A moved old task: `uncertain` `unexpected_cascade`.
6. The verified outcome is checkpointed. The assigned task ID exists only in that `outcome` line and in the `ApplyResult`. If it cannot be written: `uncertain` `checkpoint_failed` (with `target_id`), and a re-run sees an open attempt and creates nothing.

Any outcome that is not `verified` (blocked included) stops the stage; the additions not yet tried are `not_attempted` with no reason. No rollback and no delete exist: a created task that ends `uncertain` stays on the page for reconcile.

Not covered, by design: a torn or damaged `attempt` line cannot be tied to an operation (the file does not say which). `unresolved_attempts` does not count it; callers that care check `torn_tail` / `damaged_lines`.

Unverified live (all in `t6.instagantt.aside`): the create control, the new row's DOM, how a row is placed after another task (not supported: `WriteNotPossible`), and whether a new task can be dated with the same picker steps as an edit (a task with no dates may take both endpoints from one Start selection). Smoke test `tests/test_instagantt_add_smoke.py`, skipped unless `T6_INSTAGANTT_LIVE_ADD_SMOKE=1`; it leaves one `QA Smoke Add ...` task behind because the worker cannot delete.
