# API read verbs

The API owns the Notion token. Set `T6_READ_DATA_SOURCES` to the path of a
server-side JSON object whose keys are `projects`, `contacts`, `job_orders`,
`deliverables`, `meeting_notes`, `cameras`, `studios` (read only by `t6 admin
privacy-registry`; no read verb uses it), and `external_links` (read once by
`t6 admin media migrate`; no read verb uses it), `package_specs` (`deliverable
deliver`, `package prepare`, `vfxprep prepare`) and `show_profiles` (`vfxprep
prepare`); values are
Notion data source IDs. Configure only the sources the deployment uses.
`T6_NOTION_TOKEN` is also set on the API host. Neither source IDs nor Notion
filters are accepted in read requests.

Set `T6_READ_PRIVACY_REGISTRY` to the path of `privacy_registry.json`, one
server-side file for both masked reads and LLM calls (`/v1/llm/run`, `decide`,
`filter`):

```json
{
  "people": [{"name": "Ana Cruz", "aliases": ["Ana"], "handles": ["@ana"]}, "Client Corp"],
  "projects": [{"name": "Show A", "code": "SHA"}],
  "ids": []
}
```

`people` and `projects` entries are a plain name or an object; `ids` are
strings to hide whole. The first format, a JSON array of client names such as
`["Client Corp"]`, still loads. Keep the file current: the API can mask only
names in it. For a reader with neither the `operator` nor the `unmasked`
permission, the API replaces registered names consistently throughout each
read response. Callers with either see the original data; `unmasked` grants
nothing else, so a service such as `reports` can read real names without the
write verbs `operator` opens. The MCP server stays masked.
Reads containing names fail closed for masked callers if the registry file is not configured;
use `{"people": [], "projects": [], "ids": []}` if there are no names to mask.

Build the file with `t6 admin privacy-registry`, run inside the API container
(it reads Notion directly, with the API's `T6_NOTION_TOKEN`, and
`--data-sources` defaults to `T6_READ_DATA_SOURCES`, which must name `studios`
and `projects`; add `contacts` to hide Contacts too):

```
t6 admin privacy-registry --output /path/to/privacy_registry.json
```

Each Studio name and alias, then each Contact (name, aliases, Telegram handle),
becomes a person; each Project becomes a project with its code. Spaces are
collapsed, blanks dropped and repeats kept once. Without `--output` it prints
the JSON to stdout; with it, the file is written to a temporary name and renamed,
so the API never reads half a file. Only counts go to stderr. The API reads the
file at start and again when the file changes (a new modification time or size)
for masked reads and for every LLM call, so a rebuild needs no restart. A file that
cannot be read (missing, not JSON, wrong shape) keeps the last good list in use
and logs one line, `t6.server: read privacy registry not reloaded (<error type>)`.
The LLM service shares this file when the API starts with `T6_READ_PRIVACY_REGISTRY`
set; the `privacy_registry` entry in `T6_LLM_CONFIG` is then not used.
`t6 health` shows the list under `api.privacy_registry`: `names` in use (people
and projects),
`age_seconds` of the file they came from, and `reload_failed` (a later file was
refused). A Studio added after the last rebuild is not masked until the
next rebuild; a growing `age_seconds` is the sign that the rebuild has stopped.

A Project is added by itself: when a Project start is applied, and when a Project is registered or
changed (`/project`, `project` verbs), the API queues a `privacy_registry.rebuild` job on the main
queue. The main worker runs it when it has `T6_NOTION_TOKEN`, `T6_READ_PRIVACY_REGISTRY` and
`T6_READ_DATA_SOURCES` (the same file path and data sources the API uses, so the worker needs the
same volume), reads Notion and replaces the file in one step. The job holds no name, and its result
and logs hold counts only. A main worker without those variables leaves the job queued.

To check a public repository for the same names, print a plain denylist from
an existing file:

```
t6 admin privacy-registry --denylist-from /path/to/privacy_registry.json > /path/outside/the/repo/denylist.txt
```

