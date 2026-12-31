# Changelog

All notable changes to this project are documented here, following [Keep a Changelog](https://keepachangelog.com/en/1.1.0/). Versions follow [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added

- CRM web app: `GET /crm` on the API's public listener, where a Person on the `pipeline` access list signs in with Google and stays signed in for 14 days, and signs out. It shows only who is signed in; the CRM data comes with #1019. New settings `T6_CRM_PAGE_URL`, `T6_GOOGLE_SIGNIN_CLIENT_ID` and `T6_GOOGLE_SIGNIN_CLIENT_SECRET`; without them the page says "Sign-in is not set up." `/crm` is refused in the edge routes file. Migration 100 (#1018, spec #978).
- `person set-google` (owner only) sets, changes and removes the Google address a Person will sign in to the CRM web app with; `person get` shows it to `admin` as `google_email`. Nobody can sign in yet. Migration 99 (#1017, spec #978).
- CRM: after **Quote sent**, the card asks for the quote's link, a note, or both, keeps them on that entry, and shows what was saved with **Undo** (#1004, spec #977). Off until `T6_CRM_CARDS=1`.
- `t6 admin bills import PATH` loads the bills of Projects that already started from a CSV file: a preview that writes nothing, or `--apply`. A refused row (unknown Project, bad or missing date, unknown state, a Project that already has bills) stops the whole write. It works with `T6_CRM_CARDS` off. Migration 98 (#993, spec #977).
- `t6 admin privacy-registry --denylist-from FILE` prints the names of an existing `privacy_registry.json` as a plain denylist for `scripts/public_repo_safety.py`, one per line, with no Notion call and no token (#1015).
- CRM bills appear by themselves: a move to Onboarding or In-Progress, in Telegram or Notion, adds the down payment (due that day), picture lock and final delivery bills once; the Notion `Stage` (read by option ID) makes the last two due. Undo of a move removes the ones nobody touched. Only while bills are on (#991, spec #977). Migration 96.
- CRM bills: `/bills` shows how many bills are to send and not paid, goes through them, and shows one Project's bills; **Sent**, **Paid**, **Remind me next week**, **Remove**, **Add a bill** and **Undo**. New verbs `bill list`, `bill add`, `bill update`, `bill remove` and `bill undo`, for holders of `pipeline`. New setting `T6_CRM_BILL_PAYMENT_DAYS` (no default; without it bills are off). While bills are on, `crm log`, `crm update` and the Sheet's Import make no new billing reminder (#990, spec #977). Off until `T6_CRM_CARDS=1`. Migration 95.
- CRM: Sixto asks for missing facts, one question at a time on one card: Lead Owner, Lead Type and Project Type of a new Lead; Eps of a series at Proposal Made; Playdate and session limits at Onboarding; Lost Reason when lost. Each answer is saved to Notion and has Undo, and undoing the move closes the card. New verb `lead capture` (`staff`, `alone` for an AI agent); `lead undo` takes it back. The main worker needs `T6_CRM_DEFAULT_OWNER_PERSON_ID` and the Notion projects and contacts data sources (#985, spec #977). Off until `T6_CRM_CARDS=1`. Migration 102.
- CRM: on Mondays each person with quiet Leads gets one message naming at most five, with one button, **Quiet Leads**, that opens a review card: log a contact, **Ask in 2 weeks** or **6 weeks**, move to the next stage, **Next** and **Undo last**. New verb `lead defer` (`staff`, `alone` for an AI agent). With `T6_CRM_CARDS=1` it replaces the daily DM, including its quote and billing reminders until their own tickets; unset, nothing changes (#987, spec #977). Migration 101.
- CRM: a Lead's card moves it in one tap (the next stage first; **More** for every other stage, In-Progress and Lost), with **Undo**. New verb `lead move` (`staff`, `tap` for an AI agent). A move to In-Progress starts the Project: a TVC gets In-Progress TVC. The Notion Status is written by option ID by the main worker, and a Status changed in Notion meanwhile is kept (#982, spec #977). Off until `T6_CRM_CARDS=1`. Migration 94.
- CRM: `/leads night` and `/log night` find an open Lead by part of its name; `/log`, and the **Log contact** button on a Lead's card, log a call, message, meeting or quote for today in one tap, with a typed note and **Undo**. New verb `lead undo` and the Undo record behind it. Typed answers come in on `POST /tap` as `reply` items; the gateway needs `crm_commands: true` (#981, spec #977). Off until `T6_CRM_CARDS=1`. Migration 93.
- CRM cards: in a direct message with Sixto, `/leads` shows the open Leads by stage, five at a time, the quietest first, and one Lead's facts; it only reads (#980, spec #977). Off by default: `T6_CRM_CARDS=1` turns it on and `T6_CRM_LIVE_ROLES` (empty by default) names the roles that have left the trial. The API now reads `T6_CRM_DM_TRIAL_PERSON_ID` too. Cards are sent by the main worker's `crm.deliver` job. The gateway must carry the command before it can be used. Migration 92.
- `/snooze` in a direct message with Sixto pauses the person's CRM reminders for 1 week, 2 weeks or 30 days, shows the end date while paused, and turns them back on (#983, spec #977). It uses `crm snooze` and `crm unsnooze`, is for the owner, Lead Owners, Post Producers and Accountants, and follows `T6_CRM_CARDS` and the trial settings. The gateway must carry the command before it can be used.
- `vfxprep mark`, `nest`, `rename` and `undo` refuse a turnover folder from an AI agent (`ai_agent_file_path`); the API uses the folder of the Package's last `vfxprep read` (`undo`: of the apply job it reverses) (spec #873).
- More AI agent review fixes (spec #873). `frameio project link` can be confirmed at the tap (its new `media_id` no longer counts as a change). `vfxprep read` refuses an AI agent's turnover folder and file names (`ai_agent_file_path`); it stays in the group `alone` but is not offered as a tool, because an agent cannot send a turnover folder. ADR 0003 has a row for the AI agent secrets.
- AI agent review fixes (spec #873). An AI agent's `drive reload` with `workbook` or `tracker` is refused (`ai_agent_file_path`), as for `drive mapping propose`. A change whose Approval is decided no longer expires: its result and record are kept when the chat link is written or the worker applies the Start, without the agent reading it. Rows written for an agent's change by the worker (Project Start), the Mac agents and the transcribe worker name the agent. Migration 91.
- An AI agent sends a file's text instead of its path (#959, spec #873): the `t6 mcp` tools take `file_contents` (`csv` for `transcript speakers`), at most 100000 bytes; a path, data-source settings and longer text are refused. `package prepare` is now a write tool, and `package prepare` and `vfxprep prepare` use the API's own `package_specs` and `show_profiles` sources when `--data-sources` is left out.
- The confirm card covers changed data, commands without a Preview and Approvals (#958, spec #873). A plan that changed since the card is shown and asked about again; `tap` verbs with no Preview run only after the tap; `project start`, `project link-chat` and `project unlink-chat` use only their Approval card. `ai_agent_tap` is no longer returned.
- The Person confirms an AI agent's change with a tap on Telegram (#957, spec #873). For a `tap` verb with a Preview, `change confirm` saves nothing and sends the Person a card with the agent, command and plan; **Confirm** saves it once, **Decline** nothing, and the card expires after 24 hours. `t6 mcp` now lists these write tools. Migration 89.
- An AI agent makes a one-step change that is safe to retry (#956, spec #873). `t6 mcp` also lists the `alone` verbs that have no Preview; they save at once and answer an idempotency key, also when the API gave no answer. The same call with that key returns the first result and writes once; the key with another call is refused. The rule `ai_agent_write` is gone. `jo format` is one of them and takes the file's text (#959). `meeting-notes append` with a key is not repeated after a failed write to Notion (`unconfirmed`). Migration 90.
- An AI agent with real names previews and confirms everyday changes (#955, spec #873). `t6 mcp` lists write tools for the `alone` verbs that have a Preview, plus `change__confirm` and `change__get`; the write answers a change ID and "Not saved yet", and `change confirm` saves it once. New verbs `change confirm` and `change get`. Audit and Activity entries show the agent; each finished write is recorded. Other groups are refused with `ai_agent_tap`, `ai_agent_never` or `ai_agent_not_offered`. Migration 88.
- Every write verb declares its AI agent group (#954): `alone`, `tap`, `never` or `not_offered`, shown as `ai_group` in `t6 commands --json` and the API's command catalogue. The rule for choosing one is in ADR 0005.
- AI agent secrets (#953, spec #873): `T6_API_AI_AGENT_SECRETS` maps a secret to a Person, an agent name and a real-names switch (off when left out). The agent reads as that Person, masked unless the switch is on and the Person may read real names; a masked agent's writes are refused (`ai_agent_masked`). The request log and `agent usage` show the agent beside the Person. Migration 87.

### Changed

- CRM Sheet: one **Sync** button replaces Import and Refresh (#1011, spec #977). `POST /webhook/sheets/crm` takes the action `sync`; `import` and `refresh` still work for the script that is live until it is replaced. "Press Import" texts now say "Press the CRM button again". Migration 97.
- Written down: an AI agent may send a NAS folder path as the `ref` of `media link`, and only there (ADR 0005, amendment of 2026-12-24, #974). No change in behaviour.
- CRM: `crm update` and the CRM Sheet Import no longer refuse an outdated edit unless somebody else changed the same field (#1010, spec #977). The refusal names the field, as in `Changed since your last refresh: Note.`, and a Sheet row that went in on top of other changes shows every field of the current version. `crm done`, `crm cancel`, the DM buttons and `lead undo` are unchanged.
- `concern observe` accepts up to 1500 `unavailable` pairs, up from 100 (#961): the three sources for up to 500 Projects, so a run that could not read them is no longer refused. Each Project is looked up once per call.

### Fixed

- CRM cards (#1002): a typed note from a Person who lost access to the commands is now refused and not stored; a choice that is not a button of the card's current view is refused; a command with no key no longer closes an open question; and a typed name repeated from another chat is refused.
- `vfxprep read` was refused for everyone, the owner included (`needs person`, #973): no caller can hold the role it asked for. Its role is now `staff`, as for the other vfxprep writes; the owner or a live `vfxprep_write` grant on the Package is still required.

## [0.8.4] - 2026-12-24

### Added

- `"hide_projects": true` on an `llm` provider hides every registered Project name and code from it (#968): also the Projects a call lists in `allow_projects`, with their initials, the telling words of every Project name, and Project names that are ordinary words. The reply gets the names back.

### Fixed

- `strict` masking no longer takes a lowercase Filipino grammar word such as `ang` for a person whose name holds it (#965). A reply that used the word was refused as a leak. The capitalised form and the full name are still hidden, and so are Projects and codes named with such a word. A reply may also start a sentence with one of them (`Ang offline ay locked`); only `nina` stays a name there.

## [0.8.3] - 2026-12-24

### Added

- `llm` providers can use Anthropic's own Messages API with `"api": "anthropic"` and an optional `effort` (#960). No temperature is sent to it; a refusal or a cut-off answer is a provider failure. Images and tools are not supported on it.
- `only_tasks` on an `llm` provider names the only tasks that may use it (#960). A provider without zero retention can so be kept to the task it was approved for.

## [0.8.2] - 2026-12-24

### Fixed

- `llm run` no longer refuses the leave-parsing task of t6-notion-reports before the model call (#933). `leave` and `holiday` are now ordinary words, so a Project or code with that name stays readable in the input and in the reply's `kind`. People's names in the leave lines are still masked.

### Added

- `drive approve undo` (`Client.drive_approve_undo`, needs `drives`): takes back one `drive`, `new` or `not_a_drive` Approval at once (#829). The Item returns to the Inbox with its Guesses, Movements get an appended correction, custody and office location go back, a Drive that `new` created is removed (audit `drive_remove`), the Short name and Reference photo go back, and `drive matches` leaves the Approval out. Refused once anything newer is recorded on a Drive it touched, after `drive capture undo`, and for Approvals made before this. The Telegram Item message shows an Undo button after an Approval. `drive approve` takes an `idempotency_key`, so a retry writes nothing. Migration 86.
- `list sync` and `list resync` take `host`, the Mac to read a list's Timeline on (#876), so the `needs_person` answer with several Macs can be answered. A Mac that cannot read is refused with the reason. `/tlsync` and `/sync` ask "Which Mac?" with buttons. `list resync` (`/sync`) with a Timeline attached and several Macs now asks first instead of only editing the copies. `t6.client` takes `ListSyncInput` for both.
- `.t6-consumer-allowlist.json` accepts the rule `t6-import` for a file under the app's top-level `tests/` directory, and any entry for a file there may have `"expires": "never"` (#941). ADR 0002 records this exception for the test files of repos the owner has approved, so far t6-drives only. App code has no exception.
- `agent usage` takes `include_outcomes` (#910): the result then also has `by_outcome`, the weekly counts split by outcome (`done`, `preview`, `refused:<rule>`, `error:<status>`). Without it the result is unchanged; `t6.client.agent_usage` has the same argument; a client sends it only when true, so calls without it still work against an API that does not have it yet. The stewardship service `hermes` is documented to hold `agent_usage` (`{"hermes":["agent_usage"]}` in `T6_API_SERVICE_PERMISSIONS`), never `admin` or `fleet`.
- The shared referee runs on every PR of this repository (#914), from `.github/workflows/referee-caller.yml` pinned to the commit the trial repo uses.
- `vfxprep plan` queues the read of a Resolve project that a vfxprep write needs, and `vfxprep job` says whether a plan or apply job is queued, running, done, failed or refused, why, and how many things an apply changed (#936). `t6.client` has `vfxprep_plan` and `vfxprep_job`.
- `person master-brief`: turns the Master brief on or off for a Person who already exists (#932), with preview and confirm and an audit row. Before, only `person add` could set it. Operators only; an inactive Person can't be turned on. `t6.client` has `person_master_brief`.

## [0.8.1] - 2026-12-23

### Added

- `T6_CRM_DM_TRIAL_PERSON_ID`: a trial run of the daily CRM DM (#925). While it is set, that Person gets every item, each with who it is for, and nobody else gets a DM.

### Fixed

- A daily CRM DM longer than Telegram's 4,096 characters goes out as several messages. The gateway refused it before, so that person got none.

## [0.8.0] - 2026-12-23

The CRM log release (spec #925).

### Added

- CRM log in the t6 database (#925): every contact, quote, bill and reminder is a log entry with append-only versions (migration 85). New verbs `crm log`, `crm update`, `crm done`, `crm cancel`, `crm entries` and `crm pipeline`, with Client methods; `crm entries` and `crm pipeline` are MCP read tools. An outdated `crm update`, `crm done`, `crm cancel` or DM button is refused with "Changed since your last refresh" (`crm done` takes the revision). Every CRM write needs an idempotency key, which `t6.client` sends by itself.
- Billing entries of the CRM log show only to a Person with the `pipeline` permission (#925), in `crm entries`, `crm update`, `crm done`, `crm cancel`, `project activity`, `project crm-links` and `project links`; a `project links` lookup by chat never shows them. The two link reads showed billing links to every operator before. The daily CRM DM still sends billing reminders to its roles.
- Notes of the CRM log show only to a Person with the `pipeline` permission (#925), because they can hold client names. Everyone else gets `note: null` from the `crm` verbs, with `note_hidden: true` where there is a note; a writer still gets back a note they sent. The daily CRM DM and the `Log` tab are unchanged.
- Import and Refresh buttons for the CRM Sheet's Log tab (`apps-script/crm-sheet/`), through the signed route `/webhook/sheets/crm` and job `sheets.crm_log`. Needs the route and `T6_CRM_SHEET_SUBMIT_SECRET` on the edge.
- Staff pipeline page `GET /panel/pipeline`, view only, for Persons with the new `pipeline` permission.
- Done and Undo buttons on the reminders of the 10:00 CRM DM.

### Changed

- Last contact, the CRM DM's reminders, the links card and `project crm-links` read the t6 database, no longer the `Log` tab. Press Import once after deploying, to record the rows already there. `project crm-links` no longer refuses with `config` or `crm_sheet`, and `links_unavailable` on the links card is always `false`.

## [0.7.1] - 2026-12-22

### Changed

- `drive catalog-snapshot` checks every manifest entry (relative forward-slash path with no `..` segment, kind `file` or `dir`, a size for a file, no path listed twice) before it looks for the Drive. A bad manifest is refused as invalid input (rule `input`) whether or not a Drive matches; before, a bad manifest with no matching Drive was refused as "Drive not found". A valid manifest behaves as before.
- `DRIVE_ROLES` and `DriveRole` are a documented public part of `t6.verbs` for consumer apps (see the consumer contract in the README).

## [0.7.0] - 2026-12-21

The src/t6 reorganization release (spec #899). Breaking for every repo that imports old `t6` module paths or runs `python -m t6.<module>`.

### Changed

- Breaking: spec #899 moves every module of `src/t6` under a business concept (#900 to #909, #911), and the old module paths no longer exist. Import from the new paths, or reach t6-core through `t6.client`, `t6.verbs` or a `t6 ...` command. The main moves: `t6.notion`, `t6.llm`, `t6.frameio`, `t6.google`, `t6.instagantt`, `t6.resolve` and `t6.transcribe` are now under `t6.integrations`; `t6.registry` is `t6.projects.registry`; `t6.crm` is `t6.studios`; `t6.planner` is `t6.cameras`; the bay, concern, deliverable, list, Drive, person and job order modules moved into `t6.bays`, `t6.concerns`, `t6.deliverables`, `t6.drives`, `t6.persons` and `t6.job_orders`; `t6.cli`, `t6.mcp`, `t6.server`, `t6.worker`, `t6.agent` and `t6.wheel` are now under `t6.apps`.
- Breaking: `python -m t6.<module>` no longer works for the programs that moved. Use `t6 server run`, `t6 worker run`, `t6 bay scan script` and `t6 admin registry migrate PATH` instead.
- `t6 admin consumer-check` flags `python -m t6.<module>` in code and configuration files (rule `t6-module`), and checks the Notion and LLM adapters at both their old and new module paths (#900).
- `t6 admin registry migrate PATH` opens the Project registry database at PATH and applies its schema; it does not need the notion extra (#900).
- Logger names follow module names, so they changed with the moves (for example `t6.server.app` is now `t6.apps.server.app`). Explicit log prefixes are unchanged.

## [0.6.32] - 2026-12-07

### Changed

- Frame.io review completion messages now use a shorter format: the last comment time, an optional Frame.io file version, the share URL, and an alternate Frame.io link (#897). This changes new messages only; messages already sent keep their existing format.

## [0.6.31] - 2026-12-06

The wheel helper release (spec #889: #890 to #893). Install `t6[wheel]` on a Mac that runs the wheel helper.

### Added

- `t6 wheel serve`, the wheel helper for Resolve hand work (#891, #892, #893). It listens on a socket under `~/Library/Application Support/T6/wheel/` and answers `composite.set` (Normal or Difference on the selected video clips, or the top video clip under the playhead), `undo.last` and `layout.get`. The layout comes from `~/.config/t6-wheel/wheel.yaml`, then `/Library/Application Support/T6/wheel/wheel.yaml`; a default layout ships in the package. The Difference composite mode value is not yet measured on a live Resolve.
- A `wheel` extra that carries PyYAML, which `t6 wheel serve` needs (#893).
- ADR 0002 rule 10: hand-work tools may write to Resolve through the scripting API, and `CONTEXT.md` gains the wheel terms (#890).

### Fixed

- Technical prompt and schema tokens are treated as ordinary words by the privacy filter (#888).

## [0.6.30] - 2026-12-04

### Added

- Allow an OpenRouter provider to disable reasoning with `reasoning: false` (#884, #885). The default is unchanged; configuration is a separate deployment step.

### Fixed

- `bay stamps <project>` now names why a Mac's Resolve could not be read (#381, follow-up to #879). The agent only claims `resolve.observe` when its Resolve adapter is ready, so a Bay whose Resolve was closed read `no_observation` or `stale`. The agent heartbeat now carries the Mac's `serial` and, per adapter, a `reason_code` next to the readable `reason`: the Resolve adapter checks the Resolve process (`pgrep -x Resolve`) and reports `resolve_not_running`, `scripting_unavailable` or `no_project_open`. A Bay whose Mac's observed heartbeat (within 90 s) has one of these codes reads `not_inspected: <code>`, with the `heartbeat` that set it; the heartbeat is tied to the Bay by serial (`bay_for_serial`, ADR 0008 decision 4), with the Bays rows read once per reply and only when a heartbeat needs it. A read copy that is not stale still wins; otherwise the heartbeat replaces `no_observation`, `stale` and any earlier try's result, whatever its time, because it says what the Mac is doing now. Both new heartbeat keys are optional, so an older agent's heartbeat is still accepted and changes nothing. **Deploy order:** update the API before the agents; an API at 0.6.29 or older refuses a heartbeat with the new keys. In the `resolve.observe` job, a connection that answers nothing while the Resolve process runs is now `scripting_unavailable`, not `resolve_not_running`.

## [0.6.29] - 2026-12-03

The T6 agent release (spec #856: #858 to #863 and #872), with bay stamps (#381) on top. `t6.agent` now ships in t6 with its Resolve adapter and the `/v1/agent/*` routes, so the fleet's agent package can pin this release; `timeline link` and `timeline restamp` stamp through the agent, and the legacy Resolve worker is retired. The database moves forward through migrations 67 to 84, so deploy by the usual path with a backup first. Remove the `resolve` identity from `T6_API_SECRETS` before the deploy (t6-netops#203): the API does not start while it is there.

### Changed

- Timed catalog scans (#764, part of `t6-drives#55`): `drive catalog-snapshot` (`captured_on`) now carries an ISO 8601 date, time and UTC offset (normalized to Asia/Manila) instead of only a day, so several scans of one Drive on one day are all kept in chronological order and each diff is against the scan before it. A scan at or before the Drive's latest scan by instant is still refused with rule `catalog_order`, and a timestamp without a UTC offset is refused with `input`. A bare `YYYY-MM-DD` date keeps working for existing callers and is read as the start of that day (`00:00:00+08:00`); `drive catalog-at` with a bare date returns the latest scan up to the end of that day (`23:59:59.999999+08:00`) and also accepts an aware timestamp. Snapshot reads (`drive catalog-snapshots`, `drive catalog-diff`, `drive catalog-at`) return the full timestamp. Migration 67 (`forward_only=False`) rebuilds `drive_catalog_snapshots` without `UNIQUE (drive_id, captured_on)` while keeping all existing rows.
- `timeline link` and `timeline restamp` stamp through the T6 agent (#863, spec #856 D12). The confirm queues a `resolve.plan` on the Mac with the Project open in Resolve (picked from heartbeats; none or several is `NeedsPerson` with the Macs, and the new optional `host` input, `--host`, names one); the plan's report queues a `resolve.apply` with its fingerprint and one `timeline.stamp` operation, and the apply's end marks the Timeline `stamped` (with the Resolve unique id) or `failed` with the reason. The agent operation keeps the stamp writer's rules (match by name or unique id, never the canonical Timeline, never a stamp on another timeline, never a first-frame marker without a stamp, re-stamp only a duplicate) and the #579 rules: only the project already open, no write in a read-only session, the stamp read back through both `GetMarkers()` and `GetMarkerCustomData`, then `ProjectManager.SaveProject()`. The restore point is written first, into `restore/` in the agent's folder. `src/t6/resolve/stamp_jobs.py` is gone, and so are the legacy worker's `resolve.stamp` handler and `ScriptingTimelines.stamp`; the legacy worker itself is retired (#861, under Removed), and `queue dismiss`, `timeline list` and agent claims fail the Timeline of a stamp job whose lease ran out. The agent's state now carries each timeline's `uuid`, and an apply's project check accepts a `<database>/<folder>/<project>` ref ending in the open project's name. Every Resolve scripting call in an agent job runs under a 120 s time limit (#579 rule 2): a call that does not answer fails the job with `resolve_blocked: ...`, and nothing retries it.

### Removed

- The legacy Resolve worker is retired (#861, spec #856 D12, D17, D26). Gone: `t6.resolve.worker`, `t6.resolve.marker_jobs`, `ScriptingTimelines`, `scripting_resolve` and the unused `StampFailure` (`ResolveTimeline` and `TimelineReader` stay), the `T6_WORKER_QUEUE=resolve` role (it now exits 2 with "no handler"), the `/v1/resolve/{claim,extend,report,fail}` routes and the `/v1/resolve/agent/*` alias (an agent uses `/v1/agent/*`; `/v1/resolve/*` answers 404, and 403 to an agent), and the `resolve` service identity. **Deploy order:** a `resolve` identity left in `T6_API_SECRETS` stops the API at start, so remove that secret first (t6-netops#203). Migration 83 dismisses every job still queued or claimed on the `resolve` queue and fails every pending Timeline with the reason "Resolve worker retired; link again once the agent stamps". A Timeline whose stamp was already queued on an agent fails too, and that agent job's outcome still marks it `stamped` or `failed` with its own reason. A `/tl` or `/tlsync` read whose job was dismissed (by the migration or `queue dismiss`) ends with the job's reason instead of staying "reading". `timeline link` and `timeline restamp` already stamp through the agent (#863), so they do not refuse.

### Fixed

- `client.movement_correct(MovementCorrectInput(movement=..., project=None))` now sends `project: null` and clears the Project (#852, spec t6-drives#69). The client dropped every None; an input model can now list fields in `null_fields` whose explicit None is sent, and only `MovementCorrectInput.project` does. The `t6 movement correct` CLI still leaves the Project alone unless a value is given. No other request payload changes.
- Ad-hoc lists revision (#849, spec #739): `/history` replied to a closed list still sends the CSV by DM (with the hint line in the group when the asker never started Sixto), with no 👍, so the closed copy stays frozen; every other reply to a closed copy is still silent. `list make` and `list copy` with a `chat` refuse one that has no active link to the list's Project ("This chat isn't linked to the list's Project", the check `/up` already made); with no `chat` they still work and post nothing. An item whose Timeline marker was removed can't be ticked or unticked ("Item N was removed from the Timeline") and its copy line has no panel link; the owner can still drop it, and it is tickable again with its link when `/tlsync` finds the marker.
- One write job per Resolve project (#786, spec #771): a second `resolve.apply` on a project that holds a live one is refused whatever the host (`project_busy` from the holding host, `project_open_elsewhere` from another). The same key still returns the same job.
- `t6 health` on an edge server (`T6_SERVER_MODE=edge`, the VPS) no longer asks the t6 API. It reports `api` as `{"reachable": null, "applicable": false, ...}` and `ok` follows the local checks only. Before, it returned `ok: false` and exit 1 on a clean VPS, because the VPS has no API variables by design. `--local` is unchanged.

### Changed

- `drive overdue` threshold raised from 14 to 30 Manila days (#846, spec t6-drives#69): a Drive out exactly 30 days is not overdue, 31 is. The morning reminder heading and the weekly Project overdue lists use the same 30-day threshold (owner decision, 2026-12-02).

### Added

- `timeline conflicts <project>` (#274, reader, read only): lists timelines that share one stamp inside a project copy the agent read in the last 3 days (duplicates) and timelines read there with `no_stamp`, each with its Bay and project copy, over what `bay stamps` holds. The project-server copy is `identified` only when a current read carries the project server's project ID and the Bay's fresh scan does not list that ID as a local copy; otherwise `not_identifiable` with the reason. Bays with no observation, `not_inspected`, `failed` and stale reads and copies nobody read are `coverage` gaps and never unstamped timelines, a clean scan or proof that every copy was examined. Nothing is stamped or fixed.
- New service identity `fleet-page` for the fleet page app (t6-fleet#1, ADR 0003). It reads `agent list` like any service. Grant it `agent_usage` in `T6_API_SERVICE_PERMISSIONS` (`{"fleet-page":["agent_usage"]}`) so it can read `agent usage` too, never `admin` or `fleet`.
- New read permission `agent_usage` (#872, spec #856): it allows `agent usage` and nothing else, and `admin` includes it. `agent usage` now declares `agent_usage`, so the owner and a service granted `agent_usage` through `T6_API_SERVICE_PERMISSIONS` (the fleet page, t6-fleet#1) may read it; staff, the gateway, the `mcp` service and a `fleet`-only service are still refused. ADR 0005's role-to-verb table shows `admin` or `agent_usage`.
- Bay scan report carries timeline stamps (#381, ADR 0008 amendment): the agent's Resolve adapter runs a read-only `resolve.observe` job (new default limit 300 s) that reads only the open project's timelines (name, Resolve unique ID, the first-frame `t6t_` stamp or `no_stamp`) with the Mac's serial and `observed_at`, and never loads, switches, saves, imports, exports, archives, renders or writes a marker. A `None` from a call that must answer is `failed: scripting_not_ready`; Resolve not running, no open project and scripting unavailable are `not_inspected` with their reason. The API ties the report to a Bay through the serial (rule `no_bay` otherwise), keeps the latest result per Bay and the latest read per project copy (migration 84), and queues the job on a schedule (every 6 hours, `T6_BAY_STAMP_OBSERVE_SECONDS`, `0` is off) for each host whose heartbeat shows an open Resolve project, and on demand with `bay stamps refresh <project>` (`operator`). New read verb `bay stamps <project>` (also a `t6 mcp` tool, masked like `bay scan list`): per Bay, copies with timelines, `stale` after 3 days, `not_inspected: other_copies`, `no_observation`. `docs/bay-stamp-observation.md` is accepted and its Delivery section names the agent. The Resolve adapter now lists `resolve.observe` among its kinds, so the heartbeat and the claim carry it.
- T6 agent (#860, spec #856): `t6.agent`, moved from resolve-automation with its fake Resolve and tests. Adapter contract (`kinds`, `ready()`, `run(job)`, `mcp_up()`) with the Resolve adapter (`resolve.plan`, `resolve.apply`); claims only the ready kinds, so with Resolve closed nothing is claimed and the heartbeat says why (before, the executor claimed before connecting). Each job runs in a child process with a time limit (plan 5 min, apply 30 min, probe 10 min) while the agent extends the lease every 60 s; a job past its limit is killed and failed with the reason and any restore point. Heartbeat every 30 s, mirrored to `status.json`. Local commands `t6 agent run | pause | resume | status`; the pause survives restarts and records who and when.
- vfxprep writes pick the agent host from heartbeats (#862, spec #856 D7). `host` is optional on `vfxprep mark|nest|rename|undo|restore`: without it, each observed Mac's open Resolve projects are mapped to a Project (the active `resolve-project` Media location with that ref, else `project resolve` on the name) and the one Mac with the Package's Project open gets the job. None or several is `NeedsPerson` with `choices`, each `{host, label}` labelled with the Mac's Bays name (else its host); with none open, the choices are the observed Macs whose agent runs Resolve jobs. An unobserved Mac is never picked or offered, and the grant is checked before any Mac is named. `NeedsPerson` gains the optional `choices` field (left out of the JSON when unset). An explicit `host` works as before.
- Verb-call table and the `agent list` / `agent usage` read verbs (#859, spec #856 D18, D20). Migration 82 adds `verb_calls`: one row per API verb call (day, verb, identity, outcome), refusals included, rows older than 90 days deleted. `agent list` (reader, a `t6 mcp` tool) lists every host's last heartbeat; `agent usage` (owner, `admin`; also a `t6 mcp` tool, refused to the `mcp` service unless it is granted `admin`) gives weekly counts per verb and identity for the last 12 weeks. ADR 0005 gets a role-to-verb table with both verbs and the D14 staff roles.
- Agent API (#858, spec #856): the agent routes move to `/v1/agent/{claim,extend,check,report,fail,heartbeat}`; `/v1/resolve/agent/*` answers the same as an alias until #861, and an `agent:<host>` identity gets 403 anywhere else. `claim` takes `kinds`, the agent's ready kinds: a job of another kind is never returned and an unknown kind is refused (400). New `heartbeat` route and migration 81 (`agent_heartbeats`, the latest report per host with `last_seen` from the server clock); `AgentHeartbeats.latest()` reads a host with no heartbeat for 90 s as unobserved. Client: `agent_claim(kinds=...)` and `agent_heartbeat(...)`, both on the new paths.
- `drive list` takes `ids` (only those Drives, read by ID) and `assignment_label` (Drives with an open Assignment of that label, trimmed, in any case); `movement list` takes `drives` (movements of any of those Drive IDs) (#854, spec t6-drives#69). The t6-drives app looks up a few Drives, and searches the Log for a typed label, without reading every Drive or one movement list per Drive.
- `drive list` takes `sort` (`drive` = label, `since` = `last_movement_on`), `dir` (`asc`/`desc`) and `overdue` (only the Drives `drive overdue` lists) (#853, spec t6-drives#69). Drives without a label, or without a dated last movement, go last in both directions; `limit`, `offset` and `total` apply after sorting and filtering, so the Drives page pages these views through the API instead of reading every Drive.
- `drive list` items return `last_movement_on`, the date of the Drive's latest custody event (`YYYY-MM-DD`, or null when it has none) (#847, spec t6-drives#69).
- `drive overdue` returns `threshold_days`, the active overdue threshold, so clients show it instead of hard-coding a number (#846, spec t6-drives#69).
- Ad-hoc lists, fix round (PR #843, spec #739): `/sync` works (replying `/sync` to a list edits every live copy again now, which repairs a missed edit, reads an attached Timeline like `/tlsync`, writes history row `sync` and reacts 👍; new write verb `list resync`). New read verbs `list history` (the rows of a list's history) and `list lists` (the open lists of a Project, filtered by a word), with Client methods and MCP tools. A list made by `/copy` says which list it continues (a line under the copy header and a line in its Notion ledger header: old name and close date) and carries the timeline columns of its items, so `/tlsync` and `/tloff` work on it. The person column of `/history` and of the ledger's CSV shows Contacts names (id when there is no name or no `T6_NOTION_TOKEN` on the main worker). The hint for a list command that is not a reply names every reply command. A timeline item shows its timecode once in the Notion ledger. ADR 0005 records the exception for the `list` write verbs; `CONTEXT.md` has the list terms; `docs/deployment.md` documents the public `/panel` paths.
- `/lists` lines are panel links (#750, spec #739, story 42): in a group, each line of the index is a link to Sixto's Mini App (`https://t.me/<bot>?startapp=<token>`, needs `T6_TELEGRAM_BOT_USERNAME` on the main worker) and tapping it wakes that list like `/up`: a fresh pinned copy in the chat and topic the `/lists` message was posted in, and the old copy there edited to "Moved ↓". The chat and topic come from the link's token (kind `lists`, made when the index is sent), never from Telegram. The token expires with the message (`T6_LISTS_DELETE_MINUTES`, default 10), not after 7 days. `POST /panel/open` with such a token does the wake (one `request_id` per page opening, so a retry wakes once); a refusal (closed list, chat no longer linked) comes back as 409 with the reason. `/panel/act` still refuses it with 400. A DM index has plain lines (a DM is not a linked chat). `render_index` takes a `line` argument and `t6.domain.list_index.link_line` wraps lines in links. No migration.
- Ad-hoc lists, the Notion ledger at close (#745, spec #739): closing a list queues one internal job `list.ledger` in the closing transaction (`Lists._on_close`, key = the list id). The main worker (needs `T6_DATABASE` and `T6_NOTION_TOKEN`) then writes the list to Notion once, through the t6 Notion layer: an original synced block on the Deliverable's page and a copy of it on the Project's page under a "Lists" toggle heading (added when missing; if someone made a plain heading called Lists, the copy goes to the end of the page). The original holds a header (list name, Deliverable, owner, opened and closed dates, who closed it, "18 of 22 done", "closed early" when an item was still open, and the list's T6 ID), one to-do per item that is not dropped (`text · Person, 24 Nov · timecode`, ticked ones checked) and the `/history` CSV as a file block. Children go in requests of at most 100. People are named from their Contacts pages (the id when a Person has none). A Notion failure, or a missing Notion binding for the Deliverable or Project, fails the job and it retries; the list stays closed. A retry finds the original by the T6 ID in its header and writes only what is missing, so there is never a second original, copy, heading or upload. Nothing is written while a list is open, and an edit in Notion changes nothing in t6. New `AsyncNotionClient.upload_file`, `NotionClient.upload_file` and `NotionSource.upload_file` (Notion File Upload API, single part, up to 20 MiB); `FakeNotion` now supports synced blocks, file uploads, toggle headings and `lose_response_next`. No migration. `Lists._on_close` is now an instance method.
- Ad-hoc lists, owner commands, final close and `/copy` (#744, spec #739): the list owner (the maker until handed over) can reply `/drop 4` (the item stays in history and stops counting; numbers never change), `/owner @name` (hand over; the name is looked up like `/abang`) and `/close` at any time. Anyone else gets one refusal line. Close is final and cannot be reopened: every copy is edited once to "Closed · see Notion" and unpinned, and later replies to a closed copy change nothing and get no reaction at all (no 👍 and no refusal line). `/copy` on a closed list makes a new open list on the same Deliverable with only the unticked items, renumbered from 1, in the chat of the reply and every linked chat, linked back to the old list. History rows `drop`, `owner`, `close` and `copy`. New verbs `list drop`, `list owner`, `list close` and `list copy` (owner only) and migration 74 (`lists.copied_from`). `Lists._on_close` is the empty hook for the Notion ledger job (#745).

- Ad-hoc lists, `/up` (#747, spec #739): a reply `/up` to any copy of an open list (even a buried or already moved one) posts a fresh copy at the bottom of that chat or topic and pins it. The old copy there is unpinned and edited once to "Moved ↓", a link to the new copy (a t.me link in a supergroup, plain text otherwise); copies in other chats and topics stay as they are, and later edits go to the new copy. The chat must be linked to the list's Project. New verb `list up` and service function `Lists.wake(list_id, chat, topic, actor)` (also for a `/lists` tap), history action `up`, and migration 75 (`list_copies.moved_to`, `moved_done`).

- `/lists` (#748, spec #739): in a linked chat it shows the Project's open lists, most recently touched first (top `T6_LISTS_SIZE`, default 15), one line each like `TLR · VFX shots · 12/22 · +3 today`, or `· last Mon 23 Nov` when nobody ticked today, with ⏸ in front of a list untouched for `T6_LISTS_IDLE_DAYS` (7) days or more. `/lists word` filters by list name or Deliverable. A chat linked to several Projects first shows one button per Project. In a DM it shows the open lists you own or ticked in, and `/lists CODE` that Project's. The gateway deletes the message after `T6_LISTS_DELETE_MINUTES` (10). New table `list_menus` (migration 76); the line text is built in `t6.domain.list_index`.
- Long lists fold (#742, spec #739): a list copy whose visible text (tags and link URLs not counted) passes `T6_LIST_LIMIT` characters (default 1,000, never more than Telegram's 4,096) shows its ticked items as one line, "18 done, see /history". If the open items alone still pass the limit, the copy shows the first open items that fit and "+N more". The header keeps the full count and a list name is cut at 200 characters. A bad `T6_LIST_LIMIT` stops the worker with a config error. No migration.
- Ad-hoc lists, copies in every linked chat (#743, spec #739): the worker posts and pins a copy of an open list in every chat and topic with an active link to its Project (a whole-chat link gets it in General or where it was made, a topic link in that topic); a chat linked to several Projects gets each list where that list's Project is linked. A reply to any copy edits all of them. A new link gets the open lists; after `/unlink` the copy is edited once to "No longer synced", unpinned and no longer edited or found by replies, and a relink posts a new copy. A refusal of the pin by Telegram (4xx) is marked and not retried. New `GatewayClient.pin`, `unpin` and `delete` (`POST /pin`, `/unpin`, `/delete` with `message_ref`, `idempotency_key`; delete adds `after_seconds`; t6-sixto-gateway #141 matches this shape) and migration 73 (`list_copies.state`).
- Ad-hoc lists, panel (#749, spec #739): each item of a list copy is a link to Sixto's Telegram Mini App in the main form `https://t.me/<bot>?startapp=<token>` (needs `T6_TELEGRAM_BOT_USERNAME` on the main worker; unset keeps plain items). A token is 32 random base64url characters kept in the new table `list_tokens` (migration 79) with the copy, chat, topic, list and item; it works for 7 days (`T6_LIST_LINK_TTL_SECONDS`) and every copy edit replaces all of the copy's tokens once the edit is sent (`ListTokens`, `kind` leaves room for the `/lists` lines of #750). The API server's public listener serves `GET /panel` (the page) and `POST /panel/open` and `POST /panel/act`, with a body limit of 8,000 bytes (`PUBLIC_BODY_LIMITS`). Each call checks `initData` with Telegram's Ed25519 public key and the bot id, with no bot token (ADR 0003): `t6.init_data`, config `T6_TELEGRAM_BOT_ID` and `T6_TELEGRAM_MINIAPP_PUBLIC_KEY`, 503 until both are set. It refuses a bad or missing signature, a repeated key, an `auth_date` older than 1 hour (or more than 5 minutes ahead), an unknown or inactive Telegram user (403) and an unknown, expired or replaced token (410, "This link expired, reply /up to the list"). A tick or untick runs the `list tick` or `list untick` verb under the tapper's Person with no 👍; the page sends a `request_id` so a retried tap changes nothing twice. `cryptography` moves into the `server` extra (`uv.lock` updated). The edge route to `/panel*` is netops #188; `/panel` and `/panel/*` are reserved against the edge routes file.
- Ad-hoc lists, tracer (#741, spec #739): `/list CODE name` with item lines under it, typed in a linked chat by a known Person, makes a Package of kind `list` on the matching Deliverable (no Package Spec; the maker owns it). Bullets, numbers and checkboxes are stripped and `[x]` lines start ticked. Sixto posts a numbered copy with the command footer in the chat and topic where it was made. Replies `/add` (one item per line), `/done 3 5`, `/done 3-7` and `/undo 3` change the list, edit the copy and get a 👍 reaction; item numbers never change and the header shows ✅ Done when every item is ticked. A code that matches no Deliverable or several shows Deliverable buttons. Unknown senders, unlinked chats, `/list` sent as a reply and list commands that are not replies to a list get one refusal line. New verbs `list make`, `list add`, `list tick` and `list untick` (each by idempotency key, applied at once, any active Person), `GatewayClient.react`, the worker step `ListCopies` in the main worker, and migration 72 (tables `lists`, `list_items`, `list_history`, `list_copies`, `list_acks`, `list_drafts`). Item text is verb input (ADR 0007) and the only chat text kept. `PackageStore.list` and `get` and the floor reads ignore `list` Packages. The other list commands answer "not available yet" until their tickets land. Needs the gateway push of the list commands (t6-sixto-gateway #140) to be live.
- `/history` as a reply to a list sends the asker a CSV by DM (#746, spec #739): one row per history row of the list, oldest first, with time (Manila, `YYYY-MM-DD HH:MM:SS`), person (the Person ID; names are not stored in t6), action, item number, item text and source (`typed` or `timeline`; empty on rows with no item). UTF-8 with a byte order mark; item text that starts with `=`, `+`, `-` or `@` gets a leading `'` so a spreadsheet does not run it. Any active Person may ask, on any list, open or closed. The command gets a 👍 and the worker sends the file through the gateway's `POST /send-document` (t6-sixto-gateway #152) to the asker's own Telegram ID. A person who never started Sixto fails at the gateway with `BlockedByUserError`; the group then gets one line ("I cannot DM you the history yet. Open Sixto in a private chat, press Start, then send /history again."), and any other failure gets "The history could not be sent.". New `ListHistory.csv(list_id)` (file name, caption and bytes) is the one builder, for the Notion ledger at close (#745) to reuse; `GatewayClient.send_document`; migration 77 (`list_history_sends`). Needs the gateway push of `/history` (t6-sixto-gateway #140).
- Timeline import with `/tl` (#751, spec #739): reply `/tl` to a list and Sixto shows the Project's stamped Timelines as buttons, then the marker colors of the one picked with their counts (`Cyan 22 · Red 3`); the color tapped becomes items named by the marker name (or its note when it has none) with the timecode in front (`01:00:04:12 · Fix flicker`). Only the Person who typed `/tl` may tap. The read is a new Resolve worker job `resolve.markers` (`MarkerReader`, `ScriptingTimelines.markers`) that finds the timeline by its stamp and writes nothing to Resolve, not even a save (ADR 0002 rule 10: the stamp stays the only write); it runs only on this command. A marker already on the list (same timeline, name and frame) is not added twice. Items keep `source='timeline'`, the timecode and the marker fields (`source_timeline`, `marker_frame`, `marker_color`, `marker_name`, `marker_note`, `marker_duration`) for `/tlsync` (#752). New verb `list import`, migration 78 (those columns and the `list_tl_reads` table), `FakeMarkerReader`. The Resolve worker now claims both `resolve.stamp` and `resolve.markers` jobs, so deploy the new worker with the API.
- `/tlsync` and `/tloff` (#752, spec #739): reply `/tlsync` to a list with a Timeline attached and Sixto reads that Timeline again, only when asked, and writes nothing to Resolve. An item is paired with its marker by marker name and frame (the same name and frame, then the same name with the nearest frame, then the same frame; never the item text), so a moved or renamed marker stays the same item with its new timecode. A marker that is gone is struck through (`<s>`), keeps its tick and history and is not counted in the header; it comes back un-struck if the marker returns. A new marker is added when its color is one already on the list for that Timeline. An item that was dropped is never brought back. Sixto tells in the chat what changed (`Synced Ep1 v3: 1 added, 1 removed, 1 changed.`) or why a read failed. `/tloff` detaches the Timeline: every item stays, nothing is synced any more, and `/tl` can attach it again as new items. History rows `sync`, `marker_removed`, `marker_back`, `marker_moved`, `marker_renamed`, `detach`. New verbs `list sync` and `list detach`, migration 80 (`list_items.marker_removed_at`, `timeline_detached_at`, table `list_tl_syncs`), `ListItemView.removed`. `tests/test_t6_database.py` now reads the migration numbers from the code.
- `vfxprep mark` and `vfxprep nest` read the shots `vfxprep read` stored (#788, spec #771) and take no `--shots` file: one marker per stored shot (not removed, only `t6f_` IDs of the Package), and one plate per show-profile track (`PL01` on V1, `EL01` on V2 by default) under each shot's marker range, from the clips in the plan job's Resolve state at the source's resolution. A validated apply is recorded in the same transaction (`t6.vfxprep_record`): `nest` writes the `timelines` and `vfx_plates` rows (stable key `main | track | record-in`) and sets the shots `nested`, `mark` sets them `marked`, `rename` updates the plate names, `undo` removes plates. Needs the Project's `resolve-project` Media location, else the Package's activity says `vfxprep_plates_unrecorded`. A nest places over the plate's own source clips on the track.
- `vfxprep prepare` and the reads `vfxprep list`, `get`, `status`, `shots`, `activity` (#785, spec #771): `prepare` (owner only, preview then confirm) makes a `vfx_prep` Package from the Package Spec with the show profile snapshotted; the reads return typed models and are MCP tools. A Package Spec line may start `mise:`, `pipeline:` or `handoff:` to set the item kind (no prefix stays `handoff`). One open `vfx_prep` Package per Deliverable (`exists`). No migration. Code in `t6.vfxprep` and `t6.vfxprep_verbs`.
- `vfxprep_write` grant (#781, spec #771): `person grant` and `person revoke` take `--package` and (grant only) `--until`, an ISO time with an offset. Only an admin (the owner) may run them for this permission. The grant is for one Person and one Package and ends by the clock, with no job. `People.vfxprep_write_refusal(actor, package)` is the check every vfxprep write verb calls; it refuses with rule `no_grant`. Grant, revoke and expiry are written to the Package's activity (an expiry is logged, stamped with its own time, the first time the Package's activity is read or checked after it). New table `vfxprep_grants` (migration 69).
- Resolve agent API (#786, spec #771; ADR 0002 rule 10 amendment, proposed): per-host service identities `agent:<host>` (a secret in `T6_API_SECRETS`), `POST /v1/resolve/agent/{claim,extend,check,report,fail}` open to those identities only, claim for the caller's host, one write lease per Resolve project (`project_open_elsewhere` when another host holds it), `resolve.plan` and `resolve.apply` jobs with a SHA-256 fingerprint of the reported state (an apply whose re-read state differs is refused for good), `premiere.probe` jobs, and reports that record the host, the Resolve version and the restore point. Failures are final. Typed client: `agent_claim`, `agent_extend`, `agent_check`, `agent_report`, `agent_fail`. No migration; no verb queues these jobs yet. See README, Resolve agent API.
- `project links` by chat and topic (spec #685, gateway #132 and #134): new inputs `chat`, `topic`, `topic_name` and `asker_telegram_id`; `project` is now optional (a call needs a `project` or a `chat`, and a `topic` needs its `chat`, else `input`). With a `chat` the reply's `projects` lists one card per Project actively linked to that chat and topic (a whole-chat link matches any topic), in link order; each card has the Project's name and code, Notion and Frame.io links, every chat link with its state, and the CRM `links` and `links_unavailable`. A lookup by `project` still fills the card fields at the top and also gives `projects` with that one card. A topic with no Project gives `can_link` (the asker, found by `asker_telegram_id` or else the caller, is a coordinator, operator or admin, as for `/link`) and, only when `can_link`, `suggested_code` from a `topic_name` (else the recorded topic name) written `CODE - Name`, the form `/link` reads. New permission `project_links` (`T6_API_SERVICE_PERMISSIONS`, for example `{"gateway": ["project_links"]}`): it allows this read only and only with a `chat`; with a `project` too, the Project must be actively linked to that chat, else `chat_scope` "Project is not linked to this chat" whether the code is unknown or unlinked. Operators still read any Project. Real names are returned (no masking) except for the `mcp` service and `X-T6-MCP: 1`. `t6 project links` takes `--chat`, `--topic`, `--topic-name` and `--asker-telegram-id`. No migration. Deploy needs the grant set before the gateway release that asks this way.
- `project links` returns `links` (#690, spec #685): the Project's CRM Sheet Log links grouped by kind, newest first within each kind, with a key only for a kind that has a link. A kind outside `quote`, `billing` and `gmail_thread` is listed under its own name; a mail.google.com link is `gmail_thread`. No links gives `{}`. The read has a 5 second limit: when the Sheet cannot be read in time `links` is `{}` and `links_unavailable` is `true`, and the rest of the card is unchanged. With no CRM Sheet set up (`T6_CRM_SHEET_ID`) it is `{}` and not unavailable. Notion page bodies are not read.
- `project links` shows every chat link state (#689, spec #685): `waiting` (an open link request, with `approval_id` and `requested_by`; also a denied, dead or inactive link that was asked for again), `denied` (the latest decided request was denied and is newer than the link's last change, with `approval_id`, `decided_by` and `reason`), and `dead` (the gateway or worker turned the link off after a failed send or a deleted topic; `dead_since` is that Manila day), besides `active` and `inactive` (`/unlink`). A chat and topic appears once; a request granted but not yet confirmed is not listed. Each link now always carries `dead_since`, `approval_id`, `requested_by`, `decided_by` and `reason` (null when not used). No migration.
- `project list` and `project get` return `psr_group` (`archiving`, `incoming`, `critical`, `at_risk` or `on_track`), `reviewed_every_psr` and `status_unknown` for every Project (#692, spec t6-notion-reports#134), from the new Project rules `psr_group`, `reviewed_every_psr` and `status_unknown` beside `status_gate`. An archiving Stage (Archiving, For Drives Turnover, Waiting for Payment, Festival Rounds) counts as archiving whatever the Status. Computed on each read, nothing stored; `ReadProject` carries the fields for the typed client.
- `/jo <line>` command (#795, spec #791): the gateway's push of a `jo` command to the t6 API's tap endpoint runs `jo draft` for an operator in their own DM and replies with the draft as one plain-text message (number note and formatter checks under it) and the run report as a second. Others get `Only an operator can use /jo.`; a bad Project or person gets one line. Goes live only with the gateway `jo` command entry in `config.yaml` (netops). See `docs/operator-actions.md`.

### Added

- Skill `t6:` key `final_turn: submit` (#793, spec #791): opt-in. On the last allowed turn the runner sends no tools and a fixed instruction to hand in the answer now, marking unknowns "(?)", so a run that would have ended in `max_turns_exceeded` returns its answer, validated against the output schema as usual. Any other value is refused when the skill loads. Skills without the key behave as before.
- `python scripts/jo_draft_timing.py` (#792, spec #791): times the three model calls of `jo draft` on real one-line requests before they are built in: Jev match over up to 12 past Job Orders (`jo-draft-match-v1`), Jev lookups (`jo-draft-lookups-v1`) and one Haiku turn (`jo-draft-haiku-v1`). Only masked text with credentials withheld is sent, under tags that map to their own provider keys (`llm.tasks` for Haiku, `decisions_by_task` for Jev, `decisions` as the fallback). It prints per-call time, model, tokens and cost (`unknown` when the provider gave none) and the median and worst case of each call and of the three together, with no prompt or reply text. A live run uses the operator's keys.
- `jo draft` Jev match (#797, spec #791): the closest past Job Order fills the draft. Code picks up to 12 of the Project's Job Orders by words shared with the line (Task, Purpose, Mode of Transfer); one Jev call (task tag `jo-draft-match-v1`, masked text only, credentials and links withheld) marks each match, maybe or no. The best `match` fills Department, Purpose, Watermark, Mode of Transfer, Link Settings and Notes, Source only when it is a fixed place (drive, PIX, share), and the deliverable code when the line has none; `copied_from` names it. With no match, or when Jev fails, times out or is not configured, those fields stay `(?)` and the draft still comes back. The run report gains a `jev_match` step and a `jev` entry (model, tokens, cost, `unknown` when Jev gives none).
- `jo draft` asks Deadline and Purpose (#796, spec #791): `questions` is now filled. With no deadline the draft ends with one question line, `Deadline?`, joined with `Purpose?` when Purpose is unknown; `/jo` appends it to the draft message. A line that says `by|before|until <when>` with a time the deadline rules can read fills Deadline and asks nothing about it. New input `answer`: "none" or a readable deadline is the Deadline as written, anything else is the Purpose; the call is otherwise the same, so a reply is the original line plus the answer. The part that takes a Telegram reply and edits the draft message waits for the gateway to push such replies (t6-sixto-gateway #149).
- `jo draft` Jev lookups (#798, spec #791): a second Jev call (task tag `jo-draft-lookups-v1`, masked text only) says which extra lookups the draft needs: `person find` for another capitalised name in the line, and `jo get` for one more past Job Order in full. Code runs the chosen ones right away and keeps their results with the bundle; unchosen ones do not run, and when Jev fails none run and the draft still comes back. The run report gets a `jev_lookups` step and a `lookups` entry (count, names, the Jev model, tokens and cost, or the failure); `/jo` shows `Lookups: N (names)` and a `Jev lookups:` line. The lookup results do not change the draft text yet; the Haiku ticket (#799) reads them.
- `jo draft` no longer copies a credential from a past Job Order's fields into the draft: a labelled password is replaced by the usual "[password withheld]" note.

## [0.6.28] - 2026-11-25

The Concerns sheet release (spec #732, #734 to #737), with the CRM keep-warm DM (spec #705), the schedule snapshot (spec #694) and the Drive Inbox on top. The Concerns sheet is a Google Sheets working view for Closers: the API exports the open Concerns as a CSV after the 21:00 autoscan, and a signed Sheet Submit applies Concern rows through the queue. The Telegram Closer list is gone, so `T6_CLOSER_TELEGRAM_IDS` is no longer read. The database moves forward through migrations 61 to 66 (schema 66: one job row, then the CRM stage and edit history, the CRM snooze, the Concerns sheet results and the Drive short names; all additive, none forward-only), so deploy by the usual path with a backup first; the Apps Script for the sheet is in the repository and is installed by hand.

### Added

- Verb `schedule snapshot` (#722, spec #694, operator): reads one tab of a Client Sheet, read only, with a merge-aware Sheets read (values, merges and fills of that tab; the tab's grid size is the coverage target) and returns a `ScheduleSnapshot/v1`. Typed client `schedule_snapshot` and `t6 schedule snapshot`; the Google credential stays with the API. Documented in `docs/api-read-verbs.md`.
- Sheet Submit (spec #732, #735): a signed POST to `/webhook/sheets/concerns` is checked on the edge (new routes-file verifier `sheets_hmac`: HMAC-SHA256 of `{timestamp}:{body}` in `X-T6-Sheet-Signature`, timestamp in `X-T6-Sheet-Timestamp`, five-minute tolerance) and queued as job kind `sheets.concerns_submit` on `main`. The main worker applies each row in order: a changed revision is refused ("Changed since your last refresh"), a Note goes through `concern note`, Close through `concern resolve` (a pending close), Undo close through `concern reopen`, and the store's refusals pass through; one refused row does not stop the others, and a re-delivered job writes nothing twice. The actor is `sheet:<email>`; `concern list` shows the email as `close_by_name`. Each row's result is stored (migration 65, `concern_sheet_results`) and shown as `last result` in the next export until the next Submit for that Concern; the worker then pushes a fresh export (a failed push is logged, never fails the job). The main worker now needs `T6_CONCERNS_EXPORT_URL` and `T6_CONCERNS_EXPORT_PUSH_SECRET` (push), `T6_PREVIEW_SIGNING_KEY` and, for names in the export, `T6_NOTION_TOKEN`; the edge routes file needs the new route and its `T6_SHEET_SUBMIT_SECRET`.
- Concerns sheet export (spec #732, #734): after each completed 21:00 autoscan, once pending closes are applied, the API pushes a CSV with one row per Concern that is not closed (Concern id, revision, Project code and name, text, owner, waiting on, State `Open` or `Closing after PSR`, who asked to close and when, source, quoted line, as of, last evidence, opened, days open, allowed actions, last result) to the VPS server. Dates are Manila dates. Allowed actions come from the rules: `Keep, Close`, `Keep, Undo close` for a pending close, `Keep` for a date-rule Concern. `last result` is empty for now. The edge server stores the latest file and serves it on the new public path `GET /concerns/export.csv` only with the read token in `X-T6-Read-Token` (404 otherwise). New settings: `T6_CONCERNS_EXPORT_URL` and `T6_CONCERNS_EXPORT_PUSH_SECRET` (API; empty turns the push off), and `T6_CONCERNS_EXPORT_PUSH_SECRET`, `T6_CONCERNS_EXPORT_READ_TOKEN` and `T6_CONCERNS_EXPORT_FILE` (edge). A failed push is logged and does not fail the run (#734).
- `lead list` now also returns display names (#705): `lead_owners`, `delegate_producers`, `line_producers`, `prod_coor_supes` (lists of Contact names) and `studio` (Studio name or null), resolved from the Notion pages with one Contacts and one Studios read per call (the Studios read needs the `studios` data source). The ID fields are unchanged.
- CRM snooze (#716, spec #705): `crm snooze --until DATE` (CLI `t6 crm snooze`, `POST /v1/crm/snooze`, `Client.crm_snooze`) pauses the caller's own CRM DMs through a date, required and at most 30 days from today (Manila); `crm unsnooze` ends it early. Open to any active staff Person; both are audited (`crm_snooze`, `crm_unsnooze`) and refusals are plain sentences the gateway shows as is. While someone is snoozed their items in the daily CRM DM go to the Post Producers (new `T6_CRM_POST_PRODUCER_TELEGRAM_IDS`) who are not snoozed, else to the default owner, with a "Covering for" line; the default owner's own items go to the Post Producers and stay put when none is free. Items return the day after the end date. New table `crm_snooze` (migration 64, `forward_only=False`).
- Quote and billing reminders in the daily CRM DM (#715, spec #705): a `Log` row of Kind `quote` or `billing` with a Remind on date is listed under "Reminders" from that Manila date until Done is ticked, whatever the Project's stage (named by its Notion name, or its `t6p_` ID when that cannot be read). Quotes go to the Post Producers, billing to the Post Producers, Accountants and Finance Heads, set by the new comma lists of Telegram user IDs `T6_CRM_POST_PRODUCER_TELEGRAM_IDS`, `T6_CRM_ACCOUNTANT_TELEGRAM_IDS` and `T6_CRM_FINANCE_HEAD_TELEGRAM_IDS` (read by the main worker; a bad ID stops it at startup, an unset role gets nothing). A holder who is also a Person gets one DM, and a snoozed holder's line is not repeated for a Post Producer who already has it. No migration.
- Daily CRM DM (#714, spec #705): at 10:00 Manila the main worker sends each Lead Owner at most one gateway DM, greeting them by Contact name and listing only their cold Leads: stage, days since last contact, up to three open Concerns, and a missing Lead contact (Delegate Producer, Line Producer, Prod Coor/Supe) or Studio. Cold after 28 days (Leads), 7 (Negotiations), 3 (Proposal Made), 2 (Onboarding); a Log row or a stage change resets the clock, and a Lead with neither counts from its registration. A blank Lead Owner, or one who cannot be messaged, goes to the Person in the new `T6_CRM_DEFAULT_OWNER_PERSON_ID`. Nothing due sends nothing; Sixto never messages clients. A recipient who cannot be messaged does not stop the others: everyone reachable is sent to, then the job fails naming who was skipped. Off unless `T6_CRM_SHEET_ID`, the service account key (`GOOGLE_APPLICATION_CREDENTIALS`, else the worker warns at startup and the CRM features stay off) and `T6_CRM_DEFAULT_OWNER_PERSON_ID` are set; the worker refuses to start when that Person is not active with a Telegram ID (it also needs the gateway, Notion token and projects data source). The Lead list is read from Notion in the worker. No migration.
- The main worker keeps the CRM Sheet's hidden `Projects` tab current (#712): one `Name · t6p_...` line per registered open Lead (incoming Status) and active Project (In-Progress, Airing), rewritten by a `crm.sheet_sync` job after a Project is registered or its Notion title or Status is edited. It is the first Sheets write, made as the service account with the `spreadsheets` scope, and is off unless `T6_CRM_SHEET_ID` is set. The CRM Sheet must be shared with the service account as Editor (`docs/deployment.md`).
- `t6.schedule` revision identity (#721, spec #694): `source_revision` is the request's Google revision, or else a `sha256:` fingerprint of the normalized values plus merge geometry. A new optional request field `source_ids` carries a client-supplied durable ID per cell onto the candidate as `source_id`; a cell address stays provenance only and, without an ID, no link is made between revisions. Moved-cell fixtures under `tests/fixtures/schedule/`.
- `t6.schedule`: the `ScheduleSnapshot/v1` contract and a pure extractor for the monthly-calendar layout (spec #694). Request and response models validate with `parse_request`, `parse_response` and `round_trip`; versioned fixtures and JSON Schemas are under `tests/fixtures/schedule/`. Single-day cells become candidates with ISO dates and provenance; a tab in another layout returns a typed `unsupported_layout` result. Layout in `docs/schedule-monthly-calendar.md` (#717).
- `t6.schedule` read coverage (#719, spec #694): `coverage` now states `read_range` against `total_range` and its `reasons` (`rows_short`, `columns_short`, `extent_unknown`, `merges_missing`), so a short first chunk is an incomplete snapshot, not a complete one with fewer candidates. Whole-source uncertainty makes every non-held group `incomplete`; a problem in one group still only holds that group. Groups list `days` as `read`, `blank`, `unread` or `invalid`, and `coverage.standing()` tells a planner a candidate in a held or incomplete group is unknown, not missing. The request's `merges` is now optional (null means no merge list was read). New held and truncated fixtures.
- `t6.schedule` keeps task text faithful (#720): repeated titles and titles starting with a digit stay separate candidates, a `(TBC)`, `Tentative:` or `[Tentative]` marker is kept as the candidate's `tentative` evidence (the title is unchanged), and a cell that is only `BREAK` or a column O month note becomes a non-task item beside `NA:` availability. Cell text is never acted on.
- `t6.schedule` reads multi-day merges (#718): one candidate with inclusive `start` and `due` taken from the merge's horizontal day boundaries, not its height, checked against month and year rollover and weekday alignment. A span with ends off the day boundaries, an end day with no number, or day numbers that do not run consecutively holds its group as `ambiguous_span` with evidence. An entry under a blank day, or a span starting there, leaves every day it covers `unread`, and `standing()` says `incomplete` for a day in a group that is not complete.
- `t6.schedule` infers the year from the weekdays (#718): a new optional request field `reference_date` limits the inference to the year before, of and after it (the `schedule snapshot` verb passes today's date), the start year that aligns the most blocks must be unique (`ambiguous_year` if tied), and a block that does not align is held alone as `weekday_mismatch`. `year` still overrides. Without `year` or `reference_date`, nothing is guessed.
- When a `chat link` Approval is granted or denied (via card tap or CLI), the main worker posts one HTML-escaped line in the chat and topic being linked: `Linked to Name [CODE]`, `Unlinked from Name [CODE]`, or `Link to Name [CODE] was not approved by <denier>` / `Unlink from Name [CODE] was not approved by <denier>` (with `: <reason>` when a reason is given, falling back to the Project id when neither name nor code is present, and to the Person id when the denier's Notion name is unavailable) (#687).
- Chat link Approvals (`project link-chat` and `project unlink-chat`) still `requested` 24 hours after they were made now send one reminder in the operator chat (`T6_OPERATOR_IDS`), naming the Project, chat and topic, requester, and Approval ID. The Approval never expires and no second reminder is sent; requests granted or denied within 24 hours send none. Migration 61 (`forward_only=False`) queues reminders for any `requested` `chat link` Approvals already in the database (#688).
- `project links` (CLI `t6 project links CODE`, `POST /v1/project/links`, `Client.project_links`): operator-only read returning a Project's links card — name, code, Notion page URL, Frame.io project URL (from its active `frameio-project` Media location), and every chat link with its chat, topic, topic name (when known), and active/inactive state (`#686`).
- `drive capture` reads the caption habit (spec #693): a leading IN or OUT, then Items on the same line or following lines, an `R: <name>` line for the recipient of an OUT, @tags and Count lines ("48 FD"). The capture result gains `items` (`text`, `state`), `counts` (`count`, `kind`), `recipient`, `tags`, `grade` (`complete`, `thin`, `problem`) and `problem` (`missing_direction`, `missing_recipient` or none). A caption with no IN or OUT, or an OUT without `R:`, is a `problem`; one with no Item and no Count line is `thin`; the rest are `complete`. An edit re-reads the caption. An `R:` line now names the person an OUT is released to (#723).
- `drive inbox` (`POST /v1/drive/inbox`, `Client.drive_inbox`, needs `drives`): the Items of kept Captures waiting on the custodian, newest Capture first, each with `capture`, `item` (its place in the Capture, from 0), `text`, `caption`, `direction`, `recipient`, `photo_reference`, `guesses` (empty until guessing exists) and the post's `chat_id`, `topic_id` and `message_id`. Count lines never appear, and a Capture whose caption has a problem waits for its poster's edit. `drive approve` (`Client.drive_approve`, needs `drives`) settles one Item (`capture`, `item`) with a `choice`: `drive` (a Drive ID in `drive`, or a label or serial in `typed`) appends the Movement, `new` creates the Drive (`label`, default the Item text; optional `serial`) and its Movement, `not_a_drive` closes the Item with no Movement, `none` leaves it waiting. A repeat of the settling call returns the same result; any other choice for a settled Item is refused (`item_settled`). A Movement made from a Capture stores `coordinators`: the Project's T6 Post Coordinator Person IDs (a Contact with no Person stays its Notion page ID) read from the Notion mirror at the move and never refreshed (#724).
- `project crm-links` (CLI `t6 project crm-links CODE`, `POST /v1/project/crm-links`, `Client.project_crm_links`): operator-only read of the CRM Sheet `Log` tab returning a Project's links grouped by kind (`quote`, `billing`, `gmail_thread`; a mail.google.com link is a `gmail_thread` whatever its Kind) in one call. New `t6.crm` package reads the Log by header name, maps rows to Projects by the `t6p_` ID (rows with no or an unknown ID, or no date, are reported, not guessed), gives last contact as the later of the newest Log row and the last stage change (taken through an injected lookup), and lists due `quote` and `billing` reminders. The Sheet is set by `T6_CRM_SHEET_ID`; unset turns CRM reads off. No migration (#711).
- CRM stages (#709, spec #705): a known Person's Notion Status edit to Leads, Negotiations, Proposal Made, Onboarding or Lost is accepted (it was flagged) and recorded in the new append-only `project_stage_history` (migration 62, `forward_only=False`): who, when, from, to, shown in Activity as `crm_stage_changed`. An edit from a stage to In-Progress is accepted as the end of the CRM part, not a `resume`. An unknown editor is still flagged. The worker sends the Status option ID with the edit and `t6 admin snapshot` now records the stage option IDs under `projects` `named_options`, matched ignoring emoji and case, so a renamed option is still found. Onboarding joins the incoming status group. `Project` gains `lead_owner_ids`, `delegate_producer_ids` and `line_producer_ids`.
- The main worker writes each CRM edit of a Lead to the CRM Sheet `History` tab (#713): one row per Notion edit of Status, Lead Owner, Delegate Producer, Line Producer, Prod Coor/Supe or Studio, with Date (Manila), Project, What changed, From, To and By, as names, newest first. Edits are kept in the new append-only `crm_edit_history` (migration 63, `forward_only=False`, unique per Notion event and property, so a replayed event adds no row) and a `crm.history_sync` job rewrites the tab. A Lead's Status edit to a non-CRM status (Standby, Archiving, Airing...) is a row too, From its current stage. Other properties and Projects that are not Leads are ignored. A relation's From is blank when t6 had not seen its earlier value. The `Projects` dropdown now lists open Leads from the CRM stage history (any stage but Lost) and active Projects from Notion Status.
- `lead list` (CLI `t6 lead list`, `POST /v1/lead/list`, `Client.lead_list`, MCP `lead__list`): reader read of the open Leads with stage, Lead Owner, Studio, Delegate Producer, Line Producer, Prod Coor/Supe and days in stage (#709).

- A new Projects page is registered as a Lead when it is created (#710): the main worker handles the `page.created` event by registering the page (out of rotation, no code, a `t6p_` ID, keyed by the event ID so a replay registers once) with no operator card, and sets a blank Status to Leads. The relation names it shows then are the baseline for the History tab's From. A page created with another Status keeps it, and a CRM Status is recorded as its first stage. Pages seen only on an edit are still recorded as review items. New sync-grant route `POST /registry/pages/<page>/register`; no migration. ADR 0001 now says page creation is the explicit registration.

### Changed

- The Telegram Closer list is removed (spec #732, #736): `T6_CLOSER_TELEGRAM_IDS` is no longer read. `concern resolve` and `concern reopen` over the API follow the verb's `coordinator` role only (the rule `closer` is gone). `project notes-history` is readable by Persons with `master_brief` on and the Project's coordinators; everyone else is refused with rule `coordinator`.
- `drive capture` no longer reads the photo or makes Movements. A kept post is `resolved` with its Items open in the Inbox; no Capture becomes an exception any more, and a caption with a problem stays `resolved` until its poster edits it. `place` is no longer read from the caption. Follow-up answers and a Drive given to an exception no longer apply: approve the Item instead (#724).
- The Approval for `project link-chat` and `project unlink-chat` (the Telegram card "Approval: chat link") now names the Project by its Notion name and code before the Project id, for example `Big Show [ABC123] t6p_...: chat -100, topic 12 (Edit)`. The ids stay in the target. The name is read from the Project's Notion page when the preview is made; if it cannot be read, the code (and, without one, only the id) is shown as before. The topic name was already shown when known.

## [0.6.27] - 2026-11-24

The Drive web pages release (spec #665). Going live is now the setting `T6_DRIVE_LIVE=true`, read on start (ADR 0010), and the `drive cutover` verb is removed. Adds movement photos, `drive recycle`, the Contacts picker reads and writes, and the latest movement per Project. It also includes the quiet TRANSMITTAL capture work (spec #659) and fixes for `drive mapping apply` and title rows in the tracker. Schema: migration 60 adds `drive_movement_photos`. The API and the main worker need `T6_DRIVE_PHOTO_DIR` (the `t6_photos` volume, netops #176). Do not set `T6_DRIVE_LIVE` before the cutover on 2026-12-03. Nothing is deployed by this release.

### Added

- `drive capture` reads IN and OUT in any case, followed by a space, colon or dash ("IN: SHELF", "in - table", "OUT: Marco", "Out-Marco"). A post that names a Drive but has no IN or OUT is an exception with reason `missing_direction`. A follow-up answer that starts with IN or OUT supplies or replaces the direction, person and place; other follow-up text is a label or serial. The capture result gains `reason` (`missing_direction`, `unreadable_label`, `no_drive_match`) and `may_ask`, true on the first exception and false once a follow-up answer has been tried (#660).
- `drive capture` with an existing `capture`, new `text` and `edit: true` replaces the caption of a pending or exception capture and reads it again as a new revision, so a fixed caption resolves it. An edit is not the follow-up answer: `may_ask` is unchanged and any follow-up already given is kept. Edits of resolved, undone or ignored captures change nothing and return the current result (#662).
- `drive capture undo` is refused with rule `undo_window` more than one hour after the capture was resolved. The capture result gains `undo_until`, the ISO datetime the window closes, for resolved captures (null otherwise, and null with no limit for captures resolved before the time was recorded) (#662).
- `drive capture` accepts a recording-channel post with no photo (the configured chat and topic are still enforced). If Jev keeps it, it becomes an exception with reason `no_photo` (`may_ask` false), listed by `drive capture list` with photo none, and is never sent to the image model (#661).
- Drive debug topic: with `T6_DRIVE_DEBUG_CHAT_ID` (and `T6_DRIVE_DEBUG_TOPIC_ID`) set, the main worker posts one plain-text message per Capture through the gateway's `/notify` and edits it through `/edit` as steps finish: poster Telegram ID and Person, message link, withheld caption, Jev verdict with match/maybe/no probabilities and model, photo readings and model, parsed direction/person/place, matched Drives, state and reason, follow-up answer, edit, undo and undo window end, per-step latency, errors, and a final marker. `T6_DRIVE_DEBUG=on|off` switches it; unset it is on while practice mode is on. No photo, no buttons; a failed debug call is logged and never changes the Capture. An undo through the API queues a small `drive.capture.debug` job, only once the message exists, so the worker refreshes it (#663).
- Movement photos: `movement photo-add` (JPEG, PNG or WebP, at most 10 MB, one per movement; adding again replaces it), `movement photo-get` and `movement photo-delete` (only the drive custodian or an operator). Files are kept in their own folder, `T6_DRIVE_PHOTO_DIR`, with a pointer in the database (migration 60, not forward-only) and never go to `t6.llm`. `movement list` items carry `photo` (`upload`, `capture` or none). A reload in practice mode removes the photos of the movements it replaces, after it commits (#669).
- `drive recycle`: gives a Drive a new label and Project in one step (preview, then confirm; needs the `drives` permission). It ends the Drive's open Project uses, starts one for the chosen Project with the new label (role master unless given), and keeps the old label in the Drive's remarks. A retired Drive, an unknown Project, a blank label and an unchanged label and Project are refused (#670).
- `contact find`: a short type-ahead list of Contacts (name, Telegram handle) over the Notion mirror, for the Drive web app person picker; needs the `drives` permission, and masks names for a caller that cannot read real names (#668).
- `contact create`: adds a Contact (name, optional Telegram handle and phone) marked "Added from Drives", preview then confirm; a blank name or an existing name is refused (#668).

### Changed

- Jev's transmittal check now runs before the photo read, on the withheld caption and a has-photo flag only (no photo readings). Only an explicit "no" discards the post, without calling the image model; a failure or "maybe" keeps it. Follow-up answers and custodian-picked Drives skip Jev. Prompt tag `drive-transmittal-v1` becomes `drive-transmittal-v2`: a live eval run of v2 is an owner step and must be recorded before the release that contains it. ADR 0009 is amended (#661).
- `drive projects` returns `latest_movement` for each Project: the newest movement on any of its Drives, or none, so the Drive web app can sort Projects by it (#667).
- Going live is the setting `T6_DRIVE_LIVE=true`, read once when the API and the main worker start (ADR 0010). The first start with it on records live mode in the database: Practice is off in every read and reply, the nightly reload is not scheduled, and every reload is refused with rule `cutover`. Nothing is reloaded at start. Live mode is one way: it stays on if the setting is later removed, with a warning in the log (#666).

### Removed

- The `drive cutover` verb (client method `drive_cutover`, CLI and docs). Use `T6_DRIVE_LIVE=true` (#666).

### Fixed

- The tailnet listener takes a request of up to 14.5 MB on `/v1/movement/photo-add`, so a 10 MB photo (about 14 MB in base64) reaches the verb instead of the 1 MB body limit (#669).
- The tracker reader no longer reports a title row above the header row (a row with one filled cell, such as the tracker name on the monthly tabs or the tab name on the archive and swing tabs) as an unreadable row. A stray one-cell row below the header is still reported. The first reload in practice mode listed 14 such title rows as exceptions (#658).
- `drive mapping apply` now works through the API and the `t6` command line: `--file` is a local file that the client uploads, and the preview token no longer depends on the temporary path of the upload, so a confirm matches its preview. `drive mapping propose` takes no output file over the API, reads the two configured Google spreadsheets when no workbook is given, and takes the data sources from `T6_READ_DATA_SOURCES` when none is uploaded. A sheet name that cleans to nothing is skipped by `propose`, and `apply` names it in its refusal (#657).

## [0.6.26] - 2026-11-24

Fixes the Google Sheets read for `drive reload`, the nightly reload and `drive mapping propose` (#654, PR #655). 0.6.25 read the whole sheet grid, which stalled the host on the per-project sheet (hundreds of tabs, millions of empty cells). The read now takes only the cells that hold data and has size and time limits. No schema change. Nothing is deployed by this release.

### Fixed

- The Google Sheets reader for `drive reload`, the nightly reload and the mapping proposal read the whole grid (`includeGridData`). On a sheet with hundreds of tabs and millions of empty cells that returned a response big enough to stall the host. It now reads only the cells that hold data, with `values.batchGet` (15 tabs per request, serial dates), and fails the read when a sheet has more than 3,000,000 cells, takes more than 180 seconds, or a response is larger than 64 MiB. The importer reads a serial number in a date column as a date (#654).

## [0.6.25] - 2026-11-24

Reads and edits for the Drive web app's Projects and Exceptions pages (#649): the Drives of a text-only Project, the list of unresolved captures with their photo, giving a capture a Drive, a Project on a movement correction, and the last reload report. No schema change. Nothing is deployed by this release.

### Added

- Verb `jo draft` (#794, spec #791, operator; `Client.jo_draft`): drafts a Job Order from one line, `<Project Code> <task words>[, for <Name>]`, with no model yet. It resolves the Project, takes the next number (highest in the Project's Job Orders plus one, stepped up while `jo find` shows it taken), finds the assignee's Telegram handle, adds the standing cc, and returns the formatter's text, findings, a number note and a run report (time per step; no JO text or names). Writes nothing and is not on the MCP server. Department, Purpose and the other fields are `(?)` until the Jev and Haiku tickets land. Documented in `docs/api-read-verbs.md`.
- `drive list` takes the text of a text-only Project in `project`, and lists the Drives with an open Assignment to that text, as it does for a registered Project ID (#649).
- `drive capture list` (Drive callers only): captures by state (`exception` by default, or `pending`, `resolved`, `ignored`, `undone`), newest first, each with its text, sender and photo size and type. An ignored capture has no text and no photo. `drive capture photo` (Drive callers only, not an MCP tool) returns the kept photo; no photo goes to any other service (#649).
- `drive capture` with a `capture` takes a `drive` ID (Drive callers only): the custodian gives an unresolved capture a Drive, and it resolves as a normal Movement without a new photo read (#649).
- `movement correct` takes a `project`, a registered Project ID or the text of a text-only Project. The correction takes the movement off the needs-a-Project list and the original entry stays (#649).
- `drive reload report`: the last stored reload report, with its counts, `unmapped_projects`, the rows that could not load (`exception_rows`) and the reload time (`at`). `report` is null before any reload (#649).

## [0.6.24] - 2026-11-24

The Drive web app can search by Project code and show who has each Drive and where it is (#646), and the API gains the Concerns rollout and JO Health (spec #635). The schema moves from 55 to 59 (additive migrations, none forward-only: 0.6.23 still opens it). Breaking: `concern snooze` is gone (see Removed). Nothing is deployed by this release.

### Added

- `drive list` searches Assignment Project codes; `drive list` and `drive get` return the custody-log holder and Place, sharing the existing free-text `office_location` with IN, OUT, movement corrections and `drive edit` (#646).
- Job Orders: the On Hold Status, in the not-started group, so it never counts as processed. `jo list`, `jo get` and `jo find` return `health_name`, one of the six Health values (Closed, Blocked, Delayed, Urgent, Advanced, On Track) read by its words, ignoring emoji; `health_flags` stays until its callers move (#637).
- `project notes-history`: every dated PM Notes line each autoscan read (first seen, last seen, removed), newest first, for Closers (`T6_CLOSER_TELEGRAM_IDS`) and the Project's coordinators. Migration 57 adds `pm_notes_history` and `concern_autoscan_runs`. Not forward-only (#638).
- `concern list` returns a second list, `pending`, in both modes: every Concern with a pending close, with every field of an `--open` item plus `close_by`, `close_by_name`, `close_at`, `close_source` (`close` or `done_line`) and `close_quote`. A Concern with a pending close is only in `pending` (#639).
- The Closer setting decides `concern resolve`: a Person whose Telegram user id is not on `T6_CLOSER_TELEGRAM_IDS` is refused with rule `closer` (#639).
- `person list` items carry `master_brief` (boolean), so the reports app reads it in one call.
- Migration 59 adds `settles_id` to `concern_pending_closes`: a Close's settlement is set on the Concern when the close is applied, and dropped by an Undo.

### Removed

- Concern snooze: the `concern snooze` verb and the `snoozed` state are gone; `/v1/concern/snooze` answers 404. Migration 56 reopens every snoozed Concern and clears its `manual_override`; no row is deleted. Not forward-only (#636).

### Changed

- The autoscan serves a run time that passes during a run instead of skipping it, stores the slot it served, and on the first start after the upgrade runs no scan (it waits for the next 21:00).
- A pending close is applied only for a Project whose lines the run read in full; the others stay pending for the next completed run.
- Undo (`concern reopen` of a Concern with a pending close) is refused with rule `closer` for a Person who is not a Closer. `concern reopen` of a quiet or expired Concern with no pending close opens it with the override again.
- `concern list --raise-at-psr` lists every Concern that is not closed; it no longer filters on snoozed (#636).
- Concern autoscan: runs once a day at `T6_CONCERN_AUTOSCAN_AT` (default 21:00 Manila) instead of on an interval, with one catch-up at start when the last slot was missed; `T6_CONCERN_AUTOSCAN_SECONDS` is gone. Each run archives PM Notes before scanning (#638).
- Closes wait for the next PSR: `concern resolve` and a Done line (the scan's `settles`) record a pending close instead of closing, and no longer schedule a `concern_pm_close` timer (a queued one is acknowledged and does nothing). The Monday 21:00 autoscan applies, at the end of its run, every pending close made before that Monday 08:30 Manila; a failed run applies nothing and the next completed run applies what it left. A continuing line before then is a veto; `concern reopen` on a pending close is Undo. `manual_override` is set only when a Close is applied. Data closes stay immediate. The run log adds `applied=N`. Migration 58 adds `concern_pending_closes` and moves the open week-timer rows into it; `concern_pm_pending` stays, empty, so the previous release still opens the file. Not forward-only (#639).

## [0.6.23] - 2026-11-24

Drives are loaded from the custodian's sheets, and drive movements are recorded from the TRANSMITTAL chat. The schema moves from 50 to 55 (additive migrations, not forward-only: 0.6.22 still opens it). Nothing is deployed by this release; the gateway and the web app follow in their own repositories.

### Added

- The recording channel is chat ID plus topic ID.
- ADR 0009: TRANSMITTAL is a configured recording channel that amends ADR 0007 for one chat, plus the drive glossary terms (#628, part of #615).
- `drive reload`: replaces all Drive data from the per-project sheet in one transaction, keeps each accepted serial's Drive ID across reloads, and writes a reload report (#629).
- `t6.llm` image input and a drive photo-read task that returns labels and maker serials (#630).
- `drive mapping propose` and `drive mapping apply`: a checked mapping from sheet Project names to registered Projects, with unmapped names listed in the report (#631).
- Movement records, tracker loading, `movement list`, `movement correct` and Project counts (#633).
- A Google Sheets source (read-only), a nightly reload at midnight Manila time, practice mode and `drive cutover` (#634).
- `drive overdue` and a daily 08:00 Manila reminder to the configured custodian for T6 Drives out more than 14 days (#641).
- `drive capture`, its resolution job, follow-up labels, `drive capture undo` and the capture result read (#642).
- A Jev filter that ignores TRANSMITTAL posts that are not drive transmittals and keeps nothing from them (#643).

### Fixed

- Frame.io: a share scan stops after a time budget so it cannot hold the worker for minutes (#627).
- Small gaps left after 0.6.8 (#614).

## [0.6.22] - 2026-11-23

The Concern scan stops re-sending lines whose reply is invalid, and drive reads and privacy masking are faster. The schema moves from 49 to 50 (index-only migration, not forward-only: 0.6.21 still opens it).

### Fixed

- Concern scan: a PM Notes line whose LLM reply fails the output schema now counts as a rejected answer, and the line is held after 3 attempts instead of being re-sent on every daily scan (#610, part of #504).

### Changed

- Drive reads: indexes on the Drive child tables (migration 50) and a paginated drive list, so inventory, shipment and drive-get reads avoid full table scans (#609).
- Privacy masking: a faster matcher for registered names (#609).

## [0.6.21] - 2026-11-23

Guest reviewers' names on passphrase shares. No migration: the schema stays at 49.

### Fixed

- Guest names on passphrase shares: the Frame.io worker sends `x-frameio-share-authentication` as base64 of `<share id>:<passphrase>`, the way Frame.io's web app builds it, instead of the guessed unlock call, which does not exist. It also sends the web app's client headers (`apollographql-client-name`, `apollographql-client-version`, `x-gql-op`), without which Frame.io answers PERMISSION_DENIED (#602).

## [0.6.20] - 2026-11-22

The Frame.io review message tags T6's coordinator. No migration: the schema stays at 49.

### Fixed

- The Frame.io review message tags the linked Project's `T6 Post Coordinator`, not `Prod Coor/Supe`: that is the production's post supervisor, a client (#547).

## [0.6.19] - 2026-11-22

Guest reviewers' names in the Frame.io review message, and a longer CLI wait for `concern scan`. No migration: the schema stays at 49.

### Fixed

- The Frame.io worker fetches a share page as `t6-frameio-worker`: Frame.io answered Python's default User-Agent with a bare 403 page, so a guest's name was never read (#545).
- A guest's name now comes from the comments Frame.io's share GraphQL API returns (`GetShareCommentsByAsset`, `owner.name`), unlocked with the share's passphrase from the v4 share object. The unlock call is a best guess until it is captured (#602); any failure keeps "A guest" (#545).
- `t6 concern scan` from the CLI no longer gives up after 10 s with `unavailable: timed out` on a Project with many new PM Notes lines. The CLI now waits 600 s for `concern scan`, and `T6_API_TIMEOUT_SECONDS` sets the wait for every CLI call. A timed-out call names that setting. The API had kept scanning after the CLI left (#596).
- The concern scan log line counts the Projects in rotation it skipped (no coordinator, or notes that could not be read) as `skipped=N` (#596).

## [0.6.18] - 2026-11-22

A patch for the watchdog after the 0.6.17 deploy: `llm run` refused its output schema (rule `masking`) because a Contact's full name is an ordinary word that the schema also holds. No migration: the schema stays at 49.

### Fixed

- In a prompt template, output schema or question (`FIXED_TEXT`), a person's name or alias that is an ordinary word is no longer a name, as for Project names and codes since 0.6.9 (#498). Masking of the input is unchanged.

## [0.6.17] - 2026-11-22

Fewer Notion calls when a Job Order is raised and read back (#512), and planner bitrate fixes. No migration: the schema stays at 48.

### Changed

- `jo.sync` create makes 6 Notion calls instead of 10: the new `JobOrders.insert` creates and checks the row and body without the final full read, and the projection takes JO Status from that row and skips `ensure_body` after its own create (#591).
- `jo get` with a page builds the Job Order from the page it retrieved for the parent check: 2 Notion calls instead of 3 (#592).
- OCF Drive Planner: missing bitrates are filled and unsupported modes dropped (#24).

## [0.6.16] - 2026-11-22

Timeline stamps by code, the Resolve worker, and the bay scanner reader and drift report. Migration 48 takes the schema from 47 to 48 (Timeline stamp state, `replaces` and `resolve_uuid`); it is not forward-only.

### Added

- The Resolve worker: `python -m t6.worker` with `T6_WORKER_QUEUE=resolve` runs `resolve.stamp` jobs on one Mac with Resolve Studio, through the tailnet routes `/v1/resolve/{claim,extend,report,fail}` that only the `resolve` identity may call. It never opens the t6 database. See the README, "Resolve worker" (#581).
- Bay scanner: a read-only reader of a bay's local Resolve disk library (#377), the bay scan report and list verbs, the scan script and the drift report (#376, #379, #380).
- A public camera-specs CSV for the OCF Drive Planner (#24).
- `t6.resolve.timelines.ScriptingTimelines`: the real `TimelineReader` over the Resolve scripting API, and the stamp writer. It writes the `t6t_` marker on a timeline's first frame (or updates it to re-stamp a duplicate), reads it back and saves; it refuses a timeline with a different stamp or a stamp already on another timeline, and gives a reason when the project cannot be loaded. It closes each project it loads and restores the current database (#580). The Resolve worker exits 2 when `DaVinciResolveScript` cannot be imported, including when it cannot load `fusionscript`.
- Verb `timeline restamp <project> <timeline> --stamp <t6t_>` (staff, previewed): the duplicate of a Timeline gets a new `t6t_` ID, is recorded as a pending Timeline and a `resolve.stamp` job (with `replaces`) re-stamps it (#582).

### Changed

- ADR 0002 rule 10 allows one Resolve write: the Resolve worker writes the `t6t_` stamp marker on a timeline's first frame, so stamping is no longer manual (#578).
- `timeline link` stamps by code: confirm records the Timeline `pending` and queues one `resolve.stamp` job in the same transaction (a retried confirm queues nothing more); the job's result marks it `stamped` or `failed` with the reason, and linking a failed Timeline again queues it again (without `--stamp` it keeps the failed Timeline's stamp, found by label; a new name becomes its label, in Audit; a failed re-stamp still replaces the duplicated stamp). A job is tried once: a worker that stops mid-job leaves it dead when its lease runs out, and its Timeline failed. `timeline restamp` also refuses the canonical Timeline by the Resolve unique id its stamp was verified on (the worker checks it again), a Project that is not a T6 Project ID and an inactive Resolve project. `timeline list` shows `stamp_state` and `stamp_reason`. Project Start's manual step is now "Resolve timelines" (create them by hand; `timeline link` writes the stamp). Migration 48 adds the stamp state, `replaces` and `resolve_uuid` to `timelines`; rows linked before count as `stamped`. It is not forward-only (#582).

## [0.6.15] - 2026-11-22

The Notion mirror, one privacy registry, human-only Concern snooze, no more Notion-edit pings, Frame.io review details and Drive catalog snapshots. Migration 47 takes the schema from 46 to 47 (Drive `qr_code` and the catalog snapshot tables); it is not forward-only.

### Added

- A local SQLite WAL mirror shared by the Notion readers, with per-read freshness `mirror` or `live` (#511).
- One `privacy_registry.json` for masked reads and LLM calls (#538). A new or changed Project rebuilds it by itself: applying a Project start, and registering or changing a Project, queue a `privacy_registry.rebuild` job with no name in it; the main worker rebuilds the file when it has `T6_NOTION_TOKEN`, `T6_READ_PRIVACY_REGISTRY` and `T6_READ_DATA_SOURCES` (#539). The file is written with mode 0600 (#534).
- **Start Project** on the operator `/project` card (#540). An operator can queue a Project Start for a Project, check its plan and confirm it, which requests the `project start` Approval and offers its card. Operator only; see `docs/operator-actions.md`.
- `llm run` routes one provider and API key per task tag (#541); a multi-turn skill loop with a privacy airlock in `t6.llm.run` (#524), and configured skills on `LLMService` and `/v1/llm/run` (#525).
- Verb `concern snooze`, for human operators only: it refuses the automatic actor, services and non-operators (#543).
- Deadlines: "tomorrow" resolves to the end of shift, or 23:59 when no shift is known (#544).
- Frame.io review messages show the comment timecode and the clip's total timecode (#546), a guest reviewer's name read from the public share page when the comment has no owner (#545; best effort, falls back to "A guest"), and end with the `@handle` of the linked Project's `Prod Coor/Supe` read from the Notion mirror (#547).
- Drives carry `office_location` and a unique `qr_code`; `drive find` takes `qr_code` and `drive list` takes `office_location` (#549). Every Drive's `version` changes once on this release.
- Drive catalog snapshots: `drive catalog-snapshot` records a dated scan as the changes since the last one; reads `drive catalog-snapshots`, `catalog-diff` and `catalog-at` (#549). The request limit is 16 MB for `POST /v1/drive/catalog-snapshot` on the tailnet listener only; every other path keeps 1 MB.

### Changed

- Concerns no longer go quiet or expire on a timer; `concern_silence` jobs are no longer scheduled, and old ones change nothing (#543).
- `concern list --raise-at-psr` lists every Concern that is neither closed nor snoozed, oldest evidence first, with `evidence_at`; the `label` field is gone (#555). Rows an older release left `quiet` or `expired` are listed as open.
- Flagged Notion edits to Job Orders and Projects no longer message the operators, and unbound Notion pages are no longer offered to the operator chat; the review item, audit, activity and last-seen state are kept, and queued `notion.state_flagged` jobs drain without a message (#548).
- PM-notes LLM scanning is separate from the deterministic `ConcernStore` (#542); timeline link, project start and transcript confirm run on verbflow (#561); one Notion names builder and one Identities protocol (#560).

### Fixed

- A refused write verb no longer drops the sync intents queued with it (#562).

## [0.6.14] - 2026-11-21

Bays name matching: `Deco 203` is no longer confused with `Deco 202`. No migration: the schema stays at 46.

### Fixed

- `machine sync` and `machine edit` no longer treat `Deco 203` as `Deco 202`: a row with exactly the machine's name (case and spaces folded) now wins, and ARD's `-NNN` suffix is ignored only when no row has the exact name. Found by the live `machine edit` test on 0.6.13, where every `Deco NNN` row matched every other.

## [0.6.13] - 2026-11-20

`machine edit` edits approved Bays properties (#531). No migration: the schema stays at 46.

### Added

- Verb `machine edit` and permission `bays_edit` (#531). It edits the Bays properties on an owner-approved list (LAN IP Address, Hostname, Device UIID, Has Paragon, Adobe email, Username, Avid System ID, Avid Activation ID, OS Version, Paragon License) with preview, then confirm. A property not on the list or a value of the wrong type fails the whole call; a blank or left-out value means no change; nothing is cleared; no row is created. Each applied row is audited as `machine_edit` with old and new values. `bays_edit` allows `machine edit` and nothing else. Typed client method `machine_edit`, and `t6.fleet.Fleet.edit`.

## [0.6.12] - 2026-11-19

The T6 Notion integration can edit without a bound Person (#509). No migration: the schema stays at 46.

### Fixed

- Notion edits made by the T6 Notion integration no longer need a bound Person (#509).

## [0.6.11] - 2026-11-19

The Concern scan stops flooding `llm run` (#504). No migration: the schema stays at 46.

### Changed

- The automatic PM Notes scan (`T6_CONCERN_AUTOSCAN`) runs once a day by default instead of every 15 minutes (`T6_CONCERN_AUTOSCAN_SECONDS` now defaults to `86400`); the first scan still runs at start (#504).
- A scan stops at the first `llm run` refusal and logs one counts-only line with the rule (`t6.server: concern scan stopped: llm run refused rule=...`). `concern scan` returns that refusal. Before, every PM Notes line was sent again on every scan: on Sixto 51k refused calls in two days (#504).
- The audit row of a refused `llm run` holds `refused_rule` and `failure` (fixed words, never text), so a refusal can be traced from the data (#504).

## [0.6.10] - 2026-11-19

A patch for the registry lock on Sixto (#502). Migration 46 takes the schema from 45 to 46; it is not forward-only, so the 0.6.9 image still opens the database.

### Fixed

- Opening a registry no longer holds the write lock for minutes on a large audit history (#502). Every open copies audit rows that have no activity row into `activity`, and its check scanned the whole `activity` table once per audit row, so each open took time quadratic in history and the API, `/health` and other workers waited on `database is locked`. Registry migration 46 adds the index `activity_by_audit` on `activity (audit_id)`; it only adds an index, so the previous release still opens the file. An index of that name made by hand before the upgrade is kept.

## [0.6.9] - 2026-11-17

A patch for the watchdog switch: `llm run` refused every watchdog extraction with rule `masking` because the template and schema held a Project name or code that is an ordinary word (#498). No migration: the schema stays at 45.

### Added

- `llm run` takes `dry_run: true` (#498): every check before the provider call runs, then the verb returns `done` with `output: null` and `dry_run: true`, and nothing is sent. A refusal is the same as a real call's. The audit record holds `dry_run: true`. An app calls it at start to prove its template and schema pass against the live registry.

### Changed

- The prompt template and output schema of `llm run`, and the question, criteria and state keys of `llm decide`, no longer refuse a registered name that is an ordinary word or a trivial term (a Project name under four letters or a plain Project word, a code or alias of one character), in any case. A name that is no ordinary word is still refused.
- A masking refusal says which part it came from, for example `Unresolved registered names in the output schema`, and never the word.
- Privacy: the `names` preset now leaves a Project name that is an ordinary word readable and hides an ordinary-word Project code only as written, capitalised or in capitals (what `strict` does for those two cases). The provider of `llm run`, `llm filter` and `llm decide` can now read ordinary-word Project names and codes that `names` used to hide. Person names, aliases, handles and IDs are unchanged, and masked reads still hide every registered name.
- `llm run` callers inside t6 with `masking_preset='names'` (transcribe translate, concern tasks) and the library defaults `t6.privacy.NAMES`, `Session` and `pseudonymize` are affected by this relaxation.
- `llm decide` also checks the state keys and the criteria keys, and `llm filter` names the part in its masking refusal (`... in the message`).

## [0.6.8] - 2026-11-17

One round of fixes for what the live checks and the reviews of 0.6.5 to 0.6.7 found. No migration: the schema stays at 45.

### Added

- Verb `text withhold` (#486, reader): up to 200 texts come back in order with labelled credential values replaced by the placeholder. An app calls it before it shows message text outside the chat it came from. Nothing is stored.
- `Client(require_unmasked=True)` (#488): the client sends `X-T6-Require-Unmasked`, and the API refuses every call with rule `unmasked` when the caller has neither `operator` nor the `unmasked` grant. For a caller that must never pass masked names on.
- `jo list`, `jo get` and `jo find` return `done` beside `status_group` and `active` (#477).
- Verb `bay list` (#421, reader): each Bay ID with the page ID of its Notion row.
- `deliverable edit` takes `--due` and `--air` and sets each when the Deliverable has none (#420). A date that is already set is moved with `deliverable delay`, as before.
- Verbs `queue failed` and `queue dismiss` (#414, operator): a failed internal job is dismissed with a reason and is never run again. For the webhook queue file on the edge host: `t6 admin queue failed` and `t6 admin queue dismiss`.
- One request log line for each API request (#373): time, identity, verb, outcome and duration, with no input, result, name or secret. The format is in `docs/deployment.md`.
- Masked reads load the client-name file again when it changes, with no restart (#369). `t6 health` shows the list under `api.privacy_registry`.
- `t6 health` shows `api.data_gaps.projects_without_name`: the count and page IDs of Projects with a blank name (#425). It does not fail the check.
- The image installs the `drives` extra, so the workbook import runs in the image (#417).

### Changed

- `approval request`, `project link-chat` and `project unlink-chat` reuse the open Approval of the same caller and input (#418). A retry makes no second Approval and no second operator card.
- A Package for the client ends at handoff (#422). `package accept` and `package reject` refuse it and say why.
- Every Drive read runs in one database transaction (t6-drives #19). `drive list` with 2,100 Drives went from 4.7 s to 0.6 s on a local file.
- `media migrate` with no External Links source refuses with rule `config` and says so (#424).

### Fixed

- `project hold` and `project resume` write the team's own Status option and never make a new one (#452). No match, or two, writes nothing and fails the job with the reason. `schema-check` reports `status_duplicates`.
- `llm run` with `masking_preset: strict` gives the withheld IDs back in the reply (#475).
- A Frame.io link made another way closes the pending "needs a show" operator card (#419).
- The abang relay asks a Person of kind `freelancer` as well as `vendor`. Since 0.6.7 a Contact can be made as a freelancer (#463), and `/abang` and `abang request` refused that Person.

## [0.6.7] - 2026-11-17

The second stage of moving the apps onto the t6 API (#426): every rule an app still applied itself is now answered by a verb, so an app imports only `t6.client` and the types in `t6.verbs`. Two migrations: the schema goes from 43 to 45. Neither is forward-only, so 0.6.6 can still open the file; take a backup first.

### Added

- `jo raise` for an app (#443, #459): the fields come as JSON, with no file upload over HTTP. With `message` (the header text, deadline text, post time, chat and message IDs, assignees, Project, Department text and number text) the API applies the Job Order rules itself and the preview returns the name, number, Department, deadline with its source and findings, the Telegram Key and the duplicate key. `no_project` raises a Job Order with no Project; `jo list` takes a `no_project` filter. `jo_id` is `null` in the preview and set at confirm. `T6_DEPARTMENT_ALIASES` (a JSON object) is merged over the default Department aliases.
- `llm run` (#444, #446): `examples` for few-shot turns, a `failure` class and `retry_after` on a refusal, the inputs the reports tasks need, and `provider_min_retention`, a map from a provider name to the lowest retention it may have. A provider with no entry keeps the zero-retention rule.
- Verb `llm decide` (#445, role `llm`): the Decisions provider answers match, maybe or no, with probabilities, for each candidate. Config key `decisions` (url, model, retention, `api_key_env`); its retention floor is the `decisions` entry of `provider_min_retention`. Names are masked.
- Verb `llm filter` (#474, role `llm`): one message is checked against a named filter rule and the answer is `pass`, `drop` or `unsure`. The rule text lives in t6-core; `job_order` is the first rule. Thresholds are pass at 0.5 and drop at 0.9, pass wins, and the optional config key `filters` overrides them per rule. The verdict is advice: on a refusal the caller goes on.
- Meeting Notes write verbs `meeting-notes create`, `append`, `trash` and `mark-sent`, and permission `minutes` (#447). `meeting-notes list` takes `latest`, `before` and `include_body`. The replies are masked for a caller without `unmasked` (#477).
- `person find` takes `mentions` (up to 50 at once), `suggest` and `prefer_telegram`; `person list` filters on T6 ID, `registered` and `kind` (#449, #450, #460).
- Person kind `freelancer`, beside staff, client and vendor (#463).
- `project resolve` takes `in_text` and finds a Project Code inside a text (#451).
- Verb `deliverable candidates` (reader): every Deliverable page of a Project (#441). Real names need `unmasked`.
- Reads return both ends of a date range, every related Project (`project_ids`), `prod_coor_supe_ids`, the time zone, `notion_project_code`, and the rule results an app needs: `status_key`, `status_group`, `active`, `health_flags`, `health_missing` and `health_rank` (#457, #458, #460). The Health results read the `Project Health` select (#479). `project flags` returns the date flags of one Project, or of several in one call with `projects` (#479). `jo get` returns the rule results before the Notion page exists (#477).
- One Concern list (#448): a Concern holds the brief text (`text`), a `source` and a nullable owner, and `closed_at`. `concern raise` and the PM Notes scan refuse a second open Concern with the same text on a Project (rule `duplicate`).
- Verb `concern observe` (#454, role `coordinator`): an app hands over the findings of one run and the API answers which are new, known or not seen, the open Concerns of each Project with their age, and what was closed since the last run. A run closes nothing unless the server has `T6_CONCERN_OBSERVE_CLOSES=1`.
- Verb `concern counts` (#455, reader): for each run date, how many Concerns were listed, sent, new and closed, their ages and sources. `concern record-message` takes `brief_date`.
- `t6 admin consumer-check` rule `t6-import` (#461): an app may import `t6.client` and `t6.verbs` and nothing else from the package.

### Changed

- Migration 44 rebuilds `concerns` (nullable owner, `text`, `source`, `text_key`, `closed_at`) and sets the source of old rows from how they were made. Migration 45 adds `concern_listings` and `brief_date`.
- `concern get` is masked for a caller without `unmasked`, like `concern list`.
- `llm run`'s `allow_projects` refuses a Project whose name or code is also a registered person (#477).

### Fixed

- Three read fixes (#458): a blank Health, the zone of a date, and the Project Code read from Notion.
- `concern observe` lists a closed Concern once, and stores `run_date` in ISO form (#477).

## [0.6.6] - 2026-11-16

The first stage of moving the apps onto the t6 API (#426): the gaps that stop the gateway, munki, the watchdog and reports from reading and writing through the API with no change for staff. No migration: the schema stays at 43.

### Added

- Permission `unmasked` (#429): a caller that holds it reads real client names in typed reads, and gets nothing else. A service gets it through `T6_API_SERVICE_PERMISSIONS`, for example `{"reports":["unmasked"]}`. The `mcp` service stays masked.
- Verbs `machine list` and `machine sync`, and permission `fleet` (#432). `machine list` (reader) returns the Bays rows in Notion as Machines with their fleet facts. `machine sync` (fleet) previews each Machine's matched row and each fact's old and new value, then writes on confirm. `fleet` allows `machine sync` and nothing else. Typed client methods `machine_list` and `machine_sync`.
- `t6 admin privacy-registry` (#433) builds the client-name file for masked reads from the Studios and Projects in Notion. It runs in the API container. The data-sources file needs a `studios` key.
- `departments` takes `include_misc` (CLI `--include-misc`) and then also returns MISC (#431).
- `project list` and `project get` return `project_health`, the `Project Health` select (#431). `health` is unchanged.
- `studio notices` returns `runs`, the description as text runs with a bold flag (#431).

### Changed

- `person set-telegram` on the API writes the Telegram ID to the Person's Notion Contact first, then the registry (#430), so a read of the Contact sees the write. A rejected Notion write answers `Refused` with rule `notion`; an unconfirmed one answers `Ambiguous`. In both cases the registry is not changed.
- `t6 admin consumer-check` also flags the credential names `NOTION_API_KEY` and `NOTION_TOKEN` (#427).
- `t6 departments` and `t6 person get` accept `--data-sources` and ignore it; the flag will be removed in a later release (#428).

### Removed

- The handlers of `person get` and `departments` that read Notion from the CLI process (#428). Both verbs are answered by the API only, as they already were in production.

## [0.6.5] - 2026-11-16

The MCP server gets a start command and a timeout setting, from the live MCP check on 0.6.4. No migration: the schema stays at 43.

### Added

- `t6 mcp` runs the read-only MCP server on stdio, the same server as `python -m t6.mcp` (#413); `docs/deployment.md` has an "MCP server" section with the settings, the `mcp` service binding and an example client entry.

### Fixed

- The MCP server's API client waits `T6_MCP_TIMEOUT_SECONDS` (default 60, not a fixed 10 s) so a slow read such as the unfiltered Project list is no longer cut off (#413); a value that is not a positive number stops the start, and a call that still times out returns `Unavailable` naming that setting. `Client()` elsewhere keeps 10 s.

## [0.6.4] - 2026-11-16

One fix from round 2 of the live test: a version stack made in Frame.io no longer leaves a failed job. No migration: the schema stays at 43.

### Fixed

- A `file.versioned` event that names a version stack no longer ends the `frameio.file_versioned` job failed with a 502 (#410): the Frame.io worker's `GET /frameio/files/<id>/location` answers a stack ID with the stack's folder, the stack and its `file_ids`, and the main worker records a Version with the stack for each file in a Deliverable's T6 folder that has none, and fills the stack on a Version that has none. An ID that is neither a file nor a stack ends the job as ignored.

## [0.6.3] - 2026-11-16

Fixes from the live test of 2026-11-16, and the `/project` card the owner asked for: a new Project is set up on one card, a tap is answered within about a second, the Frame.io review timer works with the VPS edge, a refused chat command gets an answer, and the Resolve reader uses the real tables. No migration: the schema stays at 43.

### Added

- `t6 admin drive import WORKBOOK` can apply the previewed import into the t6 database (#391): the preview report gains a `digest` (SHA-256 over the workbook, the `--log-sheet` and the `--projects` files given), and `--apply --preview FILE --actor NAME [--registry-db FILE]` writes the Drives, Assignments, custody events and exceptions only when the files still have that digest, then prints the counts written. A Project counts as resolved only when its Notion page is bound in the registry; any other name becomes an `unresolved project` exception. A second apply adds nothing. `--swing` is unchanged.

### Changed

- `/project` is quicker to use (#406): **New Project** on a New Projects page card now keeps the same card and asks for the code (`/project CODE` sets it and puts the Project in rotation; **Keep out of rotation, no code** closes it), and `/project TEXT` with no card waiting opens the Project whose code is TEXT or lists the Projects whose code contains TEXT or (from four characters) whose T6 ID ends with it, replacing the "No Project is waiting for a code" line.

### Fixed

- A refused `/link`, `/unlink` or `/abang` command now gets one short reply in its chat and topic (#400): the usage line, the verb's refusal reason, the coordinator-only line, or `No Person matches that mention.`. The API queues a `chat.reply` job per pushed command (a retried push queues one), and the main worker sends it when `T6_GATEWAY_URL` and `T6_GATEWAY_SECRET` are set; without them the job waits unclaimed. The answer to the gateway stays `rejected`.
- The main worker looks at the internal job table every 0.25 s while it waits for the next poll (#402), so an operator card changes within about a second of a tap, not 0.5 to 5 s later; the remote queue is still asked once per `T6_WORKER_POLL_SECONDS`.
- The Resolve project server reader uses the real tables (#394): `SM_Project` and `SM_ProjectFolder`, a project's folder from its `Folder` column, every named folder (including top-level ones) in the folder path, and one verified layout for Resolve majors 17 to 20 that `schema_for` matches on the major of the version (so `18.1.4` works).
- Review timers work with the VPS edge (#398): in edge mode the tailnet listener also serves `POST /review/timers` (same grant check, same queue file), so the Frame.io worker, which reaches only the queue server, no longer fails every `frameio.resolve_comment` job with `queue answered 404`. `/tap`, `/registry/*` and `/operator/*` still answer 404 on the edge. The `frameio.review_done` job is claimed from the queue server's `main` queue.
- `docs/operator-actions.md` rollout: the API listener accepts a pushed tap only from a secret bound to `gateway` in `T6_API_SECRETS` with `X-Telegram-User-Id` equal to `from.id`; the text no longer suggests `T6_TAP_SECRET` is enough (found live on 2026-11-16).
- A tap on an operator card that core has not yet confirmed as sent is carried out at once when it names its chat and `message_id`, instead of waiting about 35 s for the gateway's retries after a 503 `card_not_confirmed`, and the card is edited to its new text at once (#399).

## [0.6.2] - 2026-11-16

The owner's decisions of 2026-11-16: Drive custody verbs refuse a step that cannot follow the last one, the Drive verbs carry what the Drive web app needs, `project start` waits for its Approval, and a Deliverable can be edited. Two migrations: the schema goes from 41 to 43 (`drive_shipment_facts`, `project_starts`). Neither is forward-only, so 0.6.1 still opens the database.

### Added

- `deliverable edit` (#383): change the code or the episode of a Deliverable after it is defined (`operator`, preview and confirm, safe to repeat with the same idempotency key). A code may repeat inside a Project. Naming the current values is Done and writes nothing; a change writes Audit and Activity and queues the Notion sync, which now also writes the Deliverable code to the page name. The Frame.io folder keeps its old name. `project start` keeps its own rule.
- `t6.client.APIError` carries the HTTP status as `status` (#370), so a client can tell 5xx from 4xx without reading the message. It is None for an error raised before a request was made.
- `drive edit` changes every Drive fact (#370): description, brand, model, capacity, format, owner, ownership, purchase date, warranty and remarks, with the rules of `drive add`; a blank value clears. `drive get`, `drive list` and `drive find` return a `version` (a digest of the Drive's facts), and `drive edit` takes an optional `expected_version`, refused with rule `drive_changed` at preview and at confirm when it is not current. The `DriveStore` gains `set_facts`.
- `drive assign` takes `remarks`, stored on the Assignment and shown by `drive get` (#370).
- `drive unassign` ends an Assignment by its number alone (#370): `project` is optional when `assignment` is given, so an Assignment whose Project is text only (a workbook import) can be ended. Without `assignment`, `project` is still required.
- `drive list` carries each Drive's open Assignments (#370) as `open_assignments`: number, label, Project ID or text, role, start and holder (with the end, remarks and return date `drive get` shows), so the inventory needs no `drive get` per row.
- A shipment keeps the Drives' facts as they were at release (#370). `drive release` stores each Drive's facts, and `drive shipment` returns those, not the current ones; for a shipment made before this change it returns the current facts and `facts_at_release` is false. `drive release` also takes an optional `reason` (stored on the released events) and an optional free-text `recipient` (the person who took the Drives, stored on the shipment and shown by `drive shipment`). Migration 42 adds the `drive_shipment_facts` table (append-only); the `DriveStore` gains `shipment_facts`, and `release_shipment` takes `reason` and `recipient`.
- `t6 admin bay migrate --type OPTION` registers only the Notion Bays rows whose `Type` holds that option (#386). The Notion Bays database also holds machines that are not Bays; without `--type` every row is a Bay, as before.

### Changed

- Drive custody verbs refuse a step that cannot follow the last one (#378): `drive receive` is refused for a Drive in custody or retired, `drive release` for one released or retired (the whole release, naming every such Drive), `drive return` unless the Drive is released, and `drive retire` for one already retired. The refusal has rule `custody`, comes at preview and again at confirm in the write transaction, and names the Drive and its status. A retired Drive can no longer be received or returned through the verbs.
- `project start` waits for its Approval (#382): confirm only requests the Approval (gate `project start`) and stores the Start as waiting (`project_starts`, schema 43); it asks Frame.io for nothing and writes no Deliverable, Media location or Booking. Granting the Approval (`approval grant`, also the operator card) queues a `project_start.apply` job on the main queue; the main worker builds the plan again, then applies the Frame.io step and the t6 steps under the same derived keys, as the Person who confirmed. A changed plan, a refused step or a Frame.io failure records the Start as `failed` with the reason (Audit and Activity), and confirming again with the same key and token applies it again with no second Approval. A denied Approval ends the Start (Activity records the reason) and no longer blocks a new Start, and neither does a failed Start that applied no step (its granted Approval cannot be denied); while a Start waits, another is refused with rule `project_started`. The job result read and a retried confirm return the state: `waiting_for_approval`, `applying`, `applied`, `denied` or `failed`. The main worker needs no new setting: it asks the Frame.io worker through the `frameio` queue with its own grant. A Start that finished before this change is still read as started.

### Fixed

- `drive exceptions` on a server without the `drives` extra (#371): the read reached the workbook importer, which imported `openpyxl` when it loaded, so the request crashed on the image. The importer now imports `openpyxl` only when it opens a workbook.

## [0.6.1] - 2026-11-16

Drive reads and inventory verbs over the API, for the Drive web app, and one fix found in the live checks of 0.6.0. No migration: the schema stays at 41.

### Added

- Drive reads and inventory verbs (#365): `drive list` (text, exact serial, needs review, Project with an open Assignment and status filters), `drive get`, `drive find`, `drive shipments`, `drive shipment` and `drive exceptions`, all read only and MCP tools, and `drive add`, `drive edit` and `drive promote-serial` with the `drives` permission. The `DriveStore` gains `list_drives`, `list_shipments`, `drive_deliveries`, `set_label` and `set_form_factor`.

### Fixed

- Frame.io file location and versions of a file in a plain folder (#366): Frame.io answers 422, not 404, when a folder ID is asked for as a version stack. The reads now take both to mean the file is in no stack, so the read API answers 200 with no stack instead of 502.

## [0.6.0] - 2026-11-16

Phase 3 of the t6-core shape (#178) and transcription (#180): Bays, Media locations, Drives, Timelines, Project Start, Google Calendar, MCP and Transcripts. Released by #279.

### Added

- Bays and Bookings in t6: `bay book`, `booking move`, `extend`, `cancel`, `get` and `list`, with overlap refused unless forced, and `admin bay migrate` for the Notion Bays rows (#255).
- Google Calendar: every Booking change writes its event to the Bay calendar (#260). A change made in Google Calendar runs through the booking rules, and a clash is reverted with a note (#270). Who can edit a Bay calendar follows the `bookings` permission, with a daily reconcile (#271). `t6 admin calendar resync` queues a sync for every Booking that is not cancelled and has not ended (#361).
- Media locations: `media link`, `unlink` and `list`, and `admin media migrate` for the Notion External Links database (#256). Frame.io reads, Resolve `map_projects`, Instagantt linking and the review message read them instead of External Links (#261).
- Frame.io project links: `frameio project link` and `unlink`, open to any staff Person, with one Frame.io project for one Project (#262).
- The Drive store on the t6 database, with custody events that are append-only, an exception queue and source rows (#257). Drive verbs: `drive receive`, `release`, `return`, `retire`, `assign` and `unassign` (#264).
- Swing Drives: `swing assign`, `unassign`, `return` and `overdue`, an optional return date, and `t6 admin drive import --swing` for the Notion Swing Drives database (#273).
- Transcripts: the Transcript entity and `transcript create` (#210), `transcript speakers` (#211), `transcript translate` with eval cases (#212) and `transcript get`. The transcribe worker reads only inside the NAS shares in `T6_TRANSCRIBE_SHARES` (#356). Translate is off by default (see below).
- Versions are recorded from Frame.io `file.versioned` and upload events (#265). The main worker finds the file's folder through the new Frame.io read route `GET /frameio/files/<id>/location` and `FrameioReader.file_location`, and needs `T6_FRAMEIO_READ_URL` and `T6_FRAMEIO_READ_SECRET`; without them that handler is off and the start-up log says so (#360).
- Timelines: `timeline link` and `timeline list`, with the stamp written by hand in Resolve (#266).
- `project start` (#267): one verb with a previewed plan, a preview by job. The main worker builds the plan (it needs `T6_PREVIEW_SIGNING_KEY` and `T6_NOTION_TOKEN`); confirm creates the Approval (new gate `project start`), the Deliverables with the milestone template of the Project Type, the Media locations and the initial Bookings once each. The plan lists the manual steps (NAS folders, the Resolve project, the Resolve timelines with their stamps) and Activity records them. Confirm also creates the Frame.io project and a folder per Deliverable through the `frameio` queue (#275).
- Unlinked Frame.io activity and the Link Frame.io project button (#272). Review activity on a Frame.io project no show holds is held in the t6 database (migration 41) and one operator card per Frame.io project asks a coordinator for the show; tapping it runs `frameio project link` and the held activity is released once, also when the project is linked another way. The `/project` card gets Link Frame.io project for any active staff Person; the API needs `T6_FRAMEIO_READ_URL` and `T6_FRAMEIO_READ_SECRET` for it. New allowed-tapper rule `role:staff`.
- Derived reads `deliverable bangko`, `hand-to-mouth` and `sabit` (#268).
- A read-only MCP server on the t6 API, `python -m t6.mcp`, with one tool for each read-only verb: 37 in all (#258).
- `t6 health` reports `waiting_jobs`: due jobs that nothing has taken for more than 15 minutes, and dead internal jobs (#359, #361).
- Optional extras `google` (adds `cryptography`) and `lookup` are installed in the container image (#359).

### Changed

- Frame.io reads, Resolve `map_projects`, Instagantt linking and the review message read Media locations (by kind and role) instead of the Notion External Links database (#261). The briefing feed writes nothing to Notion: no share-link rows, no Last Activity stamps; a live share is `active`.
- `external-link find` is answered from Media locations; its `page_id` is the Media location ID.
- The Frame.io worker's briefing feed reads Media locations from the t6 API on Sixto: it needs `T6_API_URL` and `T6_REGISTRY_READ_SECRET` (the API's read-only registry grant), both or neither; it no longer uses `T6_SERVER_URL` or `T6_WORKER_SECRET` for this. The `frameio` queue grant gets no registry read. `T6_NOTION_EXTERNAL_LINKS_DATA_SOURCE` is no longer read by any worker.
- The main worker reads Media locations for the review message from the t6 database when `T6_DATABASE` is set (the queue server it polls is the VPS edge and has no registry); HTTP only without `T6_DATABASE`.
- New Media location kind `instagantt-project` (ref = the Instagantt project ID as exported, one Project at a time). Instagantt linking reads it, `external-link find` maps Instagantt rows to it and the External Links migration imports active Instagantt rows as it. Kind `timeline` stays for `t6t_` Timelines only.
- The main worker reaches the registry through the t6 API at `T6_API_URL`; `T6_SERVER_URL` carries queue calls only. The jobs the API starts itself go to the internal job table in the t6 database (#358).
- Workers claim only the job kinds they have a handler for: `/queue/claim` takes `kinds`. A job a worker cannot run stays queued until one that can starts (#361).
- A job whose lease ran out with all its tries used is marked dead at once, also when no worker polls (#361).
- The Deliverables T6 ID property ID is in the schema snapshot and the generated model, so `deliverable.sync` no longer refuses for a missing ID (#227, #353).
- When the main worker has `T6_DATABASE` set (the production setup), review messages for a Frame.io project with no link are held until it is linked, instead of going to the default review chat (#272). Without it the message still goes to the default review chat.
- Drive verbs use the Drive store; a duplicate Assignment is refused (#359).

### Removed

- `t6.notion.external_links`. Only the migration's one-off row read remains, in `t6.media_migration`.
- `UnwiredReader` in the Frame.io reads (#360).

### Fixed

- Delivery share views are recorded by the main worker, because the Frame.io worker cannot open the t6 database (#354, #355).
- Transcript runs resume, a failed run unblocks the Transcript, confirms are idempotent and refusals say why; translate keeps unlabelled colon lines and records failures; dead runs are swept on checks (#357, #359).
- The MCP server stays read-only, reports the package version and masks by caller (#357).
- A Media location deactivated by hand goes to review in the migration; the Frame.io project retry is safe (#357, #359).
- The booking sync handler, the real Google Calendar adapter and the event content (#359). Calendar deletes after a Bay change, a token change at start, sharing lookups and non-user writers (#361).
- Project Start retries and the release of held Frame.io activity; a begun Start keeps its own Approval (#361).
- One kasado rule for `package get` and the floor reads, and bangko reads the delivery Package only (#361).
- Swing import follows the live Swing Drives schema (#273).

### Off by default

- `transcript translate`. The API returns Refused (`translate_disabled`) until `T6_TRANSCRIPT_TRANSLATE=true` is set on it. It stays off until the live run (#213) is recorded.

### Upgrade notes

1. Back up the t6 database before upgrading. Migrations 33 to 41 run on open; none is forward-only.
2. Deploy the queue server (VPS) before the workers. Workers now claim by job kind: `/queue/claim` takes `kinds`.
3. The main worker needs `T6_API_URL` when `T6_DATABASE` is set. `T6_SERVER_URL` stays for queue calls only. Without `T6_API_URL` the worker refuses to start.
4. The API needs `T6_FRAMEIO_QUEUE_URL` and `T6_FRAMEIO_QUEUE_SECRET` for Project Start, which creates the Frame.io project through the `frameio` queue. The Frame.io worker needs `T6_FRAMEIO_ACCOUNT_ID` only when the sign-in sees more than one Frame.io account, and `T6_FRAMEIO_WORKSPACE_ID` only when the account has more than one workspace. The Frame.io sign-in must be allowed to create projects and folders.
5. When the main worker has `T6_DATABASE` set (the production setup), review messages for a Frame.io project with no link are held until it is linked. Without it the message still goes to the default review chat. Link the active Frame.io projects right after the upgrade (`frameio project link`, the operator card, or the Link button on `/project`).
6. The MCP server is new (`python -m t6.mcp`). It lists the 37 read-only verbs. Its output is masked for the `mcp` service and for any caller that is not an operator.
7. `t6 health` reports due jobs waiting over 15 minutes.
8. The image now has the `google` and `lookup` extras. To give the Bookings that already exist their calendar events when the calendar goes live, run `t6 admin calendar resync`. `t6 admin drive import --swing` imports the Notion Swing Drives database once.
9. The Deliverables T6 ID property is in the snapshot (#353), so step 4 of the 0.5.0 go-live list is done.

### t6 database migrations

Migrations run on open.

| Version | Change | Forward-only |
| --- | --- | --- |
| 33 | Bays and Bookings | No |
| 34 | Media locations (history append-only) | No |
| 35 | Drive store (custody events append-only, exception queue, source rows) | No |
| 36 | Transcripts (history append-only) | No |
| 37 | Transcript speaker maps | No |
| 38 | Drive previews and Delivery drive links | No |
| 39 | Timelines | No |
| 40 | Calendar channels, sync tokens and event versions | No |
| 41 | Held Frame.io activity | No |

## [0.5.0] - 2026-11-15

Phase 2 of the t6-core shape (#178): delivery, linked chats, Versions, Concerns and abang. Released by #254.

### Added

- Milestones and the derived stage of a Project, with milestone templates per Project Type and Status projection to Notion (#233, #238).
- Package handoff: `package prepare`, `check`, `handoff`, `accept` and `reject`, checked against the Package Spec (#235).
- `deliverable deliver` with a drive or share carrier (#240), and `deliverable miss`, which tells a missed date from a delayed one (#239).
- Linked chats: `project link-chat` and `unlink-chat`, and the `/link` and `/unlink` commands (#237). Linked chats are delivered to t6 through gateway subscriptions, a pull and member lists (#243), and a Chat link follows chat events: moves, topic names, members and dead topics (#248).
- Versions: `version add` and `version lock` for picture lock (#241), and client cut approval on a Version (#246).
- Review messages go to the show's linked topic (#244) and name the file's Version (#241).
- Frame.io `share.viewed` is watched for Delivery shares only (#245).
- Concerns: a reply to the brief is kept as a Concern note (#236); Concerns close by data, with flags (#242); Concerns open and close from new PM Notes lines with `concern scan`, `concern changes` and `project notes` (#247); `concern list --raise-at-psr` reads quiet Concerns (#336).
- `Sixto (auto)` is a named service actor limited to the Concern verbs (#334).
- abang: `abang request` and `cancel` and `/abang` by reply (#249); abang candidates, the Yes/No tap, `/abang` by destination button and the 3-day nudge (#251).
- `person create` makes a Contacts page and registers the Person (#332).
- `t6 health --local` and `--ignore-history` (#337).
- `T6_FRAMEIO_ALERT_TOPIC` sends the Frame.io sign-in alert to a forum topic (#318).
- Write-back safety checks in `Fleet.sync` and `Fleet.machines` (#177).
- ADR 0007: t6 stores no chat text, with the brief-reply exception (#335).

### Changed

- `concern raise` takes only a Project coordinator as owner, and the waiting party must be named in the line (#230).
- A Chat link change updates the gateway subscription set at once (#243).
- The Package Spec reader finds properties by ID, not by name (#228).

### Removed

- The 0.4.0 command aliases. An old name now fails and names its replacement; see the rename table under 0.4.0 (#231).

### Fixed

- The worker retries an unreachable queue instead of exiting (#325).
- A PM Notes line is retried at most 3 times, and a line that cannot change its Concern is not sent to the LLM again (#247).
- A Concern opened from PM Notes is as old as its line (#247).
- The Refused messages for missing Notion property IDs name `t6 admin snapshot` (#351).

### Off by default

- Opening and closing Concerns from PM Notes on a timer. Set `T6_CONCERN_AUTOSCAN=1` on the API to turn it on. It stays off until the live run with human review is recorded (#250). `concern scan` by hand works without it.

### Before go-live

1. Back up the t6 database before upgrading. Migrations 22 and 27 are forward-only: to go back to 0.4.1, restore that backup.
2. Callers of the old command names must use the new ones first (rename table under 0.4.0).
3. Add the Package Specs data source to the file named by `T6_READ_DATA_SOURCES`, under the key `package_specs` (#234).
4. Deliverable projection still needs a **T6 ID** text property in the Notion Deliverables database and a new schema snapshot. Until then Deliverable sync jobs are refused; nothing else depends on it.
5. For linked chats, review messages in topics and abang, the main worker needs `T6_DATABASE`, `T6_GATEWAY_URL` and `T6_GATEWAY_SECRET`. For `version add`, the API needs `T6_FRAMEIO_READ_URL` and `T6_FRAMEIO_READ_SECRET`.

### t6 database migrations

Migrations run on open.

| Version | Change | Forward-only |
| --- | --- | --- |
| 17 | Milestones | No |
| 18 | Packages | No |
| 19 | Concern note message IDs and brief messages | No |
| 20 | Chat links, their history and previews | No |
| 21 | Deliverable date moves and misses | No |
| 22 | Packages rebuilt, delivery carriers | Yes |
| 23 | Linked chat cursor, message facts (no text) and members | No |
| 24 | Versions and Version locks | No |
| 25 | Concern milestones, date rules and dates | No |
| 26 | Delivery share views | No |
| 27 | Deliverable templates | Yes |
| 28 | Linked chat topics, notices and sends | No |
| 29 | abang requests, history and previews | No |
| 30 | abang candidates, drafts and draft options | No |
| 31 | PM Notes lines, pending changes and changes | No |
| 32 | PM Notes attempts | No |

## [0.4.1] - 2026-11-15

### Added

- Deliverable entity and its Notion Deliverables rows (#227).
- Package Spec reader and spec versions (#228).
- Approval request, grant and deny with named gates (#229).
- Concern record and verbs (#230).
- Project archive and person assign / unassign (#232).

### Changed

- The bundled Notion schema snapshot carries the live property IDs of the Job Order **T6 ID** and **T6 Notes** properties, so Job Order projection (`jo.sync`) no longer refuses for missing IDs (#313).

### Fixed

- In edge mode, an unsigned or badly signed request to the Frame.io comment route or the Notion page route answers 401 instead of dropping the connection (#311).
- Resolve refuses unverified project server schemas (#306).

### Before go-live

- Deliverable projection needs a **T6 ID** text property in the Notion Deliverables database and a new schema snapshot; until then the bundled snapshot has no ID for it.

### t6 database migrations

Migrations run on open. None is marked forward-only; take a backup before upgrading regardless.

| Version | Change | Forward-only |
| --- | --- | --- |
| 13 | Deliverables, Deliverable sync intents and migration receipts | No |
| 14 | Approvals | No |
| 15 | Concerns and append-only Concern notes | No |
| 16 | Project archives and project person roles | No |

## [0.4.0] - 2026-11-14

### Added

- Phase 1 architecture decisions cover credential ownership, entity identity and history, studio verbs, and separate outside-event and internal-work queues (#181).
- The t6 database gains numbered migrations, permanent prefixed IDs and bindings for all entity kinds (#182). Project Activity and append-only audit records are written together (#187); internal jobs support leases, retries and idempotency (#188).
- A typed verb registry exposes schemas, outcomes and `t6 commands --json` (#183). Edge mode accepts configured, verified webhook routes (#184). CLI commands use noun/verb names and administration moves under `t6 admin` (#189).
- Signed, single-use preview and confirm, idempotency, preview by job, and Project hold/resume (#190).
- Persons, Contacts migration and rebinding (#191), shifts for deadline calculation (#192), permissions and grants (#193), and allowed-tapper checks (#195).
- Job Orders owned by t6, raise/assign/reassign/note, state verbs and Notion projection (#194, #196). Notion edits restore identity projections, apply permitted state changes, or flag violations (#198).
- The authenticated t6 API serves verbs (#197), taps (#199), masked and ZDR-aware LLM work (#201), and typed reads for app cutovers (#202). `t6.client` and the CLI call the API (#200); consumer checks enforce the revised contract with expiring exceptions (#203).
- The 0.3.5–0.3.11 fixes shipped on `release/0.3.x` and are included in this release.

### Before go-live

1. Back up the t6 database before upgrading. Set a persistent `T6_PREVIEW_SIGNING_KEY` on the API; CLI users of registered verbs need `T6_API_URL` and `T6_API_SECRET`.
2. Add rich-text **T6 ID** and **T6 Notes** properties to the Notion Job Orders data source, then run `t6 admin snapshot` to record their property IDs.
3. Bind Notion users to Persons so Notion state edits can pass permission checks; see `docs/jo-state-transitions.md`.

### CLI rename table

Old names are removed in 0.5.0; until then they print a deprecation notice on stderr.

| Previous command | Current command |
| --- | --- |
| `jo create` | `jo raise` |
| `jo get`, `jo format` | unchanged |
| `contacts find` | `person find` |
| `projects resolve` | `project resolve` |
| `cameras get` | `camera get` |
| `cameras update` | `camera enrich` |
| `departments`, `standing-cc`, `deadline` | unchanged |
| `migrate-projects` | `admin registry migrate` |
| `classify-projects` | `admin registry classify` |
| `schema-check`, `check` | `admin schema-check` |
| `schema-snapshot` | `admin snapshot` |
| `backup`, `restore` | `admin backup`, `admin restore` |
| `check-consumer` | `admin consumer-check` |
| `drives-import-dry-run` | `admin drive import` |
| `version`, `commands --json`, `health` | unchanged |

### t6 database migrations

Migrations run on open. None is marked forward-only; take a backup before upgrading regardless.

| Version | Change | Forward-only |
| --- | --- | --- |
| 1 | Baseline registry schema | No |
| 2 | Reserved no-op | No |
| 3 | Activity feed and audit backfill | No |
| 4 | Internal jobs | No |
| 5 | Project holds, preview tokens, verb requests and status sync intents | No |
| 6 | Persons and unique active Telegram bindings | No |
| 7 | Person migration receipts and nullable kind for migrated Persons | No |
| 8 | Person shifts | No |
| 9 | Person permissions and permission seed | No |
| 10 | Job Orders, notes, migration receipts and sync intents | No |
| 11 | Job Order state and state previews | No |
| 12 | Notion last-seen property values | No |

## [0.3.11] - 2026-11-14

- Wait up to 60 seconds for Frame.io share links before sending a review message (#301).

## [0.3.10] - 2026-11-14

- Account for clip length in review timing and include the file's Frame.io share link (#297).

## [0.3.9] - 2026-11-14

- Treat Frame.io comments without an owner as guest comments (#294).

## [0.3.8] - 2026-11-14

- Send a custom User-Agent on Frame.io and Adobe requests (#291).

## [0.3.7] - 2026-11-14

- Preserve a safe summary of Frame.io error bodies in `FrameioError` (#289).

## [0.3.6] - 2026-11-14

- Accept Notion's signed verification-token handshake while the webhook secret is unset (#284).

## [0.3.5] - 2026-11-14

- Print the Notion verification token to stderr from `python -m t6.server` (#281).
