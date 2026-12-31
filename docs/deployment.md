# Deploying the Project registry and Notion worker

Runbook for t6-core#74. It says what to run, what to check and how to recover.
This runbook was written before the first deploy. The system has been deployed
since; the deploy files and the upgrade notes for each release are in the
t6-netops repository (`docs/t6-api.md`). The repository's tests prove the
behavior in one process; they do not prove that your Notion subscription, Tailscale
network or Sixto gateway are configured. Fill in the verification log at the end
as you go.

## Shape

The named forms `t6 server run` and `t6 worker run` are the only way in to the API server and a worker: `python -m t6.server` and `python -m t6.worker` no longer exist (spec #899). The image's default command is `t6 server run`. `t6 admin registry migrate PATH` creates or upgrades a registry database and is safe to run twice; `t6 bay scan script` prints the path of the standalone bay scanner.

| Process | Where | Listens | Holds |
| --- | --- | --- | --- |
| `t6 server run` | VPS | public `T6_PUBLIC_BIND` (`/webhook*` and `/frameio/callback` only), tailnet `T6_TAILNET_BIND` (`/tap`, `/queue/*`, `/registry/*`, `/operator/*`) | the only registry, queue and operator databases, on persistent storage (`/data`) |
| `t6 worker run` (queue `main`) | supervised separately, same image | nothing | the Notion token and the gateway secret; reaches the server over the tailnet |
| `t6 worker run` (queue `frameio`) | Mac mini, same image, its own container and volume | nothing | the Adobe credential and the Frame.io token file (`T6_FRAMEIO_TOKEN_FILE`); nothing else mounts that volume. For the briefing feed it also needs `T6_API_URL`, the t6 API on Sixto (where the Media locations are), and `T6_REGISTRY_READ_SECRET`, that API's read-only registry grant; both or neither, and not the VPS edge, which has no registry. `T6_SERVER_URL` and `T6_WORKER_SECRET` stay the VPS queue server and the `frameio` grant, with no registry read. Variables: README, [Frame.io](../README.md#frameio) |
| `t6 worker run` (queue `transcribe`) | Mac mini or a host that mounts the NAS shares, same image | nothing | `ELEVENLABS_API_KEY` (no other process holds it) and `T6_TRANSCRIBE_SHARES`, the path of a JSON file mapping each NAS share name to its mount point on that host. It exits 2 when that file is unset, unreadable, not an object of strings, or empty, and refuses (`outside_shares`) any folder outside the mapped mount points. It reaches the server through the API only and never opens the database. `T6_TRANSCRIBE_RATE` (USD per audio hour, default `0.4`) is read by `t6 server run`, not by the worker. Variables: README, [Transcription](../README.md#transcription) |

One server owns the files; there is no second writer. The public listener answers
404 to everything but `/webhook` paths and `/frameio/callback`, so the registry, queue and operator routes
are never on the internet. Bind the tailnet listener to the Tailscale address, not
`0.0.0.0`.

## Configuration

Server: `T6_FRAMEIO_WEBHOOK_SECRET`, `T6_NOTION_WEBHOOK_TOKEN`, `T6_TAP_SECRET`
(the gateway's `T6CORE_SECRET`), one secret per grant (`T6_WORKER_SECRET`,
`T6_REGISTRY_SECRET`, `T6_REGISTRY_READ_SECRET`), `T6_OPERATOR_IDS` (Telegram user
IDs; the first receives cards), the `*_DB` paths and the two binds. Worker:
`T6_SERVER_URL` (the tailnet address, for queue calls only), `T6_API_URL` (the t6 API, for every registry and operator call; required when `T6_DATABASE` is set), `T6_WORKER_SECRET`, `T6_WORKER_QUEUE=main`,
`T6_NOTION_TOKEN`, `T6_NOTION_PROJECTS_DATA_SOURCE`, `T6_NOTION_JOB_ORDERS_DATA_SOURCE`, `T6_NOTION_CONTACTS_DATA_SOURCE` (without it the review message has no coordinator tag), `T6_GATEWAY_URL`,
`T6_GATEWAY_SECRET`. Keep secrets in the host's secret store or a root-only env
file, never in the image or this repository. Prefer separate secrets per grant so
one leak is one capability. An unset secret turns its route off (503).

## MCP server

The MCP server is a tool server for an MCP client such as a chat
assistant. It speaks stdio, calls the t6 API for every call and owns no data. With the `mcp` service secret, or the secret of an
AI agent without real names, its tools are the reads. With the secret of an AI agent with real names it also has write tools
(below).
A client starts it as a child process with `t6 mcp`
and talks to it over the child's stdin and stdout.

| Setting | Meaning |
| --- | --- |
| `T6_API_URL` | the t6 API the server calls |
| `T6_API_SECRET` | the secret it sends; bound to the `mcp` service, or an AI agent secret (below) |
| `T6_MCP_TIMEOUT_SECONDS` | seconds to wait for one API call; default 60. A value that is not a positive number stops the start |

Bind the secret to `mcp` in the API's `T6_API_SECRETS`
(`{"<secret>": "mcp"}`). The `mcp` service is always masked, so every read
the server makes is masked. A secret bound to a Person is not. A read that
takes longer than the timeout returns `Unavailable` and names
`T6_MCP_TIMEOUT_SECONDS`; raise it for a large read such as an unfiltered
Project list.

An example client entry (made-up values):

```json
{
  "mcpServers": {
    "t6": {
      "command": "t6",
      "args": ["mcp"],
      "env": {
        "T6_API_URL": "http://api.example:8080",
        "T6_API_SECRET": "example-mcp-secret",
        "T6_MCP_TIMEOUT_SECONDS": "60"
      }
    }
  }
}
```

## AI agent secrets

An AI agent that acts for a Person has a secret of its own (ADR 0005, #873). `T6_API_AI_AGENT_SECRETS` on the API host maps each
such secret to its Person, its agent name and its real-names switch (made-up values):

```json
{
  "example-ai-secret-one": {"person": "t6n_00000000000000000000000000000001", "agent": "helper", "real_names": true},
  "example-ai-secret-two": {"person": "t6n_00000000000000000000000000000001", "agent": "drafter"}
}
```

- `person` is the Person ID. The agent acts as that Person, and the Person's own role checks apply.
- `agent` is 1 to 40 lower-case letters, digits, `-` or `_`, used once per Person. The request log and `agent usage` show it.
- `real_names` is `true` or `false`, and off when left out. On, reads show real names if the Person may read them (`operator` or
  `unmasked`). Off, every read is masked, also for the owner. The switch belongs to the agent: moving an agent to another
  provider's model shows that provider the names.
- The secret opens the verb routes, the command catalogue and `/health`, nothing else. The catalogue says which verbs are
  `offered` to the agent.
- An agent with real names makes the everyday changes itself (ADR 0005, "AI agent groups", `alone`). When the verb has a Preview,
  the write answers the Preview, a change ID and "Not saved yet"; `change confirm` with the change ID saves it, and `change get`
  reads its state and result. A change not confirmed within 15 minutes expires. A repeated confirm returns the first result.
- An agent sends a file's text, never its path: `jo raise` takes `file_contents`, `transcript speakers` takes `csv`, each at
  most 100000 bytes. A path is refused (`ai_agent_file_path`), as are data-source settings (`ai_agent_data_sources`) and longer
  text (`ai_agent_file_size`). `vfxprep read` takes a turnover folder and file names, so it is refused to an agent the same way.
  It stays in the group `alone` but is not offered as a tool, because an agent cannot send a turnover folder.
  `vfxprep mark`, `nest`, `rename` and `undo` refuse a `turnover` from an agent; the API uses the folder of the Package's last
  `vfxprep read` (`undo`: that of the apply job it reverses).
  `package prepare` and `vfxprep prepare` use the API's own `package_specs` and `show_profiles`
  from `T6_READ_DATA_SOURCES`.
  The one exception: an agent may send a NAS folder path as the `ref` of `media link`, and only there (ADR 0005, amendment of
  2026-12-24).
- A change of the `tap` group is not saved by `change confirm`: the Person gets a Telegram card (operator cards,
  so `T6_OPERATOR_IDS`, the gateway and the main worker must be set up) and it is saved only when that Person taps **Confirm**,
  within 24 hours. The Person needs a Telegram ID. `change get` shows `waiting_for_tap`, then `done`, `refused`, `declined` or
  `expired`. If the data changed, the card shows the new plan and asks again. A verb with no Preview runs only at the tap.
  `project start`, `project link-chat` and `project unlink-chat` send their Approval card instead (ADR 0005).
- A verb of the `alone` group without a Preview is saved at once and answers its idempotency key. To repeat a call that got no
  answer, send the same inputs with that key: it writes once.
- Every other write is refused: `ai_agent_never`, `ai_agent_not_offered`,
  `ai_agent_confirm` (a confirm token sent by the agent) or `ai_agent_masked`. An agent cannot force an overlapping Booking.
- Audit and Activity entries show the agent beside the Person, and each finished write keeps a record of verb, Person, agent,
  idempotency key, group and time.
- The start stops, naming only the setting, on a bad entry, a secret that is also in `T6_API_SECRETS`, or a name used twice for
  one Person.
- It is a setting of its own, so a rollback to an earlier API version needs no edit: that version ignores it and answers 401 to
  these secrets.

To use one with `t6 mcp` or the `t6` command, set it as `T6_API_SECRET`. To switch an agent off, remove its entry and restart.

## Service grants: `agent usage`

A named service reads only. `T6_API_SERVICE_PERMISSIONS` on the API host grants it more, as a JSON object of service names to
permissions. The operations stewardship service `hermes` (bound to its secret in `T6_API_SECRETS`) follows verb adoption, refusals,
errors and previews never confirmed through `agent usage`. Grant it `agent_usage`, as `fleet-page` has (ADR 0005), never `admin` or
`fleet`:

```json
{"fleet-page": ["agent_usage"], "hermes": ["agent_usage"]}
```

Add the entry to the existing object and keep the other grants. `agent_usage` allows `agent usage` and nothing else.
`t6 agent usage --include-outcomes true` run with that service's secret returns the counts per outcome.

## Order of rollout

1. **Prerequisites** (record each in the log): persistent volume for `/data`;
   Tailscale on the VPS, worker host and gateway host; the public webhook URL
   reaches the VPS; Notion integration with access to the Projects data source;
   the Projects data source has `T6 ID` (text) and `Rotation` (select) properties;
   for JO sync, the Job Orders data source has `T6 ID` and `T6 Notes` (rich text) and is accessible to the integration;
   gateway module `t6core` configured with push delivery to `/tap` on the tailnet
   address; gateway change for t6-sixto-gateway#72 deployed if you want code and
   rotation workflows (the cards in #73 work without it).
2. **Start the server** with registry only, then the worker. `t6 health` exits 0.
3. **Notion subscription.** Create the webhook in Notion pointing at
   `/webhook/notion`; Notion sends a `verification_token` once, which the server
   hands to `on_notion_verification`. Store it as `T6_NOTION_WEBHOOK_TOKEN` and
   restart. Subscribe to `page.created`, `page.properties_updated`, `page.deleted`
   and `page.undeleted`. Then change, delete and restore one test page and check
   the registry (`GET /registry/pages/{id}`): the binding turns unavailable on
   delete and available on restore, and its code stays reserved throughout.
4. **Back up** (`t6 admin backup --into DIR`), then **migrate**: `t6 admin registry migrate`
   without `--apply` to read the preview, review it, then with `--apply --preview`.
   All imported Projects are unclassified and block their codes.
5. **Classify** with `t6 admin registry classify` or the Sixto cards. Back up again.
6. Only now allow code and rotation writes by the callers you intend. Run
   `t6 admin schema-check --registry-db ...` and confirm known callers and saved
   references still resolve (they go through the registry's bindings, including
   legacy ones).
7. **End-to-end exercise** (record the result): A in with code X, A out, B takes X,
   A's return is refused as `code_held`, lookup of X gives B, A's saved references
   still give A, the card or response shows the registry change at once and Notion
   pending, then updated.

## Health

`t6 health` (reads only) prints counts and exits 1 on a problem:

- `sync_lag_seconds`: age of the oldest Notion sync not yet confirmed. Alert when it
  keeps growing; the worker is down or Notion is unreachable.
- `sync_persistent_failures`: syncs that used all attempts. The changes stand in the
  registry; Notion shows old values. Fix the cause (token, property names, page access)
  and trigger `POST /registry/pages/{id}/reconcile`.
- `failed_jobs`: queue jobs that failed after their attempts; read their `result`.
- `pending_actions`: operator cards waiting for a tap.
- `waiting_jobs`: jobs that are due and that nothing has taken for more than 15 minutes
  (`WAITING_LIMIT_SECONDS` in `src/t6/apps/ops/backups.py`), by kind with the count and the oldest age in
  seconds, for the queue file (`queue`) and for the internal job table (`internal`). Typical
  cause: no running worker handles that kind. A job whose time is still in the future, or that a
  worker holds under a live lease, is not waiting. This is a problem now, not history:
  `--ignore-history` does not hide it.

- `api.data_gaps.projects_without_name`: the count and the Notion page ids of Projects with
  a blank name (a name is never shown). Fix each row in Notion. It is a data gap, not a failure:
  it does not change the exit code. `project list` still answers such a Project, unchanged.

- `api.privacy_registry` (unless `--local`): the client-name list of masked reads, as the API
  has it. `names` in use, `age_seconds` of the file, `reload_failed` true when a changed file
  was refused. It is information and never fails the check. See
  [read verbs](api-read-verbs.md).

Failed jobs and syncs are also listed under `history`. Two flags narrow the check for
deploy tools and monitors:

- `--local`: check this host's databases only and do not ask the t6 API. Without it,
  `t6 health` also needs `T6_API_URL` and `T6_API_SECRET` and fails when the API is
  unreachable.
- `--ignore-history`: list failed jobs and syncs under `history` without failing the
  check. Use it to ask "is this process healthy" after a deploy.

With `T6_SERVER_MODE=edge` (the VPS server) no registry database is required. For a
deploy check: `t6 health --local --ignore-history`.

## Dismissing a failed job

A failed job is never run again. When its data was fixed another way, an operator dismisses the job with a reason; it then
stops counting in `t6 health` (`failed_jobs`, `dead_internal_jobs`) and no longer shows in the history. The job keeps its row,
its stored failure and its dedupe key, so a redelivered event still makes no second job. There are two queues, and two ways in
(#414):

- **Internal jobs in the t6 database** (kind and queue as `t6 health` lists under `dead_internal_jobs`): the verbs
  `queue failed` (read) and `queue dismiss` (preview, confirm, `--reason` required), for an `operator` Person. The dismissal is
  an audit entry (`queue_dismiss`, subject `internal-job:<id>`) with the operator and the reason. A job is dismissable when it is
  dead (it used all its attempts). A job that a verb finished as `failed` on purpose is a result, not a failure, and is not listed.
- **Webhook jobs in the VPS edge queue file** (the `main` queue's `frameio.*` jobs, `failed_jobs`): the queue file lives on the
  edge host and no t6 database is there (no Persons, no `audit` table), so the verbs cannot reach it. Run on the edge host:
  `t6 admin queue failed` lists the failed jobs (`--queue-db`, default `T6_QUEUE_DB`), and
  `t6 admin queue dismiss JOB --reason TEXT [--by NAME]` dismisses one. Being on the host is the operator check, as for
  `t6 admin calendar resync`. The actor (`--by`, default the operating-system user), the reason and the time are kept in the
  `dismissals` table of the queue file, in the same transaction.

Neither queue gets a re-run: fix the data another way, then dismiss.

## Request log

The API writes one line to stderr for each request to a `/v1/` verb route, `/tap` and the
transcribe and agent routes. `/health` is not logged. The format is fixed:

```
t6.server: request time=2026-11-16T07:03:05.123Z identity=reports verb=llm.run outcome=done ms=412
```

- `time`: UTC, with milliseconds.
- `identity`: the service name, or the T6 Person ID (`t6n_...`) of a Person-bound secret or of
  the Telegram user the gateway acts for. `-` when the secret was not known.
- `verb`: `noun.verb` (`project.hold`, `llm.run`; a noun without a verb is the noun alone).
  `unknown` for a path that is no route, `tap`, `commands`, `transcribe`, `agent` and `admin.media.migrate`
  for the routes outside the verb table.
- `outcome`: `done`, `preview`, `refused:<rule>` (the rule name of the refusal, for example
  `permission`, `masking`, `unauthorized`; refused reads append a fixed reason code such as
  `notion_timeout`, `notion_rate_limited`, `notion_network_error`, `notion_error`,
  `missing_source`, `no_binding`, `not_found`, `invalid_input` or `io_error`, e.g.
  `refused:read:notion_timeout`) or `error:<HTTP status>` (a bad body is `error:422`).
- `ms`: how long the API took, in milliseconds.

The line holds no input, result, secret, name or path. It answers "who calls which verb" and
"was a caller refused in this window" (`grep 'outcome=refused'`). Nothing is stored: the lines
live as long as the container's log.

## Backup and restore

```sh
t6 admin backup --into /backups/2026-11-10          # safe while the server runs
# disaster: stop the server and worker, start from empty /data
t6 admin restore --from /backups/2026-11-10         # verifies checksums and counts, never overwrites
t6 server run                                 # start; unconfirmed syncs and unsent cards are queued again
```

The backup holds the registry (Projects, bindings, reservations, audit, sync
intents), the queue and the operator actions, each as a consistent snapshot. They
are taken moments apart, so on restore every sync Notion has not confirmed is
marked for dispatch again and every card Telegram never confirmed is queued for
sending again. Both are safe to repeat.

Limits to know: work accepted after the last backup is lost, and the registry is the
authority, so re-run anything an operator did since then. A card edit (showing an
outcome) that was queued but not sent before the failure is not replayed; the
registry change itself is, and `t6 health` plus the Project's `sync` field show the
truth. Keep backups off the VPS.

## Restart exercise

With a sync pending and a card unanswered: restart the server, then the worker.
Expected: the sync reaches Notion once, the card is still answerable, tapping it
twice changes the registry once, and no Project is duplicated. The repository's
tests cover this in one process (`tests/test_operator.py`, `tests/test_ops.py`);
repeat it on the VPS and record it.

## Verification log

| Check | Verified by tests in this repository | Run on the VPS |
| --- | --- | --- |
| Only `/webhook*` on the public listener | yes | not yet |
| Registry and operator routes need explicit grants | yes | not yet |
| Notion change, delete and restore events; code stays reserved | yes (fake Notion) | not yet |
| Migration preview, classification, reused-code writes | yes | not yet |
| A-out, B-reuse, A-return refused, lookup, references | yes | not yet |
| Restart with pending sync and card | yes | not yet |
| Backup and restore with semantic counts | yes | not yet |
| Real Notion webhook verification and subscription | no | not yet |
| Sixto cards in Telegram through the gateway | no | not yet |

### Edge webhook intake

Set `T6_SERVER_MODE=edge` and `T6_ROUTES_FILE` to a YAML file like
[edge-routes.example.yaml](edge-routes.example.yaml), and set every named
secret environment variable before starting `t6 server run` (install the
`server` extra). The server validates the file before opening its databases or
listeners. Configure each provider subscription to send only the events meant
for its route; the route selects the job kind and queue, not the payload's type.

The public listener serves configured paths, `GET /health`, and the existing
Frame.io OAuth callback. The tailnet listener serves `GET /health` and the
authenticated `/queue/*` routes. Configure the existing worker secrets for the
queues workers need to claim. The callback still requires a Frame.io worker
claim grant. Edge mode does not open the registry or operator databases.

The Frame.io file route (`job_kind: frameio.file_versioned`) must use `queue: main`, not `frameio`: the
job opens the t6 database, which only the API and the main worker do, and the Frame.io worker never does.
Subscribe it to `file.versioned` and `file.upload.completed`; the job carries the raw webhook body. The main
worker with `T6_DATABASE` set records one Version for a file in a Deliverable's `frameio-folder` Media location
(role review), once per job dedupe key. A file inside a subfolder of that folder is not matched. The main worker
finds the file's folder (and version stack) through the Frame.io worker's read API, route
`GET /frameio/files/<id>/location` (same bearer secret as the other read routes; it answers `folder_id` and
`stack_id`, the folder being the version stack's own parent; 404 for a file Frame.io does not know). Set both
variables in the main worker's environment:

- `T6_FRAMEIO_READ_URL`: the Frame.io worker's read API URL (the Frame.io worker serves it with
  `T6_FRAMEIO_READ_BIND` and `T6_FRAMEIO_READ_SECRET`).
- `T6_FRAMEIO_READ_SECRET`: its bearer secret.

Review activity on a Frame.io project that no show holds (#272) waits instead of going to the default review chat.
The main worker with `T6_DATABASE` set keeps each `frameio.review_done` job in the `frameio_held_activity` table
(migration 41; the Frame.io worker never opens the t6 database) and asks the API (`POST /operator/offers`, kind
`frameio_link`) for one card per Frame.io project. The card goes to the first operator's chat like the other operator
offers; a person with `permission:coordinator` (an operator has it) picks the show, which runs `frameio project link`
as that Person (an active staff Person). The API releases each waiting row once, as a new `frameio.review_done` job
in the internal job table under the key `held:<row>`, when its project is linked by the card, by the verb, or by any
other way: it also checks at start. Without `T6_DATABASE` the main worker holds nothing and keeps the old behaviour.
The `/project` card's Link Frame.io project button needs the API to read the Frame.io worker's `GET /frameio/projects`:
set `T6_FRAMEIO_READ_URL` and `T6_FRAMEIO_READ_SECRET` in the API's environment too. The list is of the T6 account only,
the one the Frame.io worker is configured for (`T6_FRAMEIO_ACCOUNT_ID`; with a sign-in that sees more than one account
and no `T6_FRAMEIO_ACCOUNT_ID` the read fails and the card says Frame.io did not answer). Without the two variables the
button is not offered and only operators use `/project`.

With either variable unset, the main worker does not register `frameio.file_versioned`, so it claims no such
job, and its start-up log says once that Versions from Frame.io events are off and names both variables. A 404
for the file ends the job as ignored; any other read failure fails the job and it is retried.

Frame.io and Notion jobs contain the verified JSON object. Google jobs contain
`headers` with the `x-goog-*` notification headers except the channel token.
Jobs are deduplicated by route and provider event ID (or body hash when absent);
Google uses channel ID and message number. The Notion verification-token
handshake is acknowledged without queuing, as in full mode. The server prints the
token to standard error for the operator to store. For initial edge setup, set
`T6_NOTION_BOOTSTRAP=1` to allow an unset Notion route secret. That route serves only the unsigned Notion verification handshake and logs its bootstrap status at startup; ordinary events are rejected. All other unset route secrets still prevent startup. Store the token, unset bootstrap, and restart.
Unsigned events remain rejected. Full mode remains the default.

### Public panel paths (lists panel, spec #739, #749)

The API in full mode serves three paths on its public listener, under `/panel`. The edge routes them to the API (netops #188); the edge server (`T6_SERVER_MODE=edge`) does not serve them and `load_routes` refuses a route file that names `/panel` or `/panel/*`.

| Path | Method | What it does | Guard |
| --- | --- | --- | --- |
| `/panel` | GET | The Mini App page. It holds no list data. | No body; any other method is 405. |
| `/panel/open` | POST | Shows the item (or wakes the list for a `/lists` line) that the link token names. | Body at most 8,000 bytes (`PUBLIC_BODY_LIMITS`). |
| `/panel/act` | POST | Ticks or unticks that item as the tapper's Person. | Same body limit; `request_id` is the idempotency key. |

Both POST paths check Telegram's `initData` Ed25519 signature (`T6_TELEGRAM_BOT_ID`, `T6_TELEGRAM_MINIAPP_PUBLIC_KEY`; no bot token), refuse an `auth_date` older than an hour, find an active Person by Telegram user id, and look up the link token (Telegram's `start_param`, so inside the signed data). Answers: 400 malformed, 401 bad signature or stale, 403 unknown user, 410 link expired or replaced, 409 the verb refused, 503 panel not configured. See ADR 0005 (exception 2026-12-01) for why the verbs behind them apply at once. A signed `initData` can be sent again until its `auth_date` is an hour old; this is accepted (#849): links are replaced on every edit, a call acts only as the Person who tapped, and a repeat can only tick or untick what that Person could anyway.

### The main worker with the API on Sixto (full mode API, edge VPS)

The VPS server runs in edge mode: it serves `/health`, `/queue/*` and `POST /review/timers` and answers 404 to the rest, so it has no registry. The review timer is part of the Frame.io exception in ADR 0006: the Frame.io worker reaches only this server, and the timers live in its queue file, so the timer fires there and `frameio.review_done` is claimed from this server's `main` queue. The worker on that queue needs the gateway settings and `T6_REVIEW_CHAT` to send the review message, and the edge needs `T6_FRAMEIO_WORKER_SECRET`. The registry is in the t6 database behind the t6 API on Sixto. The main worker therefore has two addresses. `T6_SERVER_URL` is the VPS queue server and carries queue calls only (claim, extend, ack, fail, and the `frameio` queue asks). `T6_API_URL` is the t6 API (on Sixto the API and the main worker share a network namespace, so this is the API on loopback) and carries every `/registry/*` and `/operator/*` call: the Project, Job Order and Deliverable projections, the review Version and review chat links, and operator cards. With `T6_DATABASE` set and no `T6_API_URL`, the main worker refuses to start with a `ConfigError` that names `T6_API_URL`; a registry call never falls back to the queue server. Without `T6_DATABASE` (one server that is both queue and API) it keeps using `T6_SERVER_URL` for registry calls, but it polls only that server's queue file. A full-mode server puts the jobs it starts itself (the four sync kinds, operator cards and taps, `project start` plans, calendar and sharing jobs) in the internal job table in the t6 database, so those jobs wait until a worker that reads the job table (`T6_DATABASE` set) runs; a worker without `T6_DATABASE` never claims them. A worker also claims only the job kinds it has a handler for: a job it cannot run, such as `frameio.file_versioned` without `T6_FRAMEIO_READ_URL` and `T6_FRAMEIO_READ_SECRET`, stays queued with no try used until a worker that can run it starts.

The edge server also holds the Concerns sheet export (#734). The API pushes it over the tailnet with `PUT /concerns/export` (bearer `T6_CONCERNS_EXPORT_PUSH_SECRET`, the same value on the API and the edge), once at the end of each completed 21:00 autoscan after pending closes are applied; the API needs `T6_CONCERNS_EXPORT_URL` and the secret, and empty turns the push off. The edge stores the latest file in `T6_CONCERNS_EXPORT_FILE` (replaced atomically) and serves it on the public `GET /concerns/export.csv` only to a request whose `X-T6-Read-Token` header equals `T6_CONCERNS_EXPORT_READ_TOKEN`; everything else on that path is 404. This path is not part of `/csv/`, which stays public data only. The netops Caddyfile must forward the path to `t6-server`. None of this is a queue job, so ADR 0006 is unchanged.

The Concerns sheet's Submit (#735) is a signed POST to `/webhook/sheets/concerns`, a route in the routes file (verifier `sheets_hmac`, secret from `T6_SHEET_SUBMIT_SECRET`, job kind `sheets.concerns_submit`, queue `main`; see [edge-routes.example.yaml](edge-routes.example.yaml)). A sheet edit arrives from outside T6, so the job rides the VPS queue (ADR 0006). The Apps Script (#737) must sign exactly like this:

- Body: a JSON object, sent as-is, no re-encoding after signing: `{"id": "<unique per click>", "email": "<clicker's Google email>", "rows": [{"concern": "<Concern id>", "revision": <revision seen>, "action": "Keep" | "Close" | "Undo close", "note": "<text or empty>"}]}`. `id` makes a retry of the same click a duplicate; a new click needs a new `id`.
- `X-T6-Sheet-Timestamp`: the time of signing in whole Unix seconds, for example `1764000000`.
- `X-T6-Sheet-Signature`: the lower-case hex of HMAC-SHA256, keyed with the submit secret (UTF-8), over the bytes `{timestamp}:{body}`: the timestamp text exactly as sent in the header, a colon, then the body bytes exactly as sent. No prefix.
- The edge answers 401 for a missing header, a bad signature, or a timestamp more than five minutes from its clock (past or future); nothing is queued. It checks the signature first and the age second, in constant time, as for Frame.io.

The main worker (`T6_DATABASE`, `T6_PREVIEW_SIGNING_KEY`) applies each row in order: a `revision` that differs from the Concern's current one is refused with "Changed since your last refresh"; a Note goes through `concern note`; Close goes through `concern resolve` (a pending close) and Undo close through `concern reopen`; the store's own refusals pass through. It calls the store directly as actor `sheet:<email>`, not through the API. One row's refusal does not stop the others, and each write has the idempotency key `sheet:<job id>:<Concern id>:<verb>`, so a re-delivered job writes nothing twice. The result per row (`Closing after PSR`, `Undone`, `Note added`, or the reason) is kept in `concern_sheet_results` (migration 65) and shown as `last result` in every export until the next Submit for that Concern. After the rows the worker pushes a fresh export with `T6_CONCERNS_EXPORT_URL` and `T6_CONCERNS_EXPORT_PUSH_SECRET` (the API's values); a failed push is logged and never fails the job. Project and Person names in the export come from Notion with `T6_NOTION_TOKEN` and are blank without it. `concern list` shows the email as `close_by_name` for a close made from the sheet.

The `main` jobs the API starts itself go to the internal job table in the t6 database (ADR 0006), not to `T6_QUEUE_DB`: `registry.sync`, `deliverable.sync`, `jo.sync`, `project.status_sync`, `operator.deliver`, `crm.deliver`, `crm.ask`, `chat.reply`, the `/tap` job and the reconcile `notion.page_changed`. Outside events (Notion and Frame.io webhooks) keep using the VPS queue. When the API starts it moves the waiting `main` jobs of the four sync kinds from its queue file into the internal job table (same kind, same dedupe key; running it twice moves nothing twice) and logs, by kind, the other waiting jobs it leaves in the queue file (`t6.server: waiting jobs left in the queue file: ...`). Read that count before deciding what to do with them.

### Project Start plans (main worker and API only)

`project start` queues a `project_start.preview` internal job on the `main` queue. The main worker with `T6_DATABASE` set builds the plan and answers with the Preview and its token; the caller reads it with `t6 project start <project> --job <id>`. The worker needs `T6_PREVIEW_SIGNING_KEY` (the same key the API signs with, so the API accepts the token at confirm) and `T6_NOTION_TOKEN` (it reads the Project Type to choose the milestone template). Without the signing key the plan jobs stay queued and the worker's start-up log says `project start` plans are off. The plan lists the steps a person does by hand (NAS folders, the Resolve project, the Resolve timelines); no worker writes to the NAS, and the only Resolve write is the timeline stamp, which the T6 agent makes when a timeline is linked with `timeline link`. The plan also reads the Project's name from Notion (`ProjectsRow.name`) for the Frame.io project.

#### Project Start and Frame.io (netops note; no live setting is changed by the code)

Confirm only requests the Approval and stores the Start as waiting: it does not ask Frame.io. When the Approval is granted (`approval grant`, in the API) a `project_start.apply` internal job on the `main` queue applies the Start, and the main worker asks the Frame.io worker for the Frame.io project and one folder per Deliverable (request `frameio.create_project_folders`, a write) through the `frameio` queue, with the same grant it uses for review asks (`T6_WORKER_SECRET` may submit to `frameio`); no new setting is needed. The main worker needs `T6_PREVIEW_SIGNING_KEY` for it, as for plans. A failed Start is applied again by confirming it again with the same key and token; that retry runs in the API, which asks the Frame.io worker itself. The API holds no Frame.io token and the Frame.io worker still never opens the t6 database: the apply records the answer as Media locations. Set these on the API (`t6.apps.server`), which asks Frame.io for the retry:

- `T6_FRAMEIO_QUEUE_URL` and `T6_FRAMEIO_QUEUE_SECRET`: the queue server the Frame.io worker polls (the VPS) and a queue grant whose `submit` includes `frameio`. Without them the API uses its own queue file, which only works when the Frame.io worker polls that same queue. Without a reachable Frame.io worker the apply (or the retry) fails with rule `frameio` after `T6_FRAMEIO_WRITE_TIMEOUT_SECONDS` (default 60; the main worker always waits 60) and t6 is unchanged apart from the failure record; a retry is safe.

Set these on the Frame.io worker:

- `T6_FRAMEIO_ACCOUNT_ID`: the T6 account (as for reads). A sign-in that sees more than one account needs it.
- `T6_FRAMEIO_WORKSPACE_ID`: the workspace a new project goes in. Needed only when the account has more than one workspace; with one, the worker uses it.

The Frame.io sign-in (Adobe OAuth Web App credential) needs write scopes. Today it reads only. Creating projects and folders needs the Frame.io V4 project and asset write scopes (create projects, create folders), in addition to the read scopes of the share, comment, file and account reads. Check the scope names against the Adobe Developer Console and Frame.io V4 reference when you change the credential; the routes below are a reconstruction of the V4 API and were not called live. No scope for creating shares is needed, and none is used. After a scope change the Frame.io worker must sign in again (the old token keeps the old scopes).

The routes used (reconstructed, no live call): `GET /v4/accounts/{account}/workspaces`, `POST /v4/accounts/{account}/workspaces/{workspace}/projects` (body `{"data": {"name": ...}}`), `GET /v4/accounts/{account}/projects/{project}`, `GET /v4/accounts/{account}/folders/{folder}/children`, `POST /v4/accounts/{account}/folders/{folder}/folders`.

### Booking calendars (main worker and API only)

Every Booking change queues a `booking.calendar_sync` internal job. The main worker with `T6_DATABASE` set handles it (ADR 0003: only the API and the main worker read the Google settings; apps and the gateway never do).

- `T6_GOOGLE_BAY_CALENDARS`: a JSON object of Bay ID (`t6b_...`) to Google calendar ID, for example `{"t6b_example": "example@group.calendar.google.com"}`. A Bay missing from it fails its jobs with "Bay has no calendar".
- `GOOGLE_APPLICATION_CREDENTIALS`: the path of the Google service account key file (JSON, mode 600, in the root-only env directory on Sixto, never in the image or the repository). One service account; each Bay calendar stays owned by the personal Gmail account and is shared to the service account's email with "Make changes and manage sharing" (issue #186). Fallback if Google refuses that: an OAuth user credential.
- Install the `google` extra (`pip install 't6[google]'`), which adds `cryptography` to sign the service account sign-in. Nothing else is added: HTTP is the standard library.
- Event content: the title is the Project's name, the description is `Person: <name>` and `Booking ID: <t6g_ id>`, nothing else. The names come from Notion, so `T6_NOTION_TOKEN` is required with the calendars; the worker refuses to start without it (`ConfigError`).
- With either variable unset, the job finishes with the result `no calendar configured` (it does not fail, retry or die). The Booking is kept; Bookings changed while no calendar was set up are not written later. To give the Bookings that already exist their events when the calendar goes live, run `t6 admin calendar resync` on the database host (`--registry-db FILE`, default `T6_REGISTRY_DB`). It queues one `booking.calendar_sync` job for every Booking that is not cancelled and has not ended, through the same function a Booking change uses, and prints `{"queued": N}`. A Booking that already has a sync queued or claimed is skipped, so a second run does not double it. It is an admin command, not a verb.
- A job that failed five times is dead. `t6 health` lists dead internal jobs by kind (`dead_internal_jobs`) and counts them as a problem; `--ignore-history` reports them without failing.
- A calendar write is safe to repeat: the event ID is derived from the Booking ID, Google's 409 (event exists) turns into an update, and a 404 or 410 on delete counts as already gone.

#### Edits made in Google Calendar (inbound, main worker)

A person who changes a Booking event in Google Calendar changes the Booking, through the same rules as the verbs.

- Edge: add the `/events/google/calendar` route from [edge-routes.example.yaml](edge-routes.example.yaml) (verifier `google_channel`, job kind `google.calendar_changed`, queue `main`). The edge checks `X-Goog-Channel-Token` on every call and queues the `x-goog-*` headers without the token; the body is not used.
- Main worker (with the calendar settings above): `T6_GOOGLE_NOTIFY_URL` is the public HTTPS address of that route (Google needs a valid certificate), and `T6_GOOGLE_CHANNEL_TOKEN` is the shared channel token (at most 256 characters; use the same variable name and value in the edge environment, which the route's `secret_env` names; never print it). With either unset, both jobs finish with `no inbound calendar edits configured`.
- A daily internal job `google.renew_channels` keeps one notification channel per Bay calendar. It asks Google for a 7-day channel and replaces it when less than 3 days remain, or when the token changed; the old channel is stopped. The worker queues the first run at start-up, and each run queues the next, so a worker restart restores the chain after a dead run. The run's key is the day and a fingerprint of the token, so a worker that starts with a changed `T6_GOOGLE_CHANNEL_TOKEN` queues a run at once (the new channels carry the new token); a restart with the same token queues nothing more that day. The table `calendar_channels` holds channel ID, resource ID, expiry and a SHA-256 fingerprint of the token (not the token). The same run is the daily catch-up: it also lists every Bay calendar from its stored sync token and applies what it finds, as a notification would, so a lost notification is caught within a day (fact check #186, section 3; a calendar that cannot be read fails the run after the others were caught up, and the job retries). Check `t6 health` for dead `google.renew_channels` jobs.
- Sharing follows the `bookings` permission (#271). `person grant` or `person revoke` of `bookings` queues a `booking.calendar_sharing` internal job in the same transaction. The main worker (needs `T6_NOTION_TOKEN`, as the Person's Google email is on their Notion Contact) sets `writer` for holders and `reader` for other active staff on every Bay calendar, without notification email. Revoke sets `reader`; it never deletes an entry. A Person with no email on the Contact is skipped and counted (`no_email` in the job result). `person classify` and `person rebind` also queue this job (the kind decides who may edit; the bound Notion page holds the email). No person verb deactivates a Person yet; a Person who is inactive loses edit at the next daily run.
- Two things a grant does not do (seen live on 2026-11-17). No verb starts the sharing job by itself: it runs on a grant or revoke of `bookings` and once a day, so after an email is added to a Contact, repeat the grant or wait for the daily run. And Google does not put a calendar that a service account shares into the person's calendar list: each person adds each Bay calendar once, with the link `https://calendar.google.com/calendar/r?cid=<calendar id>` (the ids are in `T6_GOOGLE_BAY_CALENDARS`; keep them out of this repository). Until then the person has the rights but does not see the calendar.
- A daily internal job `google.reconcile_sharing` (queued at worker start; each run queues the next, like `google.renew_channels`) compares each Bay calendar's ACL with t6 and corrects drift (t6 wins). It reads emails only for active staff, and one failed lookup is counted (`lookup_failed`) and skipped, not fatal; in a run with a failed lookup no unknown writer is lowered, because it may be the Person that could not be read. It owns entries whose email is a Person's email, and it lowers to `reader` any `writer` whose email is no Person's (for example someone added by hand in Google) and any `writer` entry that is a group, a domain or the public (`default`) rule, because calendar sharing is the permission check for inbound edits. It never changes an entry with role `owner` (the calendar owner and the service account are both managers) or the service account's email in any role; other entries whose email is no Person's are left and counted as `unmanaged`. Each fix is logged as `calendar sharing fix: calendar=<hash> identity=<hash> role <from>-><to>` (logger `t6.integrations.google.sharing`; short SHA-256 hashes, no emails) and listed in the job result. Check `t6 health` for dead `booking.calendar_sharing` and `google.reconcile_sharing` jobs. With no calendar configured both jobs finish `skipped`.
- On a notification the worker lists the calendar's changes since the stored sync token (`calendar_sync_tokens`; a first list sets the baseline, a 410 falls back to a full list) and matches each event to its Booking by the event ID. An event t6 did not write is left alone.
- Calendar sharing is the permission check for inbound edits: only a `writer` can edit a Bay calendar in Google, and the reconcile job of #271 (`google.reconcile_sharing`) is what keeps `writer` equal to the `bookings` holders (it also lowers a hand-added writer who is no Person). If that job is dead or the calendar is shared by hand, the check is not true; watch `t6 health`.
- Google names no editor (Events resource, `docs/research/google-calendar-fact-check.md` section 4), so with the real adapter every edit has no known editor. It is accepted as made by a `bookings` holder: the actor is the internal service actor `google-calendar` (not a Person; no API secret can use it; it may run only `booking move`, `booking extend` and `booking cancel`), and the Activity entry says the change was made in Google Calendar and that Google does not name the editor. No Person is guessed. `booking move`, `booking extend` or `booking cancel` runs through the same rules as the verbs (event deleted: cancel; start or Bay changed or end earlier: move; later end: extend).
- When an editor is known (the fake, or a future source), the stricter rule holds: the editor must be a Person with the `bookings` permission whose Notion Contact email equals the editor's email (case-insensitive), and that Person is the actor; anyone else is undone with a note. The job needs `T6_NOTION_TOKEN` to read the emails.
- A clash (overlap), a named editor without the permission, or an event without a timed range is undone: the Booking stays as it was and the event is written back with `Note: change reverted: <reason>.` added to its description. A Booking change in progress (its `booking.calendar_sync` job is queued) makes the notification stale; it is skipped.
- No loop: an event whose start, end and Bay already equal the Booking is our own write coming back, and nothing runs. Each event version (etag, else updated time) is handled once (`calendar_event_versions`).
- Known limit: the Google Events resource names no last editor, so the audit trail says "Google Calendar", not who. Open owner question: accept this, or make the calendars view-only and revert every edit made in Google Calendar.

Workers can also poll internal jobs by setting `T6_DATABASE` to the local t6 SQLite database path. The worker polls that job table and its configured VPS queue in turn, and looks at the job table every 0.25 s while it waits between polls; the database must be shared with internal job submitters. Back up the database before upgrading. The main worker also requires `T6_GATEWAY_URL` and `T6_GATEWAY_SECRET` for linked-chat subscriptions and pulls; the secret must authenticate the `t6core` module. It reconciles subscriptions on startup and each worker poll, and retries gateway failures on a later poll. It stores message IDs and flags, and member IDs and presence, but no message content. The main worker with `T6_DATABASE` also handles `frameio.share_viewed`: route the Frame.io `share.viewed` webhook (`/webhook/frameio/shares`) to the `main` queue. The job carries the webhook body; a view of a share recorded on a Delivery writes one Activity entry per event, and any other share is dropped. The Frame.io worker never opens the t6 database.

## Drive sheets, practice and cutover

The API and main worker share these settings (keys only; credentials and sheet IDs
stay outside this repository):

- `T6_DRIVE_PROJECT_SPREADSHEET_ID`: the per-project source spreadsheet.
- `T6_DRIVE_TRACKER_SPREADSHEET_ID`: the tracker source spreadsheet.
- `T6_DRIVE_RECORDING_TOPIC_ID`: the recording channel topic (message_thread_id) inside the configured chat; unset admits the whole chat.
- `T6_DRIVE_DEBUG_CHAT_ID`, `T6_DRIVE_DEBUG_TOPIC_ID`, `T6_DRIVE_DEBUG` (`on` or `off`; unset means on while practice mode is on): the main worker's Drive debug topic, one gateway message per Capture edited as steps finish. Needs `T6_GATEWAY_URL` and `T6_GATEWAY_SECRET`. See the README's environment table.
- `GOOGLE_APPLICATION_CREDENTIALS`: the mounted service account key file.
- `T6_DATABASE`: the shared t6 SQLite database.
- `T6_PREVIEW_SIGNING_KEY`: the shared preview signing key.

Install the `drives` and `google` extras, enable the Sheets API, and share both
spreadsheets with the service account as viewer. Sheets requests use only the
`spreadsheets.readonly` scope. No source-sheet writes are made.

`drive reload` without workbook arguments reads both configured spreadsheets;
`--workbook` and optional `--tracker` keep the existing local workbook workflow.
Preview, then confirm with the same idempotency key. Existing `drives` permission
allows on-demand reloads. Practice mode is stored in the database, initially on;
Drive, Movement and Swing reads and successful replies include `practice`, and
reload replaces the practice Drive data.

With the project spreadsheet configured, the main worker queues `drive.reload`
at midnight in `Asia/Manila`, once per date. Each run queues the next night before
reading, and startup restores the schedule without duplicating it. A failed read
keeps the previous load; inspect `queue failed` for the failure. The nightly job
uses the same preview/confirm reload workflow.

For custodian Item messages and the daily Drive reminder, set
`T6_DRIVE_DM_CHAT_ID` and optional `T6_DRIVE_DM_TOPIC_ID` on the main worker
to the DMs and bots test channel topic during Practice. An unset chat ID sends
nothing during Practice. Set `T6_DRIVE_CUSTODIAN_PERSON_ID` on the API and main
worker to the registered custodian Person's ID for button authorization and,
after Cutover, private delivery. That Person must be active and have a positive
Telegram ID; the Practice target is ignored after Cutover. The worker uses `T6_DATABASE`,
`T6_GATEWAY_URL` and `T6_GATEWAY_SECRET`; sheet settings are not required.
It queues `drive.reminder` at 08:00 in `Asia/Manila`, once per date, and restores
the schedule on startup. A late startup runs today's reminder; obsolete dates
are skipped. Each run queues the next morning even if delivery fails.
The gateway notification key is `drive-reminder:YYYY-MM-DD`, so delivery retries
use the same key. The same message includes unfinished Inbox Items (including
Items cleared with None); with neither overdue Drives nor unfinished Items it
sends nothing. Practice messages say "Practice".

Each resolved Capture queues one `drive.item.notify` job per Item; Count lines
and captions still needing a fix send no custodian message. The worker sends
`/notify` with the post link, caption, optional `photo` (base64 file bytes), and
buttons, using `drive-item:<capture>:<item>` as the idempotency key. The Item
keeps the returned `dm_message_ref`. Approval queues an edit through `/edit`
using that reference, showing the outcome, with only an Undo button after a
settling Approval. For photo
messages the gateway must edit the caption. No new database migration is
needed for the message: the reference and edit digest live on the Item in Capture
JSON. Migration 86 keeps what `drive approve undo` needs on the accuracy log.

Each button uses the gateway's existing `text` and `payload` envelope.
The compact payload is `drive:<capture UUID hex>:<zero-based item>:<choice>`;
choices are `g1`, `g2`, `g3`, `new`, `skip`, `type` and `none`. After a settling
Approval the message has one Undo button, `drive:<hex>:<item>:u<approval number>`,
which dispatches `drive approve undo`; the message then shows the choices again,
each payload then carrying the number of undos before the choice
(`drive:<hex>:<item>:<undos>:<choice>`, so `Type it` still ends in `:type`) so that older buttons are rejected. A tap
passes the payload as the idempotency key (`drive-tap:<payload>`), with the undo count or the Approval number, which the
write checks again; the `inputs` of a `needs_person` answer carry both, and the gateway must replay them unchanged. The gateway forwards
these to the API's existing authenticated `POST /tap`, with its matching
`X-Telegram-User-Id` and `from.id`. Only the configured active custodian with
`drives` permission is accepted. Picks dispatch the existing `drive approve`
verb. `type` returns `needs_person`, `verb: "drive approve"` and `inputs` naming
the Capture, Item and `choice: "drive"`; the gateway collects a label or serial
and submits those inputs plus `typed` to `/v1/drive/approve` on behalf of the
custodian. Telegram prompting and photo rendering belong to the gateway repo.

`T6_DRIVE_AUTO_APPROVE` is independent of `T6_DRIVE_LIVE` and defaults off.
Setting it to `true`, `1` or `yes` suppresses the DM for an exact 0.95 guess only.
It leaves the Item in Inbox, open and pre-picked, until the custodian approves.

`drive overdue` is a reader verb returning the same oldest-first rows: Drive ID,
label, accepted serial, person, release date and days out. Only T6-owned Drives
whose last custody event is a dated release more than 30 Manila days ago count.
The output also carries `threshold_days`.
`drive list` items carry `last_movement_on`: the date of the Drive's latest custody
event (`YYYY-MM-DD`), or null when it has none.
Reads include `practice`, and reminder messages carry “Practice” while it is on.

**Cutover is a config setting (ADR 0010, decided 2026-11-24).** Set
`T6_DRIVE_LIVE=true` in the API and main worker env file and deploy. On start, t6
turns Practice mode off, stops the nightly reload and refuses every reload with rule
`cutover`; it reloads nothing at startup, so the last reload before the deploy is the
final load. The first live start is recorded in the database and is one way: removing
the setting later logs a warning and stays live. Then make the source sheets read-only
for staff; the adapter has no write scope to change their sharing.

Until the release that implements ADR 0010 (planned 0.6.27), the deployed 0.6.26 still
has the old `drive cutover` verb and ignores `T6_DRIVE_LIVE`. Do not run `drive cutover`;
it is being removed.

## CRM Sheet

The CRM keep-warm feature (spec #705) uses one Google Sheet. It is off until
`T6_CRM_SHEET_ID` (the Sheet ID) is set on the main worker; with the setting
absent nothing is read or written. The worker also needs `T6_DATABASE`,
`T6_NOTION_TOKEN` and `GOOGLE_APPLICATION_CREDENTIALS` (the same service account
key file as the Drive sheets).

This Sheet is the one place t6 writes to Google Sheets, so share it with the
service account as **Editor** (the Drive source spreadsheets stay Viewer).
The Sheet writer signs in with the service account only, with the
`https://www.googleapis.com/auth/spreadsheets` scope; the Drive reads keep
`spreadsheets.readonly`. t6 writes values only. Cyril sets up these tabs once
by hand (netops #185):

- `Log`: people type here, then press Sync. Its Project column has a
  data-validation dropdown from the list in `Projects!A:A`. Columns `Date`,
  `Project`, `Kind`, `Note`, `Link`, `By`, `Remind on`, `Done`; the Apps Script
  adds `Result`, `Entry ID`, `Revision` and `Row key`.
- `Projects`: hidden. Column A holds one line per open Lead and active Project,
  `Name · t6p_...`, sorted by name, from row 1 with no header. t6 rewrites the
  whole column; do not type in it.
- `History`: written by t6 (#713). Row 1 is the header `Date`, `Project`, `What
  changed`, `From`, `To`, `By`; one row per edit below it, newest first. t6
  rewrites the whole tab (columns A to F); do not type in it.

The `Projects` list holds the open Leads and the active Projects. A Project with
a CRM stage in the stage history (#709) is an open Lead unless that stage is
Lost. Any other registered Project is listed when its Notion Status is in the
incoming group (Leads, Negotiations, Proposal Made, Onboarding) or is In-Progress
or Airing. Standby, Archiving, Archived, Lost and unregistered pages are left out. The
main worker queues one `crm.sheet_sync` job after a `registry.sync` (registration)
or after a Notion edit of a Project's title or Status. Changes within five
minutes share one job; the job rebuilds the column from Notion, writing the new
lines before clearing the rows below, so a failed write leaves the old list and
is retried (see `queue failed`).

The `History` tab is kept the same way by `crm.history_sync`, queued when a
Notion edit touches Status, Lead Owner, Delegate Producer, Line Producer,
Prod Coor/Supe or Studio. Each edit of a Lead is stored once (by Notion event and
property) in `crm_edit_history`; Contact and Studio names are read from Notion at
the time of the edit, and By is the Notion editor's name. A Project that is not
in a CRM stage is ignored. From is blank for a relation t6 has not seen before.

### CRM log, Sync

The record of contacts, quotes, bills and reminders is the CRM log in the t6
database (#925), not the Sheet. Entries are written with `crm log`, `crm update`,
`crm done` and `crm cancel` (any active staff Person; each applies at once and
adds an append-only version), read with `crm entries PROJECT`, or recorded from
the `Log` tab with its Sync button. `project crm-links PROJECT` (operator), the
links card, last contact and the reminders all read the database.

The buttons are `apps-script/crm-sheet/` (see its README). Each press is a signed
POST to `/webhook/sheets/crm`: add the route to the edge's routes file (verifier
`sheets_hmac`, secret from `T6_CRM_SHEET_SUBMIT_SECRET`, job kind
`sheets.crm_log`, queue `main`; see [edge-routes.example.yaml](edge-routes.example.yaml)).
Signing is as for the Concerns sheet above. The body is
`{"id": "<unique per click>", "email": "<clicker's Google email>", "action": "sync" | "import" | "refresh"}`.
`sync` is `import` and then `refresh` in one job; the other two stay for the script that sends them.
The main worker (`T6_DATABASE`, `T6_CRM_SHEET_ID` and the service account key)
reads the tab, applies the rows as actor `sheet:<email>` and writes `Result`,
`Entry ID` and `Revision` back; for a row put on top of others' changes it writes
every field of the new version. It reads the tab again right before writing: a
row is found by its `Row key`, and text typed meanwhile is left as it is. A Sync can still overwrite text typed
in the moment between that read and the write, because Google Sheets cannot
check and write in one step.

After the first deploy of #925, press the CRM button once. Until then the database holds
none of the rows already typed in the tab, so last contact, links and reminders
do not see them.

### Staff pipeline page

The API's public listener serves `GET /panel/pipeline` (the page, no data) and
`POST /panel/pipeline/open` (body at most 8,000 bytes). It signs a viewer in the
same way as the lists panel (`T6_TELEGRAM_BOT_ID`,
`T6_TELEGRAM_MINIAPP_PUBLIC_KEY`), so it opens as a Telegram Mini App. The edge
must route both paths to the API, and the Mini App must be registered with the
bot (private deploy repository). It changes nothing.

The access list is the `pipeline` permission: `person grant PERSON_ID pipeline`
adds a person and `person revoke` removes them from the next request on. The page
shows billing, so grant it only to people who follow up on billing. The read
behind it is `crm pipeline` (also `POST /v1/crm/pipeline` and
`t6 crm pipeline`).

The same permission shows billing entries everywhere else: `crm entries`,
`crm update`, `crm done`, `crm cancel`, `project activity`, `project crm-links`
and `project links`.
Without it they are left out, also for `admin` and for services. The registry's
audit route (`GET /registry/projects/{id}/audit`), which only services read, never
shows them. A `project links`
lookup by chat never shows billing, because everyone in the chat reads the answer.
The notes of all other entries need the permission too, because they can hold client
names: without it the `crm` verbs answer `note: null`, with `note_hidden: true` where
there is one. A writer still gets back a note they sent in the same request.
Two places do not use the permission: the reminders in the daily DM, notes included, go to
the roles below, who can finish them with its buttons, and the `Log` tab shows all
entries to whoever can open the Sheet.

### Google accounts for signing in

The owner sets the Google address a Person signs in to the CRM web app with,
and nobody else can (`admin`; no AI agent). Each command previews first; run it
again with the preview's `--idempotency-key` and `--confirm` to save.

    t6 person set-google PERSON_ID --email ADDRESS
    t6 person set-google PERSON_ID --remove

`person get` shows the address as `google_email` to a caller with `admin`.
The address on the Notion Contact is not used.

### CRM web app (spec #978)

The API in full mode serves the web app on its public listener, under `/crm`. A
person signs in with Google; the page shows their name and **Sign out**. The CRM
data comes with #1019. The Telegram lists panel does not use it.

| Path | Method | What it does |
| --- | --- | --- |
| `/crm` | GET | The page. It holds no data. Without a session it shows the sign-in screen. |
| `/crm/sign-in` | GET | Sends the browser to Google. |
| `/crm/callback` | GET | Google sends the browser back here. |
| `/crm/data` | POST | What the page shows: today the signed-in Person's name. 401 without a session. |
| `/crm/sign-out` | POST | Ends the session. |

The web server must route all five to the API. The edge server
(`T6_SERVER_MODE=edge`) does not serve them, and `load_routes` refuses a route
file that names `/crm` or a path under it. The web server also sets the limits on
the number of requests.

Settings of the API:

| Setting | Value |
| --- | --- |
| `T6_CRM_PAGE_URL` | The full `https` address of the page, ending in `/crm`, for example `https://crm.example.com/crm`. |
| `T6_GOOGLE_SIGNIN_CLIENT_ID` | The client ID of the Google sign-in client (type "Web application"). |
| `T6_GOOGLE_SIGNIN_CLIENT_SECRET` | Its secret (ADR 0003). |

Register the page address plus `/callback` as the authorized redirect address of
the Google client. The API reaches Google at the addresses of its
[discovery document](https://developers.google.com/identity/openid-connect/openid-connect).
With none of the three settings the page says "Sign-in is not set up." With only
some of them, or an address that is not `https`, the API does not start. The
server needs the `server` extra (`cryptography`, to check Google's signature).

Who gets in: an active Person with the `pipeline` permission (`admin` alone is
not enough) whose Google address is set as above. The first sign-in stores
Google's account ID, and from then on only that ID decides. A session lasts 14
days from the sign-in. It ends sooner at sign-out and when the Google address is
changed or removed. The permission and whether the Person is active are checked
on every request: an inactive Person gets nothing, and that request deletes their
sessions. Each sign-in is in the history of the Person
(`crm_sign_in`, with the time). No address, token, code or cookie is logged.
`/crm/data` and `/crm/sign-out` take only requests whose `Origin` is the page's.
Every answer under `/crm` is `no-store`, cannot be framed, and allows no script
from elsewhere.

### Daily CRM DM

**With `T6_CRM_CARDS=1` the daily DM stops** and a weekly message replaces it (#987): see Monday message below. The rest of this
section, down to Snooze, is the DM sent while the switch is off.

At 10:00 Manila the main worker sends each Lead Owner one Telegram DM through
the gateway with their cold Leads (stage, days since last contact, open
Concerns, a missing client role or Studio). It is on when `T6_CRM_SHEET_ID`,
`T6_CRM_DEFAULT_OWNER_PERSON_ID` (an active Person with a Telegram ID; it gets
Leads with a blank Lead Owner), `T6_GATEWAY_URL`, `T6_GATEWAY_SECRET`,
`T6_NOTION_TOKEN` and `T6_NOTION_PROJECTS_DATA_SOURCE` are all set, and off
otherwise. Leads are cold after 28 days (Leads), 7 (Negotiations), 3 (Proposal
Made) and 2 (Onboarding) without contact. A log entry dated later, or a stage
change, restarts the count; a Lead with neither counts from when it was
registered. A Lead Owner who is not a Person with a Telegram ID is treated as
blank. Nobody with nothing due gets a message.

For a trial run, set `T6_CRM_DM_TRIAL_PERSON_ID` on the main worker: that Person
gets every item, each with who it is for, and nobody else gets a DM. Quotes and
billing still need a role below to appear. The API reads it too, for the CRM
cards (`docs/operator-actions.md`), so set it there as well.

A log entry of kind `quote` or `billing` with a Remind on date is a reminder from
that date (Manila) until it is done, whatever the Project's stage, and joins
the same DM under "Reminders". Each reminder has Done and Undo buttons for a
recipient who is a Person (payloads `crm-done:<entry>:<revision>` and
`crm-undo:<entry>:<revision>`, which the gateway forwards to `POST /tap`; up to
45 reminders get buttons). A button on an entry changed since the DM was sent is
refused with "Changed since your last refresh"; a person's own Done and Undo
taps do not count as a change. Quotes go to the Post Producers
(`T6_CRM_POST_PRODUCER_TELEGRAM_IDS`); billing goes to them, the Accountants
(`T6_CRM_ACCOUNTANT_TELEGRAM_IDS`) and the Finance Heads
(`T6_CRM_FINANCE_HEAD_TELEGRAM_IDS`). Each is a comma list of Telegram user IDs,
not Persons; a holder who is also an active Person gets one DM with everything.
An unset role gets no reminders, and a non-numeric ID stops the worker at
startup. Set the three on the API too, with the same values: it accepts the
buttons of a billing reminder only from these roles or a holder of the
`pipeline` permission. A non-numeric ID there makes every button of the DM fail.

### Monday message

With `T6_CRM_CARDS=1`, the same job sends on Mondays at 10:00 AM Manila, and nothing on other days. Each person with quiet Leads
(days since last contact: Leads 28, Negotiations 7, Proposal Made 3, Onboarding 7) gets one message naming at most five, with how many
more there are, and one button, **Quiet Leads**. Up to three are from the later stages (Onboarding, Proposal Made, Negotiations), the
rest from Leads; a place one group cannot fill goes to the other. Those shown longest ago come first, never shown before all; ties go to
the later stage, then the quietest. A Lead counts as shown only when the gateway accepted the message.

The button opens a review card for one Lead at a time, with **Call**, **Message**, **Meeting**, **Ask in 2 weeks**, **Ask in 6 weeks**,
the move to the next stage, **Next** and **Undo last**. Leads go to the Lead Owner, else the default owner, with the snooze cover
below. In a trial run a role listed in `T6_CRM_LIVE_ROLES` (`lead_owner`, or `post_producer` for covered Leads) gets its own message and
the trial Person gets the rest. A `tg:` role holder gets the text without the button. Quote, billing and missing-code reminders are not
in this message yet. The main worker needs the same settings as for the daily DM.

### Snooze

`crm snooze --until DATE` pauses the caller's own CRM DMs through that date
(Manila, inclusive; required, at most 30 days from today); `crm unsnooze` ends
it early. Both are open to any active staff Person and audited. With
`T6_CRM_CARDS=1`, `/snooze` does the same with buttons
(`docs/operator-actions.md`, CRM cards). While someone
is snoozed, their items in the DM (cold Leads and due reminders) go to the Post Producers
(`T6_CRM_POST_PRODUCER_TELEGRAM_IDS`; one who is a Person can be snoozed too) who are not snoozed, each
with a "Covering for NAME" line, else to the default owner. The default owner's
own items go to the Post Producers, and stay with the default owner when none
is available; a snooze never drops an item. A billing reminder stays with the
snoozed person if the default owner has neither a billing role nor the `pipeline`
permission. A snoozed Post Producer's own Leads
go to the other Post Producers, else the default owner. The person's items
return on the day after the end date, with no job needed.