It reads only that file (either format), with no Notion call and no
`T6_NOTION_TOKEN` or `T6_READ_DATA_SOURCES`. Stdout holds each person's and
studio's name, aliases and handles (without the leading `@`) and each project
name, one per line, once each (case ignored), spaces collapsed and sorted; this
is the form `scripts/public_repo_safety.py --names-file` reads. Left out: names
shorter than 4 characters, names made only of ordinary words
(`t6.privacy.words.is_ordinary`; words are split at spaces, `-` and `_`), all
project codes, and `ids`. Stderr holds only the counts, kept and left out for
each reason. A missing or damaged file, or an empty list, exits with status 2
and prints nothing to stdout; a shell redirect still creates the empty file, so
check the status. `--denylist-from` cannot be combined with `--output`.

`departments` and `standing-cc` do not contain client names and do not require this file.

A masked answer does not say that it is masked. A caller that must not pass masked names on (the
shift report goes to a group) makes its client with `Client(require_unmasked=True)`, which sends the
header `X-T6-Require-Unmasked: 1`. The API then refuses every call of that client with rule `unmasked`
when the caller has neither `operator` nor the `unmasked` grant, before it reads anything.

`text withhold` takes up to 200 texts and returns each, in order, with labelled credential values
(`password`, `passcode`, `pass`, `pin`, `pw`) replaced by the placeholder, and `withheld`, the count.
It stores nothing and reads nothing. An app calls it before it shows message text outside the chat the
text came from (the watchdog's ops post and dry-run plan). The rule is `t6.privacy.withhold`.

`schedule snapshot` (#722, spec #694; role `operator`, which a service gets by grant; `t6 schedule snapshot --spreadsheet-id ID --tab-title TITLE [--year N]`;
`Client.schedule_snapshot`) reads one tab of a Client Sheet and returns a `ScheduleSnapshot/v1` (or an
`unsupported_layout` result) from the extractor described in `docs/schedule-monthly-calendar.md`. The API signs in with the
service account named by `GOOGLE_APPLICATION_CREDENTIALS`, so an app or the CLI never holds a Google credential; the sheet
must be shared with that account. The path is read only: the sign-in asks for the `spreadsheets.readonly` scope and every
Sheets request is a GET. It makes three: the workbook's tab list (titles, IDs and grid sizes only), one `spreadsheets.get`
limited by `ranges` and `fields` to the selected tab's merges and background colours (no grid data for any other tab), and
`values.get` for the tab's whole grid. It calls no browser, Instagantt or LLM. The tab's grid size is the coverage target
(`rows_total`, `columns_total`): a read that ends early, or a failed merge read, is an incomplete snapshot, never a smaller
schedule. A failed sign-in, tab list or values read is refused with rule `google`, a missing credential with rule `config`. Sheets
gives no cheap revision, so `source_revision` is the content fingerprint. `year` is optional and is the year of the first
month block; without it the verb passes today's date as the extractor's `reference_date`, which limits year inference to the
year before, of and after it. Unlike the Notion reads it is not an MCP tool, and the response is not name-masked: it holds the client's task
text, so only an operator, or a service granted `operator`, may call it.

Inputs and outputs are in `t6.verbs` and the `t6 commands --json` catalogue;
call them with the matching methods on `t6.client.Client`. Each call returns a
standard verb outcome or `Unavailable`. Related entities use T6 IDs where a
binding exists and Notion page IDs otherwise; `page_id` always remains the
Notion page ID. A Project reference may be its T6 ID or an active or legacy
page ID. Project rotation is registry-owned and is never inferred from status.
`project list` and `project get` return the end of each date range in
`playdate_end`, `submission_deadline_end` and `archival_deadline_end` (`None`
when the date has no end; a range end is returned as Notion holds it, with its
time when it has one) and `prod_coor_supe_ids`, the people in `Prod Coor/Supe`
as T6 Person IDs where bound. `jo list`, `jo get` and `jo find` return
`project_ids`, every related Project in Notion's order, beside `project_id`,
the first.
A date with a time and no offset is returned in the `time_zone` Notion holds
for it (an aware time); with no offset and no zone it stays naive, the
workspace time. `jo list` Health is `null` when the formula gave no value and
`""` when it computed an empty string. `project_code` is the registry's value
(ADR 0001); `notion_project_code` is the code as the Notion property shows it,
and an empty registry code does not fall back to it.
`jo find` takes exactly one of three forms (else rule `input`): `telegram_key`;
`chat_id` with `message_id`, from which the API builds the Telegram Key; or
`project` (T6 ID or page ID) with `number`, the duplicate key, answered with the
Job Orders that share `<Project page ID>|<number>`. The reply is the same list.
`jo draft` (operator only; not on the MCP server; writes nothing; spec #791) takes
`line`, `<Project Code> <task words>[, for <Name>]`, and an optional `date`
(YYYY-MM-DD, today in Manila otherwise). It resolves the Project from the first
word, takes the next number as the highest in that Project's Job Orders plus one
(stepped up while `jo find` shows it taken; gaps stay), finds the assignee's
Telegram handle, adds the standing cc, and lays the draft out with the Job Order
formatter. The reply has `text`, `findings`, `number_note` (for example
`#119 (last: #118 COOR)`), `copied_from`, `questions` and `report` (total and
per-step time in milliseconds, and a `jev` entry with model, tokens and cost; ids,
numbers and step names only). Code picks up to 12 of the Project's past Job Orders
by words shared with the line (Task, Purpose, Mode of Transfer), and one Jev
Decisions call (`jo-draft-match-v1`) over masked text marks each match, maybe or
no. The best `match` fills Department, Purpose, Watermark, Mode of Transfer, Link
Settings and Notes, Source only when it is a fixed place (drive, PIX, share), and
the deliverable code when the line has none; `copied_from` names that Job Order.
A second Jev call (`jo-draft-lookups-v1`) then picks extra lookups, run right away: `person find` for another capitalised name in the line and `jo get` for one more past Job Order in full. The report's `lookups` entry counts and names them with the Jev model, tokens and cost; when Jev fails none run. Credentials in a copied field are replaced by a withheld note. With no match, or when Jev is not configured, fails or times out, those fields
stay `(?)` and the draft still comes back. Deadline is always `(?)`. Jev gives no
cost, so `jev.cost` is `unknown`. An unknown Project, a missing `for <Name>`
or an unknown person is refused with rule `project` or `person`.
Reads return the results of the Studio status and flag rules, so apps do not
evaluate these rules. `project list` and `project get` add `status_key` (the
Status without emoji and punctuation, lower case), `status_group`
(`in_progress`, `on_hold`, `incoming` or `null`), `snapshotted` (false for
Archived and Lost), `missing_roles` (the empty role attributes, in report
order; empty unless the Status is In-Progress, In-Progress TVC or Airing),
`relevant_dates` (the date attributes that matter for the Status),
`health_missing` and `health_rank` (of the `Project Health` select: Critical 0,
At Risk 1, On Track 2, Incoming 3, any other value 4, blank 5), `psr_group` (`archiving`,
`incoming`, `critical`, `at_risk` or `on_track`: Status Archiving or an archiving Stage first, then
an incoming status group, then Project Health, a blank or unknown Health being `on_track`),
`reviewed_every_psr` (true for In-Progress, Airing and every `archiving` Project; false for
In-Progress TVC) and `status_unknown` (true when the Status is none of the 13 live options; Archived
and Lost are known). The three are computed on each read, never stored. `project list` also filters on
`status_group`. `jo list`, `jo get` and `jo find` add `status_group`
(`not_started`, `started`, `cancelled` or `null`), `active`, `done` (true when the status is
Done; `active` is false for Done and Cancelled, so `done` tells them apart), `health_flags`
(Blocked, Delayed, Urgent, ignoring emoji) and `health_name` (Closed, Blocked, Delayed, Urgent,
Advanced or On Track, read by its words, ignoring emoji; `null` when blank). `project flags` also takes `as_of`
(an ISO date, default today in Manila), `lead_warning_days` (default 30) and
`stated`, a map of `playdate`, `submission_deadline` or `archival_deadline` to
an ISO date the caller read from the PM Notes for a blank property, or `null`
for a fuzzy value. A stated date is not missing and is judged like the
property's own; `null` is never overdue. In place of `project` and `stated` it
takes `projects`, a list of up to 500 `{project, stated}`; the Projects are
read once and the reply is `projects`, one `{project, found, flags,
missing_roles, sanity}` for each in the same order (`found: false` with no
other key for a Project that is not there). Its reply keeps `flags` and adds
`missing_roles` and `sanity`: one `{kind, first, second, first_date,
second_date, from_notes}` for each date problem (`submission_before_playdate`,
`archival_before_submission`), where `from_notes` is true when a stated date
causes it. No sentence is returned; the wording stays in the app.
`person list` filters on `registered` (has a T6 ID or not) and on `kind`
(`staff`, `freelancer`, `client` or `vendor`, the registered Person's kind; an
unknown kind is an input error, and a Contact with no T6 ID never matches).
`jo list` supports `project`, `assignee` and `status_group` (`not_started`,
`started`, `cancelled`, or `active`). `no_project` returns only the Job Orders
whose Notion page has no Project, oldest first, with an empty `project_id`; it
is the list of Job Orders raised with no Project that wait for a coordinator.
It cannot be combined with `project` (rule `input`). Meeting Notes can be filtered by Project,
inclusive `since`, exclusive `before`, exact title, title prefix and readiness;
their body is a tree of typed blocks. `external-link find` takes a typed
external reference, not a Notion filter.

The following table maps the library and Notion reads that the apps made before
they moved onto the API to the verb that answers each. It also calls out writes,
which do not become reads merely because the old code used a Notion client.

| Draft | Draft call or use | API verb |
| --- | --- | --- |
| [gateway #86](https://github.com/mclbautista/t6-sixto-gateway/pull/86) | `Contacts.list()` | `person list` |
| gateway #86 | `Contacts.get(page_id)` | `person get` |
| gateway #86 | `Contacts.set_telegram_user_id`, `Contacts.create` | Writes; outside this read ticket. |
| [watchdog #140](https://github.com/mclbautista/t6-jo-watchdog/pull/140) | `ContactReader.list()` | `person list` |
| watchdog #140 | `ProjectReader.list()` | `project list` |
| watchdog #140 | `DeliverableReader.for_project()` | `deliverable candidates` (every Deliverable page of one Project, with `page_id`, `name`, `status` and `deliverable_class`; `deliverable list` stays the registry list) |
| watchdog #140 | `get_departments()` | `departments` |
| watchdog #140 | `JobOrders.get()` | `jo get` |
| watchdog #140 | `JobOrders.find_all_by_telegram_key()` | `jo find` |
| watchdog #140 | `standing_cc()` | `standing-cc` |
| watchdog #140 | `JobOrders.create()` | `jo raise` (preview/confirm, #194). |
| [reports #116](https://github.com/mclbautista/t6-notion-reports/pull/116) | Contact data source query for names and handles | `person list` |
| reports #116 | Project data source query for snapshots | `project list` |
| reports #116 | Job Order data source query for snapshots | `jo list` |
| reports #116 | Meeting Notes queries by title, date or readiness; `list_block_children` for note bodies | `meeting-notes list` |
| reports #116 | Project data source description for leave and upcoming notices | `studio notices` |
| reports #116 | `link_timelines()` | `external-link find`, now answered from Media locations (kind `instagantt-project`); `media list` is the replacement |
| reports #116 | Meeting Notes create, append, trash and mark sent | Writes: `meeting-notes create`, `append`, `trash` and `mark-sent` (permission `minutes`). |
| [munki #17](https://github.com/mclbautista/t6-munki-repo/pull/17) | Imports `t6.integrations.notion.writes` result types; its `Fleet.sync()` performs Bays matching and writes internally | No direct `t6.integrations.notion` read call in the draft. Fleet sync is a write: `machine sync` (permission `fleet`); `machine list` reads the Machines. Other Bays properties: `machine edit` (permission `bays_edit`). |

The registry also exposes `project get`, `project resolve`, `person find` and
`camera get` for the apps and other clients.

`person find` answers one `mention`, or a list of up to 50 `mentions` in one call
(one read of the Contacts, one result for each name in order). `suggest: true`
makes `candidates` up to 3 suggestions at 0.60 or more, even after an exact match.
`prefer_telegram: true` searches the Contacts that have a Telegram user ID first.
A request with both `mention` and `mentions`, with neither, or with more than 50
names is refused with rule `input`. See the README for the rule differences from
the apps' old matching. The table records
what the referenced drafts actually called, including their local wrappers.

`person list` and `person get` return the Person's kind, one of `staff`, `freelancer`,
`client` or `vendor`. A freelancer does not have the staff role.
Every `person list` item also has `master_brief` (boolean): true when the
registered Person gets the master brief, false otherwise, including a Contact
with no T6 ID. `person master-brief` turns it on or off for a registered Person.

`project resolve` takes `text`, and an optional `in_text` (default `false`).
With `in_text` true, `text` is longer text (for example `AB-101 pilot cut`) and
the verb finds the one known Project Code in it, as a whole token, case
insensitive, longest code first, with the registry rotation rule applied to that
code. No code gives `reason` `no_code_in_text`; several distinct codes give
`several_codes_in_text` with their Projects as candidates. It never falls back
to a name match. With `in_text` false the reply is as before.

### Concern brief replies

`concern for-message` accepts `chat` and `message_id` as strings and returns
`concern_ids` (an empty list for an unknown message). A brief sender can record
each Concern on a sent message with `concern record-message`, using the usual
preview and confirm flow. The sender of the brief (the reports app) calls this
after sending it, with `brief_date`, so that `concern counts` can tell which Concerns were sent.

For a reply, the relay selects a Concern from that lookup and calls `concern
note` with `concern`, `text`, `from_reply` in `<chat>:<brief message id>` form,
and `message_id` for the reply itself. The gateway must authenticate on behalf
of the replier. The write uses preview and confirmation; an unmapped reference
is ignored without storing the text. A message carrying several Concerns has a
separate mapping for each, and the relay must select the intended Concern.

### Concern text and the open list

A Concern holds `text` (the line the brief shows), `source` (`person`,
`pm_notes_scan`, `date_rule`, `flag_rule`, `pm_notes_read` or `leave`) and
`closed_at` (empty while open). `owner_id` may be null and `waiting_on` may be
empty. `concern list` with `open: true` returns every Concern that is not
closed, oldest first, optionally for one `project`. Each item holds `id`,
`project_id`, `owner_id`, `waiting_on`, `text`, `source`, `anchor`, `as_of`,
`opened_at`, `evidence_at`, `state`, `settles_id`, `age_seconds` and `chronic`
(open longer than 28 days). Exactly one of `raise_at_psr` and `open` must be
true, else rule `input`. `raise_at_psr` lists every Concern that is not closed, oldest last evidence first; each item holds `id`, `project_id`, `owner_id`, `waiting_on`, `age_seconds` and `evidence_at` (the time of its last evidence). Age never decides inclusion. `text`, like
`waiting_on` and `anchor`, is masked for a caller without real-name access, so a
caller that renders names needs the `unmasked` permission and the `reader` role.

Both modes also return `pending`: every Concern with a pending close (a Close
or a Done line the next PSR decides), oldest first, optionally for one
`project`. A Concern with a pending close is only in `pending`, never in
`concerns`, so a consumer reads both lists from one call. A `pending` item holds
the same fields as an `open: true` item (`id`, `project_id`, `owner_id`,
`waiting_on`, `text`, `source`, `anchor`, `as_of`, `opened_at`, `evidence_at`,
`state`, `settles_id`, `age_seconds`, `chronic`) in both modes, plus:

- `close_by`: the T6 Person ID of the Closer, or null for a Done line.
- `close_by_name`: that Person's Contact name, or null when it cannot be read.
- `close_at`: when the close was made (Unix seconds).
- `close_source`: `close` (a Closer through `concern resolve`) or `done_line`
  (a PM Notes line the scan read as settling it).
- `close_quote`: the Done line's words, or null for a close.

```json
{"outcome": "done", "result": {
  "concerns": [{"id": "t6c_...", "project_id": "t6p_...", "owner_id": "t6n_...", "waiting_on": "client", "age_seconds": 1209600, "evidence_at": 1795000000.0}],
  "pending": [{"id": "t6c_...", "project_id": "t6p_...", "owner_id": "t6n_...", "waiting_on": "lab",
               "text": "Waiting on lab for the DCP", "source": "pm_notes_scan", "anchor": "Waiting on lab for the DCP",
               "as_of": "2026-11-20", "opened_at": 1795500000.0, "evidence_at": 1795600000.0, "state": "open",
               "settles_id": null, "age_seconds": 345600, "chronic": false,
               "close_by": "t6n_...", "close_by_name": "A. Closer", "close_at": 1795800000.0,
               "close_source": "close", "close_quote": null}]
}}
```

The Monday 21:00 autoscan applies a pending close made before that Monday 08:30
Manila unless a dated line continued the Concern first (a veto). `concern
reopen` on a Concern with a pending close is Undo and removes it from `pending`.

### Concern observe

`concern observe` is a write that a scheduled app calls once for each run:
`run_date` (the brief's date in Asia/Manila), `findings` (`project`, `text`,
`source` of `flag_rule`, `pm_notes_read` or `leave`, optional `owner` and
`waiting_on`), `unavailable` (`project` and `source` pairs that could not be read),
`dry_run` and a required `idempotency_key`. `project` is a T6 Project ID or a
Notion page ID the registry knows. The reply has, for each Project, `open` (every
Concern that is not closed, oldest first: `id`, `text`, `source`, `opened_on`,
`age_days`, `weeks`, `chronic`, `state`, `seen_this_run`) and
`closed_since_last_run` (`id`, `text`: closed by any path after the run of the
previous `run_date` was stored, else in the 7 days before), and `counts`: `new`,
`known`, `not_seen`, `unavailable`, `skipped`, `projects_with_both` and `closed`.
The run closes nothing unless the server has `T6_CONCERN_OBSERVE_CLOSES` on. The
reply names Concern text, so it is masked for a caller without real-name access.

### Concern counts

`concern counts` is read only (role `reader`) and returns counts, never text,
names or Project names. Input: optional `since` and `until` (ISO dates; the default
is the last 12 run dates) and optional `project` (a T6 Project ID or a Notion page
ID), which limits every count. The reply has `runs`, one for each `run_date`
oldest first, each with `listed`, `sent`, `new`, `closed`, `age_buckets` and
`by_source`, and for the range `closed_in_range`, `median_days_open` (days between
`opened_at` and `closed_at`) and `still_open`. A Concern is `listed` on a date when
a real `concern observe` run for it returned the Concern in `open`; it is `sent`
when `concern record-message` recorded a message for it with that `brief_date`.
`listed` starts at the first real run after the switch.

### Drive reads

`drive list`, `drive get`, `drive find`, `drive shipments`, `drive shipment`,
`drive exceptions`, `drive catalog-snapshots`, `drive catalog-diff` and `drive catalog-at` are read only. Every Drive they return carries a `version`, a
digest of its facts, to pass back as `expected_version` to `drive edit`. `drive
list` carries each Drive's `open_assignments`, so the inventory needs no `drive
get` per row. `drive get` shows each Assignment's `remarks`. `drive shipment` returns
the Drives' facts as they were at release and the `recipient`; for a shipment with
no kept facts it returns the current facts and `facts_at_release` is false. See
`docs/drive-identity.md` for the write side. `t6.client.APIError` carries the HTTP
status of the response as `status`, so a caller can tell a 5xx from a 4xx.
`drive find` takes `serial` or `qr_code`, `drive list` takes `office_location`, and the
three catalog reads show a Drive's scans; see the catalog section of `docs/drive-identity.md`.
