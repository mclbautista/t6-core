# T6 domain glossary

Terms used in code, issues and tests. Use them one way only.

## Drive

A **physical external drive**: a portable drive or a powered desktop drive,
owned by T6 or by a Studio, that carries footage or deliverables for a show.
Modelled in `t6.drives`.

- A **Drive ID** is a permanent opaque identifier, `t6d_` plus a UUID4 hex
  suffix, issued at creation. Equality and all store references use this ID.
- An **accepted serial** is an optional, correctable fact, unique across
  Drives. Normalization removes bracketed notes, trims and upper-cases.
  Exact serial lookup matches accepted values only, never labels or descriptions.
- A **suspected serial** is an explicitly uncertain candidate. It can conflict
  with other accepted or suspected values. Accepting it requires explicit
  promotion and the accepted-serial uniqueness check.
- A Drive without an accepted serial is still a full Drive, not provisional.
  It needs some meaningful identifying detail. Serial edits preserve its ID,
  Assignments, custody history, shipment membership and derived status.
- **Needs review** and a general **review note** represent other doubts; they
  impose no additional workflow restrictions. There is no automatic merge.
- A Drive is not a Notion entity; it has no Notion row. Its owner is T6, a
  Studio (a Notion page ID) or unknown. Unknown is not T6; the workbook
  importers record it because a sheet row gives no evidence of ownership.
- "Drive" never means Google Drive. Always write **Google Drive** in full for
  the cloud storage service.
- The **OCF Drive Planner** keeps its name. It plans storage for original
  camera files and is not about Drive records.
- **DriveStore**: the interface where Drive records live. The t6 database
  implements it as `t6.drives.sqlite.SqliteDriveStore`; the custodian's web
  app (spec: mclbautista/t6-drives#1) is a consumer, and
  `t6.drives.testing.InMemoryDriveStore` is the fake for tests. Both pass the
  same contract tests.
- **Source row**: the workbook, sheet and row an imported Drive came from. The
  store keeps it for traceability, and a repeated import of a row changes
  nothing.
- **Exception queue**: the durable, private store of workbook rows the importer
  found unsafe, unreadable or unattached, each with its source row and reason.
  Nothing in it is guessed or merged. Its evidence stays out of the repository.
- **Custody event**: one entry in a Drive's append-only custody log: received,
  released, returned or retired, with date, the Contact or Studio involved, the
  Project and who logged it. The date and the party are blank when they were
  never recorded. Retired needs a reason. Events are never edited or
  deleted; a correction is a new event.
  The custody verbs refuse a step that cannot follow the status: receive when in
  custody or retired, release when released or retired, return unless released,
  retire when retired.
- **Shipment**: one handover of several Drives: released events that share a
  shipment ID. A **manifest** is a view over those events: each permanent Drive
  ID, accepted and separately suspected serial, available label, description,
  capacity and review state, the recipient, date and who logged it. The core gives the
  data; the web app prints it.
- **Status**: where a Drive stands (in custody, released or retired), always
  derived from the last custody event and never stored. No events, no status.
- **Inventory**: the Drives with their derived status, read with `drive list`. Its
  filters combine with AND: text, exact accepted serial, needs review, a Project with an
  open Assignment, and status. A Drive with no custody events shows the status `unknown`.
- **Assignment**: one stretch of a Drive's life on one Project: label, Project
  (a registered T6 Project ID, or text when unresolved), role (master, backup,
  offline, swing, archive), start, end and remarks. The label, role and start
  are blank when they were never recorded. No end means open, and "which drives
  are out for show X" is a query over open Assignments. A reused Drive gets a new
  Assignment; old ones stay as its history.
- **Assignment number**: the place of an Assignment in its Drive's list, counted
  from 1 in the order they were added. It never changes, because an Assignment is
  never removed. `drive unassign` picks the Assignment to end by it when several are open.
- **Swing drive**: a Drive with a `swing` Assignment, lent to a Project, to a
  Person (the holder), or to both. A swing held by a Person alone has no Project:
  an Assignment with no Project must name a holder, and a Drive cannot have two
  open swings for the same holder. The Assignment may have a **return date**, the
  day it is due back. `swing return` ends the swing and clears the date;
  `swing unassign` ends it and keeps the date in history. A swing is **overdue**
  when it is still open and its return date is before today (Manila time). The
  Notion Swing Drives database is imported once and then retired. One Notion row
  is one Drive, keyed by its page ID only: it gets a provisional ID, no serial,
  unknown ownership and its label from Name, and is never matched by label to
  another Drive. A row in use with one Collaborator that is a registered Person
  (a Contacts page bound to a Person) gets an open swing held by that Person, with
  no Project. Any other holder question goes to the exception queue with the
  page ID.

### Drive recording and reloads

- **Movement**: one IN or OUT of one Drive, or an unresolved label from a
  loaded row, on a date, with the person as typed, recorder when known, Place,
  Project and origin. It is append-only; a correction is a new entry.
- **Movement log**: the searchable history of Movements, including loaded
  movements that cannot be tied with certainty to a Drive.
- **Capture**: a recording-channel post kept before reading or matching it,
  with its chat and message IDs, sender Telegram user ID, post time, text and
  photo. A Capture may be text-only (no photo). It is the source of the Movements
  made from its Items, including Guesses waiting on Approval.
- **Item**: one named line of a Capture's caption (a short name such as "MC7 D21"
  or a label), on the first line after IN/OUT or on a following line. It is read as
  written: "RM D07 (Master 02 and 03)" is one Item.
- **Guess**: a ranked candidate Drive for an Item, with a confidence and a
  one-line reason. Guess 1 records a Movement at once, marked **to review** until
  the custodian approves it; a different pick or None appends a correction.
- **Short name**: an Item's text learned as a name for a Drive and its Project,
  with the number of custodian confirmations and the last confirmation time.
- **Reference photo**: the newest approved Capture photo of a Drive. A later
  text-only Approval keeps the existing Reference photo.
- **Count line**: a caption line that is only a number and a kind ("48 FD", "50
  Portable drives"). It is kept on the Capture and is never an Item.
- **Inbox**: the Items waiting on the custodian's Approval. Every Item of a kept
  Capture is in the Inbox until it is settled; Count lines never are. A Capture
  that needs the custodian is an Inbox item, not an exception: exceptions are
  sheet and data problems only. A Capture whose caption has a problem (no IN or
  OUT, or an OUT without `R:`) waits for its poster to edit it and is not in the Inbox.
- **Approval**: the custodian's decision on one Item: a Drive (picked or typed),
  `new` (create the Drive), `not_a_drive` (close the Item) or `none` (leave it
  waiting). Approving guess 1 clears **to review** on its existing Movement;
  picking another Drive appends a correction. A Movement keeps the Project's T6
  Post Coordinator Person IDs as they were at the move, apart from the recipient.
  A settling Approval (not `none`) can be undone (`drive approve undo`, or Undo on
  the Telegram Item message) while nothing newer is recorded on the Drives it
  touched. The Item is back in the Inbox with its Guesses; history stays as appended
  corrections, and the accuracy log does not count the undone Approval.
- **Recording channel**: TRANSMITTAL, configured by Telegram chat ID plus topic ID
  (the whole chat when no topic is configured),
  whose drive posts are recording input under [ADR 0009](docs/adr/0009-recording-channel.md).
  QR labels are not used for recording.
- **Reload**: a complete replacement of Drive data from the source sheets,
  including Assignments, custody events, shipments, the Movement log,
  exceptions and Captures, preserving each accepted serial's Drive ID. Short
  names and Reference photos stay only for preserved Drive IDs; the accuracy
  log spans Reloads.
- **Reload report**: the account of a Reload's rows read, Drives, Project uses,
  matched and unmatched movements, exceptions and unmatched Project names.
- **Practice mode**: the period before Cutover when recordings are practice
  records, reads and replies say "Practice", and the next Reload wipes them.
- **Cutover**: the one-way switch to t6 as the only Drive record, made by the
  deployment setting `T6_DRIVE_LIVE=true` (ADR 0010): the end of Practice mode,
  no further Reloads, and the source sheets made read-only by the custodian. The
  last Reload before the deploy is the final load; starting reloads nothing.
- **Place**: a Drive's in-office storage location: TABLE, CABINET, SHELF, BOX,
  or none when unrecorded. An editor taking a Drive is an OUT, even when the
  editor stays in the office.

## Bays and Bookings

A **Bay** (`t6b_`) is a bookable place, today a row of the Notion Bays
database. t6 owns its identity only: the Notion Bays row, bound by page ID, keeps the typed fields.
Migration registers a Bay per unbound row, never matches by name, and is safe to
run twice.
`bay list` (reader, also an MCP read tool) answers each registered Bay's `t6b_` ID with the page
ID of its Notion row; the name stays in Notion.
A Machine's record is the same kind of row (see Fleet).

A **Booking** (`t6g_`) is one Person in one Bay on one Project from a start to
an end, both with a time zone, kept in Manila time. `--shift day|night` takes
the times from the Person's shift pattern. Booking verbs (`bay book`,
`booking move`, `booking extend`, `booking cancel`) preview, then confirm.
- **Overlap**: a Booking that overlaps an active Booking in the same Bay is
  refused unless forced. A forced Booking is recorded as **forced**.
- **Cancelled**: a cancelled Booking stays on record and no longer counts for
  overlap.
- **Booking calendar sync**: every Booking change queues one `booking.calendar_sync`
  internal job that writes the Booking's event to its Bay's Google Calendar (one
  event per Booking, its ID derived from the Booking ID). The title is the
  Project's name; the description names the Person and the Booking ID. With no
  calendar configured the job finishes and says so.
- **Inbound calendar edit**: a change to a Booking event in Google Calendar. The
  `google.calendar_changed` job (queued by the edge from a Google notification,
  which names no event) lists the changed events and runs `booking move`, `booking extend` or
  `booking cancel`. Google names no editor, so with the real adapter the edit is accepted as made by
  a `bookings` holder: the actor is the internal service actor `google-calendar` (not a Person, not
  usable through the API) and the Activity says the change was made in Google Calendar and that
  Google does not name the editor. When an editor is known, a Person with `bookings` (found by the
  email on their Notion Contact) is the actor and anyone else is reverted. A clash is **reverted**:
  the event is written back from the Booking with a note, and the Booking does not change. An event
  that already equals its Booking is our own write coming back and is ignored. **Calendar sharing is
  the permission check for inbound edits**, and the daily reconcile job keeps it true.
- **Notification channel**: the Google channel that sends changes of one Bay
  calendar to the edge. The daily `google.renew_channels` job replaces it before it expires, and it is also the **daily catch-up**: it lists every Bay calendar from its sync token and applies what it finds, so a lost notification is caught within a day. A changed channel token queues a run at the next worker start.
- **Calendar sharing**: who can edit a Bay calendar follows the `bookings` permission.
  `person grant` or `person revoke` of `bookings` queues a `booking.calendar_sharing` job in the
  same transaction; it gives the Person (found by the email on their Notion Contact) edit
  (`writer`) or view (`reader`) on every Bay calendar. Every other active staff Person has view.
  The daily `google.reconcile_sharing` job compares each calendar's ACL with t6 and fixes
  drift (t6 wins), logging each fix by a short hash. A writer whose email is no Person's (added by hand), and any group, domain or public writer entry, is lowered to view. The reconcile reads emails only for active staff, and one failed email lookup is counted and skipped. `person classify` and `person rebind` queue the sharing job too. Manager entries (the calendar owner and the
  service account) are never changed. Revoke sets view; it does not
  delete the entry.

**vfx_prep Package** (#785): the Package of kind `vfx_prep`, one open per Deliverable (a cut). `vfxprep prepare` (owner only) makes it from the Package Spec of that kind and snapshots the show profile into it; `vfxprep list|get|status|shots|activity` read it. Checklist item lines in the Spec may start `mise:`, `pipeline:` or `handoff:`.

**vfxprep read** (#787): reads the graphics on the show profile's graphics track from a copy of the saved Premiere project file (the source of record), cross-checks them against the exported XML and the latest `premiere.probe` report, and writes `vfx_shots`. A source that disagrees stops that shot (named source and difference). A shot code found in the previous cut's Package keeps its `t6f_` (the row moves to the new Package); the diff lists added, removed, moved, retimed and text changed. Needs the `vfxprep_write` grant.

**vfxprep_write grant** (#781): the one permission with a scope. An assistant editor writes a `vfx_prep` Package only with a grant for that Person and that Package, set by `person grant <person> vfxprep_write --package <id> --until <ISO time with offset>` and ended early by `person revoke ... --package <id>`. Both are owner-only (`admin`), preview then confirm. The grant ends at its time with no job; a write without a live grant is refused with rule `no_grant` (the owner needs none). Grant, revoke and expiry are Package activity entries (`vfxprep_grant`, `vfxprep_revoke`, `vfxprep_grant_expired`). It is not a row of `person_permissions`.

## Bay scans

Decided in ADR 0008 (#18). The report model, the ingest and the read are built (#376, #377); the scan script and the drift
report follow (#379, #380).

- A **local copy** is a Resolve project held in a bay's local disk database rather than on the project server.
- A **bay scan report** is what one bay's nightly job sends to t6: the scan time, the Resolve version and the bay's
  local copies. It is tied to a Bay (`t6b_`) through the machine serial and the Machine to Bays mapping, never by name.
  t6 keeps the latest one per Bay.
  `bay scan report` posts one. It needs the `bay_scan` permission, carried only by the `bay-scanner` service (the Mac mini),
  which may run no other verb. A serial that maps to no Bay is refused with rule `no_bay`; a repeat or older scan changes
  nothing. `bay scan list [<bay>]` shows each Bay's last report as `fresh`, `stale` (scanned more than 3 days ago) or
  `no_report`, which is never the same as "no local copies". Its replies hold project names, so they are masked like other
  reads.
- **Drift** is a local copy that does not match the project server by the definition #374 settles. The drift report
  only reports; nothing is changed.
- A **stamp observation** (#381) is what the T6 agent read from a Resolve running on a bay: the stamp of each timeline of the
  one project open there (`t6t_...`, or `no_stamp`), with the project copy, the machine serial and `observed_at`. The agent's
  read-only job kind `resolve.observe` produces it; it reads nothing but the open project and never writes, loads or saves. t6
  ties it to a Bay through the serial and keeps the latest per Bay and project copy. `bay stamps <project>` shows each Bay as
  `observed` or `stale` (read more than 3 days ago), `not_inspected: <reason>`, `failed: <reason>` (`scripting_not_ready` when
  Resolve answered `None`) or `no_observation`, and copies nobody read as `not_inspected: other_copies`. None of these is `no_stamp`.
  `timeline conflicts <project>` (reader) lists, over those reads, timelines sharing a stamp in one current project copy and timelines read with no stamp; a Bay or copy that was not read now is coverage, never an unstamped timeline or a clean scan; it fixes nothing. `bay stamps refresh <project>` queues a read on the Macs with the Project open; a schedule queues one for each Mac with an open
  Resolve project. See `docs/bay-stamp-observation.md`.

## Timelines

A **Timeline** (`t6t_`) is a DaVinci Resolve sequence timeline known by its
**stamp**: the `t6t_` ID in the custom data of a marker at the timeline's
first frame. The stamp is the identity; the Resolve name is only a label, so
editors may rename and back up freely. T6 writes the stamp by code, through the
**Agent** on the Mac with the Project open in Resolve (the agent operation
`timeline.stamp`, #863); no person types it (ADR 0002, rule 10 and its amendment).
`timeline link` without `--stamp` creates the stamp: the preview shows the new
`t6t_` ID (the same one for the same key) and the Mac, and the confirm records
exactly it as **pending** and queues a **plan** on that Mac. When no Mac or more
than one has the Project open, the verb answers `NeedsPerson` with the Macs, and
the person sends `host`. The plan's report queues the **apply** with its
fingerprint and the one `timeline.stamp` operation; the agent writes the restore
point, then the marker, reads it back and saves. A success marks the Timeline
**stamped** (verified, with the Resolve unique id), and a failure marks it
**failed** with the reason (`queue failed` shows the job). A job is tried once:
if the agent stops mid-job its lease runs out, the job is dead and the Timeline
failed. Linking a failed Timeline again (new key)
queues it again, with or without `--stamp` (by its label, it keeps its stamp);
it takes the name given as its label, in Audit. `timeline list`
shows each Timeline's stamp state. Timelines linked before T6 wrote stamps
count as stamped. A Timeline that already
carries a stamp is not given a new one (pass `--stamp`), except that at confirm a timeline
carrying exactly the stamp the preview showed is accepted; a retried confirm with the same key returns the first result. `timeline list` refuses a
Project that is not registered.

- **Resolve agent API**: how fleet agents get work (#786, spec #856). The routes are
  `/v1/agent/*` (`claim`, `extend`, `check`, `report`, `fail`, `heartbeat`);
  the `/v1/resolve/agent/*` alias was removed with the legacy worker (#861). An agent has an
  identity `agent:<host>`, may call only these routes, and claims only its host's jobs of
  its **Ready kinds**. A **plan** job reports the
  Resolve state, and the plan keeps its **fingerprint**; an **apply** job carries that
  fingerprint and is refused for good when the state the agent re-reads differs. One
  host at a time holds the **write lease** on a Resolve project (`project_open_elsewhere`).
  A failure is final; a retry is a new job. Every report records host, Resolve version and
  restore point.
- **Resolve worker**: the legacy Resolve process on one Mac with Resolve Studio that
  ran `resolve.stamp` and `resolve.markers` jobs through `/v1/resolve/*` as the `resolve`
  identity. It is retired (#861, spec #856 D12): the **Agent** replaces it. The stamp is
  the agent operation `timeline.stamp` (#863), which writes only the stamp marker (add,
  or update on a re-stamp, read back) on the project open in Resolve and never deletes a
  marker. Before writing it refuses a timeline that carries a different stamp, a stamp
  already on another timeline of the project, a first-frame marker without a stamp, and a
  read-only session. The `/tl` read is the agent's `resolve.markers` (#870). The routes, the `resolve` identity and the `resolve` queue are
  gone; migration 83 dismissed the jobs left on that queue and failed each pending
  Timeline that waited on them with "Resolve worker retired; link again once the agent
  stamps".

- A Timeline records its `t6t_` ID (the stamp), its Resolve project (the
  Project's active resolve-project Media location, on the project server) and
  the label. The copy on the project server is the **canonical copy**; copies
  in other Resolve projects are not recorded.
- **One Timeline per stamp.** Linking a stamp already linked to another Project
  or Resolve project is refused, and so is a stamp found on two timelines of the
  Resolve project (a duplicate keeps the same stamp). The fix is re-stamping
  by code: `timeline restamp` (previewed) gives the copy that is not the
  canonical Timeline a new `t6t_` ID, records it as a pending Timeline, and the
  agent replaces the stamp on it. The canonical Timeline is refused by
  its label or by the Resolve unique id its stamp was verified on, and the
  agent refuses that id again at write time; the Timeline's Resolve project
  must still be active. A failed re-stamp linked again still replaces the
  duplicated stamp. Linking the same stamp again for the same Resolve project
  records nothing new, whatever the name now is (a failed one aside, above).
- A Resolve unique id is not the key: it changes on duplicate and import.
- A **Version** may name its source Timeline (`version add --timeline`); the
  Timeline must belong to the Deliverable's Project.

## Media locations

A **Media location** (`t6m_`) is a typed link from a Project or Deliverable (its
**owner**) to where material lives. It replaces the Notion External Links
database; its migration maps rows by page ID only and sends rows it cannot
classify to a review list.

- **Kind**: what the `ref` points to: drive (a `t6d_` Drive ID), timeline (a
  `t6t_` Timeline ID), nas-path, frameio-project, frameio-folder,
  resolve-project or instagantt-project (the `ref` is the Instagantt project ID
  as an Instagantt export gives it, free text, role working). An Instagantt
  project is not a Timeline: a Timeline is a Resolve timeline with a stamp.
- **Role**: what the location is for: master, backup, review, working or
  frameio-project. These are not Drive Assignment roles.
- A Frame.io project, and an Instagantt project, belongs to one Project at a
  time. A frameio-folder belongs
  to a Deliverable with role review.
- A file that lands in a Deliverable's frameio-folder records a Version (`t6r_`) from the
  `file.versioned` or upload event, run by the main worker, once per event. A file in
  no T6 folder is ignored.
- **Unlink** makes a Media location inactive; it is never deleted. Linking the
  same owner, kind, ref and role again reactivates it. Its history is
  append-only: link and unlink, with actor and time.

## Project Start

**Project Start** is one verb, `project start`, with a previewed plan. It is a
preview by job: the verb returns a job id, the main worker builds the plan, and
the job's result is the Preview with its signed single-use token (read with
`project start --job <id>`). Confirm (`--confirm <token>`, same inputs and key)
requests the Approval and stores the Start as waiting; a changed input is
refused. The other steps wait for the Approval: when it is granted a job on the
main queue applies the **t6 steps** and the Frame.io step as the Person who
confirmed, after building the plan again. A denied Approval ends the Start and
applies nothing; a new Start (new key) may begin. A changed plan, a refused
step or a Frame.io failure makes the Start `failed` with the reason (Audit and
Activity); confirming again with the same key and token applies it again with
no second Approval. A failed Start that applied no step does not block a new
Start (new key). The job result read and a retried confirm return the state
(`waiting_for_approval`, `applying`, `applied`, `denied`, `failed`). One Start
of a Project at a time. Role: operator, and the `bookings` permission when the Start asks
for Bookings.

- **t6 steps**, each created once under a key derived from the Start's key (the
  Approval, gate `project start`, state requested, a card goes out like any
  Approval, is made at confirm; the rest when it is granted): the Deliverables with the milestone template of the Project Type
  (the Type is read once; a Type without a template refuses the plan), the
  Media locations of the Project, and the initial Bookings. Each step goes
  through the store that owns it, so its rules (overlap, one Frame.io project
  per Project) apply. A retry after a failed step resumes without repeating
  the steps already done.
- **Manual steps** the plan lists and does not do: creating the NAS folders, the
  Resolve project and the Resolve timelines. Their stamps are written by code
  when each timeline is linked (`timeline link`).
  The apply records each in Activity (`project_start_manual`) with `project_start`.
- **Frame.io step**: the apply asks the Frame.io worker (the only token holder)
  through the `frameio` queue for one Frame.io project and one folder per
  Deliverable, and records them as Media locations: the project as the
  Project's frameio-project (the `frameio project link` rules, role
  frameio-project), and one frameio-folder with role review per Deliverable.
  The Frame.io project is named by the Project's name (read from Notion by the
  plan) and each folder by its Deliverable code, in the configured T6 Frame.io
  account. Confirm asks first: a Frame.io failure refuses the confirm and leaves
  t6 unchanged. The step is safe to repeat. The Frame.io worker uses the
  Frame.io project the Project already holds, else the one in the account with
  exactly that name that no other Project holds, else makes one; it never
  guesses between two. A folder is found by exact name or made. So a repeated
  confirm, or a retry after a crash between the Frame.io call and the t6
  record, creates nothing new. No share is made (a share always needs a
  person's yes), nothing is uploaded (the editor uploads), and version stacks
  form as cuts arrive.
- **Plan order**: approval, NAS folders, Frame.io project and per-Deliverable
  folder, Resolve project, Resolve timelines, Media locations, milestone
  template, Bookings.
- A Deliverable code the Project already has is refused (rule `deliverable_code`)
  at preview and at confirm, so a Start never gives one Frame.io folder two
  owners; the Deliverables a Start's own key made do not count. The Deliverable
  store itself does not forbid a repeated code.
- A Deliverable code may repeat inside a Project (`deliverable define` allows it).
  `deliverable edit` changes the code or the episode of a Deliverable after it is
  defined (operator, preview and confirm, safe to repeat with the same key). It
  names only the fields to change. It also gives a Deliverable its first due or air
  date (`--due`, `--air`), each only when the Deliverable has none; if it already has
  that date the verb refuses (rule `date`) and names `deliverable delay`, which keeps
  its rule for moving an existing date. A blank
  code is refused, as is an archived Project; naming the values the Deliverable
  already has is Done and writes nothing. A change writes Audit and Activity and
  syncs the Notion page name. The Frame.io folder is not renamed: the Media
  location points at it by ID, so the link stays valid and the folder keeps its
  old name. `project start` keeps its own rule above.
- A Project is started once: a second Start, or a Start of an archived Project,
  is refused. Frame.io Media locations are refused in the `media` input of a
  Start: they come from the Frame.io step only.

## Floor reads

Three derived reads over Deliverables, Milestones, Packages and dates, per Project
or studio-wide. Nothing is stored; dates are Asia/Manila days. A Deliverable is
ready on the earlier of its `delivered` Milestone date and the day its delivery
Package (Package kind `delivery`) became kasado. Other Package kinds are
handoffs between people and never make a Deliverable ready for air.

A Package for the recipient `client` (the delivery Package `deliverable deliver` makes
and a prepared one) ends at handoff: the client is not a Person, so no one can accept
or reject it, and `package accept` and `package reject` refuse it with a reason that
says so. Only a Package whose recipient is a Person is accepted or rejected.

**Kasado** (ready) is one rule, used by `package get` and by these reads (#178):
every blocking item of the Package's checklist is ticked. Every spec starts with
zero blocking items, so a Package with none is kasado from the day it was
prepared; with blocking items it became kasado on the day the last one was
ticked (Asia/Manila). A rejected Package is never kasado.

Checklist items have a **kind** (ADR 0011, proposed): **mise** (preparation
before the work), **pipeline** (the work steps) or **handoff** (what holds before
the Package goes to the next person). A **gate** stops the next stage: open
blocking mise items stop the pipeline verbs; open blocking pipeline items stop
the handoff. The verbs refuse with the rule `mise_open` or `pipeline_open` and
name the open items; an open advisory item stops nothing. An item has `kind`,
`evidence` (a link) and `automated_by` (the verb or job that may tick it). An item
with no kind (every Package prepared before migration 69) reads as handoff, so
existing `delivery` Packages behave as before; kasado still needs every blocking
item ticked, of any kind.

- **Bangko**: a Deliverable ready at least the configured margin (default 3 days)
  before its air date.
- **Hand-to-mouth**: a Deliverable ready within the configured margin (default 1
  day) before its air date, with no buffer.
- **Sabit**: a Deliverable that missed its date (a recorded miss). A date moved
  with a reason is delayed, not sabit. A Deliverable missed twice is listed once,
  with its latest miss.

## Transcripts

A **Transcript** (`t6x_`) is the record of transcribing the audio in one active
nas-path Media location, with at most one Deliverable of the same Project. It
holds settings, a state (running, done or failed), progress and the last run
summary (clips done, failed and skipped, audio hours, estimated cost). It
keeps no audio and no transcript text. Running again on the same Media location
reuses the Transcript.

- **NAS share**: a mounted network volume (`/Volumes/<name>`) that the transcribe
  worker may read, named in that worker's own configuration. A folder outside
  every NAS share is refused (`outside_shares`) before anything is read.
- **Transcript history**: the append-only entries of a Transcript: created,
  re-run, failed, translated and speakers changed, each with actor and time. A
  speakers entry keeps the speaker map as given. Each entry shows in Activity
  for the Project.

## Person

A **Person** (`t6n_`) is someone t6 knows by a Contacts page, with one **kind**:
staff, freelancer, client or vendor.

- **Staff**: works for the studio and has the staff role (below).
- **Freelancer**: a person who works on Projects for the studio and is not staff.
  A freelancer does not have the staff role.
  The abang relay asks a freelancer or a vendor.
- **Client**: a person at the client of a Project.
- **Vendor**: a person at an outside supplier.

A Person can have one **Google account** for signing in to the CRM web app: its
address, set by the owner with `person set-google`, and Google's permanent
account ID, empty until the first sign-in. Changing or removing the address
clears the ID and ends the Person's sessions. An address belongs to one Person,
in any letter case. The email on the Notion Contact is not this address and does
not change it.

A **session** is one browser signed in to the CRM web app. It runs for 14 days
from the sign-in, and ends sooner at sign-out, when the Google address is changed
or removed, or once the Person is found to be inactive.

## Delivery links and the staff role

A **Delivery link** is how a Delivery reaches the client: its carrier, one of a
Drive, a Frame.io share or a transfer link, kept with its reference. When the
carrier is a Frame.io share, a client's view of it is recorded in the Project's
Activity.

The **staff role** is the role table's lowest write role: an active Person whose
kind is staff. Freelancers, clients, vendors, inactive Persons, services and internal actors
do not have it. Verbs that need no named permission use it (`transcript create`,
`transcript speakers`, `transcript translate`, `frameio project link`); the
`reader` role is for reads only, never for a write.

## Contact matching

One policy matches a mention to a Contact (`t6.lookup`):

- **Honorifics**: 16 words (ate, kuya, sir, maam, mam, madam, mr, mrs, ms,
  miss, atty, engr, direk, dir, tito, tita) are removed from the start of a
  name only, always keeping at least one word.
- **Order**: Telegram user ID, then Telegram handle, then alias or name, then
  fuzzy. The Project team is searched first, then all Contacts. Two matches at
  one step are a tie and go to a person.
- **Fuzzy**: rapidfuzz WRatio on names and aliases. It decides at 90 or more
  with a lead of 8 over the runner-up, otherwise the result needs review.
- **Suggestions**: `suggest_contacts` gives up to 3 candidates at WRatio 60 or
  more, only for a person to choose from. It never decides, links or writes.

## Departments

Job Orders belong to a **Department**. Notion's `Department` options are the
truth: `t6.integrations.notion.departments.get_departments` reads them live, with option
IDs. t6-core owns the display order (TOC, AE, OE, COOR, COLOR, VFX, SOUND,
ADMIN, then any other Department A to Z, then none) and the alias `TO` for
`TOC`. MISC is not a Department, unless a reader asks for it (`departments --include-misc`). A token that matches no live option is an
`UnknownDepartment`, never a guess.

## Studio time and deadlines

`t6.domain.studio_time` and `t6.domain.deadlines`.

- **Manila**: Asia/Manila is the one studio zone (`MANILA`), a fixed UTC+8
  because it has no daylight saving. Every date shown or compared uses it.
- **Shift calendar**: three **turnover reports** a day, at 05:00, 11:30 and 19:00
  (`SHIFT_REPORT_SLOTS`). Each covers the time since the previous one went out.
  "Turnover report" is the one name for all three ("shift report" and
  "end-of-shift report" are not used); the slot titles stay.
- **Deadline**: `deadline(phrase, posted_at, assignees)`. A stated time is used
  as is; a date with no time means 23:59. "End of shift", "within shift" and
  "asap" use the latest assignee end of shift at or after posting; a morning
  end of shift with a stated date rolls to the next day. When no assignee has a
  fixed shift the deadline is 23:59 with a `shift_fallback` finding. "Asap"
  adds an `asap` finding. A missing year takes the closest year. Hedges and
  fillers are stripped. A deadline before posting is kept and flagged
  `deadline_past`. Anything else is `deadline_unparsed`, never a guess. The
  base time is the intake posting time.

## Job Order rules

`t6.domain.job_order_rules`.

- **Header**: `<PROJECT> - <DEPT> - JO #<N>`. The number part accepts `JO #74`,
  `JO No. 15`, `#0155`, `JOB ORDER 27`, `JO01` and `JOB ORDER - 033`; digits
  are kept as posted. A `JO CODE:` label and a stray leading backslash are
  dropped. The **canonical Name** rebuilds the header; the first line is the
  fallback.
- **Numbering key**: one JO counter per Project, shared by every Department.
  The duplicate key is `<project page ID>|<number>`.
- **JO ID** (in reports): `<code>#<number>`, one "#"; several Projects joined
  with "/"; no Project is "no project"; no number is "#?".
- **Telegram Key**: `<chat_id>:<message_id>`.
- **Deliverable codes**: FTR (feature), TLR (trailer), TSR (teaser), SHR
  (short), EpXX and EpXX-XX (episodes).
- **Formatter defaults**: Watermark is "none"; Link Settings travels with Mode
  of Transfer; MFG shuttle drives are `MFG Shuttle 01` to `04`, never 05.
- **Formatter layout** (`t6.domain.job_order_format`): canonical header, a date
  line computed from the date, core fields in order with the writer's labels,
  Watermark "none" by default, Status and Pending blank, free text last. What
  cannot be settled (header, Title, Task, Purpose, Assigned, deliverable code,
  Link Settings, MFG shuttle range) is a finding.
- **Filter rule** (`t6.domain.message_filter`): a name, a question, the `match`,
  `maybe` and `no` criteria, and the thresholds (`pass` at 0.5 for `match`, `drop`
  at 0.9 for `no`, otherwise `unsure`). The `job_order` rule asks whether a message
  is a request for work: chatter, questions and replies that ask for no work are
  not Job Orders. The texts sit in `t6.domain.job_order_rules`.
- **Status groups**: not started (On Hold, Needs Intake Review, Pending), started (In
  progress, Needs Completion Review, Done), cancelled. Active means not Done
  and not Cancelled.
- **Health**: the Notion Health formula, read by its words, ignoring emoji.
  Closed (Done or Cancelled), Blocked (Blocker has text, or Status is On
  Hold), Delayed (past the Deadline), Urgent (0 to 5 hours to the Deadline),
  Advanced (2 days or more to the Deadline), On Track (anything else). Every
  turnover report line starts with its Health icon: ✅ Closed, 🔴 Blocked,
  ⚠️ Delayed, 🔥 Urgent, ⚡️ Advanced, 🔵 On Track.
- **On Hold**: a not-started Status (Notion To-do group). Its Health is
  Blocked.

## Project status rules

`t6.domain.project_rules`, over `Project`. Status and Health match by their
words, ignoring emoji, case and spaces.

- **Status gate**: In-Progress, In-Progress TVC and Airing are *in progress*;
  Standby and Archiving are *on hold*; Leads, Lead, Negotiations, Proposal
  Made and Onboarding are *incoming* (see CRM). Any other Status is dropped. Archived and Lost are never snapshotted.
- **Date flags**: In-Progress and TVC flag a blank or overdue Playdate and
  Submission Deadline; Airing flags blank ones only; Standby none; Archiving a
  blank or overdue Archival Deadline; Incoming an overdue Playdate or one less
  than 30 days away. Overdue is strictly before today in Manila.
- **Missing roles**: for in-progress Projects, each of the eight roles
  (editor, assistant editor, online editor, colorist, sound tech, post
  coordinator, director, cinematographer) with nobody assigned.
- **Health**: a blank Project Health is flagged. Order: Critical, At Risk, On Track,
  Incoming, other, blank.
- **Archiving rule**: a Project is *archiving* when its Status is Archiving or
  its Stage (the Notion `Stage` select of the production, not the CRM stage) is
  Archiving, For Drives Turnover, Waiting for Payment or Festival Rounds,
  whatever the Status.
- **PSR group**: the PSR section a Project is shown in, first match wins:
  archiving (see the archiving rule), incoming (an incoming Status), then
  Critical, At Risk or On Track by Project Health. A blank or unknown Health
  counts as On Track.
- **Reviewed every PSR**: In-Progress, Airing and every archiving Project are
  shown at every PSR, changed or not. In-Progress TVC is not.
- **Unknown Status**: a Status that is none of the 13 live options
  (In-Progress, Leads, Onboarding, Standby, In-Progress TVC, Proposal Made,
  Negotiations, Operations, Archiving, Archived, Lost, Malayo Pa, Airing).
  Archived and Lost are known; a blank Status, and the old spelling Lead (which
  the status gate still reads as incoming), are unknown.
- **Code display**: the code in capitals, or "CODE (Name)" when several
  Projects share it; the name when there is no code.

## CRM

The Leads side of a Project, before it is In-Progress (spec #705).

- **Lead**: a Project in a CRM stage other than Lost. It is a Project, not a
  separate record. It becomes a started Project when its Status becomes
  In-Progress or In-Progress TVC, set in Notion or with a move from t6 (#982).
- **CRM stage**: Leads, Negotiations, Proposal Made, Onboarding or Lost
  (`t6.domain.CrmStage`). The t6 database owns it; the Notion Status shows it.
  The stage options are read and written by their saved Notion option ID (the
  `projects` `named_options` in the schema snapshot), so a renamed option is
  still found. Nothing blocks a move: any stage to any other, Lost from any
  stage, Lost back to Leads reopens. In-Progress ends the CRM part. A stage is
  changed in Notion, on a CRM card or with `lead move` (#982); a Project started
  from t6 gets In-Progress TVC when its Project Type is TVC, else In-Progress.
  If somebody changes the Status in Notion before t6 has written it, theirs is
  kept.
- **Stage history**: one append-only row per change (who, when, from, to), in
  `project_stage_history`. The newest row is the current stage; the days in
  stage count from its time. A change by a known Person is accepted and shows
  in Activity as from and to; an unknown editor is flagged as before.
- **Session limits**: the limits agreed for a Lead's work, as free text in the Project's Notion Session Limits. Empty means that
  none was written down.
- **Lead Owner**: the Person named in the Project's Lead Owner relation.
- **Lead contact**: a client person on the Project: its Delegate Producer, Line
  Producer or Prod Coor/Supe.

- **Default owner**: the Person named by `T6_CRM_DEFAULT_OWNER_PERSON_ID`. A Lead
  with a blank Lead Owner, or one who cannot be messaged, goes to them, and they
  take a snoozed person's items when no Post Producer can.

- **Snooze**: a person pauses their own CRM DMs through a date (Manila, inclusive,
  at most 30 days). Their items go to the Post Producers, then the default owner.
  `/snooze` offers 1 week, 2 weeks or 30 days, and turning them back on.

- **Log entry**: one contact, quote, bill or reminder on a Project, held in the
  t6 database (#925): Project, date, kind (call, message, meeting, proposal,
  quote, billing, other), note, link, by, remind-on date and done flag. Every
  change adds a version with who, when and from where; versions are append-only.
  An entry is **cancelled**, never deleted. An edit changes the fields (date,
  project, kind, note, link, by, remind-on date and done flag) that differ from
  the version it started from. A `crm update` or CRM Sheet edit made against an
  outdated version goes in on top of the current one, unless one of its fields
  was changed to another value since: then it is refused whole with "Changed
  since your last refresh: Note." The Done button, `crm done` and `crm cancel`
  refuse any newer change. Its note shows only
  to the `pipeline` permission, because it can hold client names. While `/bills`
  is on, no new billing entry gets a reminder; one that has a reminder keeps it.
- **Bill**: a line in t6's own list of what to bill a Project (#990): Project,
  name, due date, state and room for a Xero invoice number. It is not an invoice
  and has no amount. Its kind is down payment, picture lock, final delivery (at
  most one of each on a Project that was not removed) or other. Its state is
  waiting (no due date yet), to send, sent, paid or removed. It is late once the
  payment period has passed since it was sent. Every change adds a version;
  nothing is deleted. Only holders of `pipeline` see that a bill exists. While
  bills are on, a move to Onboarding or In-Progress adds the Project's down
  payment (due that day), picture lock and final delivery bills (waiting), each
  once (#991). The production Stage makes the waiting ones due: Locked or any
  later one for picture lock, For Drives Turnover or Waiting for Payment for
  final delivery too. It is the Notion `Stage`, not the CRM stage, read by
  option ID, and each edit is kept once. A Stage edit adds no bill. Undo of a
  move takes back the bills it added that nobody touched. The bills of
  Projects that already started are loaded from a file with
  `t6 admin bills import` (#993).
- **Sync**: the CRM Sheet button, Import and then Refresh in one press. A row it
  refuses stays as typed; if nobody changes it, the next Sync shows its current
  version and keeps the refused text in Result.
- **Import**: the half of Sync that records the new and changed rows of the Log
  tab. A row that cannot go in stays in the tab with a reason.
- **Refresh**: the half of Sync that shows the current version of each row not
  edited since, and adds entries logged elsewhere.
- **Pipeline page**: the view-only staff page of open Leads, due quotes and
  billing, and Log rows that need fixing. Its access list is the `pipeline`
  permission. It is becoming the page of the **CRM web app**, which a Person
  opens in any browser and signs in to with their Google account. Until then
  the web app shows only who is signed in, and the pipeline page opens from
  Telegram.

- **CRM card**: a Telegram message of the CRM that core keeps in the t6 database
  and edits as its buttons are tapped. It takes a tap only from the Person it was
  sent to. `/leads` opens one: the open Leads by stage, five at a time, the
  quietest first, and one Lead's facts. `/leads` or `/log` with part of a name
  finds any open Lead. `/log` and a Lead's **Log contact** button write a Log
  entry for today in one tap: a call, message, meeting or quote. A quote has a
  reminder seven days later, and its card asks for a link, a note, or both. A
  Lead's card moves it in one tap: the next stage first, and under **More**
  every other stage, In-Progress and Lost.
- **Question card**: a CRM card that asks for the missing facts of a Lead, one at
  a time (#985): Lead Owner, Lead Type and Project Type of a new Lead; Eps of a
  series at Proposal Made (its Project Type has "Serial" or "Series" in its name);
  Playdate and session limits at Onboarding; Lost Reason when lost. A filled field
  is not asked. A new Lead's card goes to the default owner; after a move, to the
  person who made it, or to the Lead Owner when made in Notion, else to the default
  owner. Every question has Skip, and Back after the first. An answer is in Notion
  before the card says saved. Taking the move back closes the card.
- **Typed answer**: what a person types while their CRM card asks: a Lead name
  or Project name that finds it and is not kept, the note of the entry just
  logged, after Quote sent its link and note (the first `http` or `https`
  address is the link and the other words are the note), the name of a new bill,
  or the answer to a question card: a staff name, Eps, a Playdate (a month is
  saved as its first day) or session limits. A command closes the question
  (ADR 0007).
- **Undo record**: one row for each change made from a CRM card: who, when and
  the values before and after. `lead undo` takes it back: only its maker, at any
  time, and not after a newer change. Undoing a log entry cancels it; undoing a
  move puts back the stage and the Status. `bill undo` does the same for a bill,
  and undoing an added bill removes it. Undoing a captured fact (`lead capture`)
  puts back the field.
- **Quiet Lead**: on a CRM card, a Lead with no contact for 28 days (Leads), 7 (Negotiations),
  3 (Proposal Made) or 7 (Onboarding). The daily DM, sent while the CRM cards are
  off, still uses 2 for Onboarding.
- **Monday message**: with the CRM cards on, the 10:00 AM message of at most five
  quiet Leads for each person, with one button that opens a review card going
  through them one at a time. It replaces the daily DM.
- **Deferral**: "Ask in 2 weeks" or "Ask in 6 weeks" (`lead defer`): the Lead is
  left out of the Monday message until that day. It is not a contact and the stage
  stays. A contact or a stage change recorded after it ends it.
- **Live role**: a CRM role (`post_producer`, `lead_owner`, `accountant`) listed
  in `T6_CRM_LIVE_ROLES`, so its people have left the trial.

`lead list` reads the open Leads with stage, Lead Owner, Studio, the Lead
contacts and days in stage.

## Fleet

A **Machine** is a computer in the fleet; the Bays row is its record. `t6.bays.fleet`
owns the Machine to Bays mapping and the fleet facts: Serial Number, Munki
Manifest, Ring, Munki Client Version, Last Check-in and OS Version.

- **Rings**: testing, pilot, production. Software is imported into testing,
  verified on the pilot machines, then promoted to production.
- **Role groups**: nine manifests (toc, sound, production, online, dit,
  warroom, coordination-admin, client-facing, interns-temporary). A machine
  manifest includes exactly one. The manifest chain of a machine is itself,
  its role group, `all` and `site_default`.
- **`machine list`** reads every Bays row as a Machine with its fleet facts (role `reader`). It is
  not the Bays of the registry that Bookings use (`t6b_`, #421). **`machine sync`** is the Bays
  write-back as a verb: it previews each Machine's matched row and each fact's old and new value,
  then on confirm writes them. It needs the `fleet` permission, which grants nothing else.
- **`machine edit`** edits other Bays properties through the API, so an app never holds a Notion token
  or a Bays property name. Only the owner-approved list is editable: LAN IP Address, Hostname, Device
  UIID, Has Paragon, Adobe email, Username, Avid System ID, Avid Activation ID, OS Version and
  Paragon License (#531). A property not on it, or a value of the wrong type, fails the whole call.
  It previews each matched row's old and new values and writes on confirm; a blank or left-out value
  means no change, and nothing is cleared. Each applied row is audited (`machine_edit`, with old and
  new values). It needs the `bays_edit` permission, which grants nothing else. Hostname is also a
  row match key, so a caller finds the row by its current name and the new Hostname applies after.
- **Bays write-back**: a machine matches a row by its names against the row's
  Hostname and Name, ignoring case and spaces; a row with exactly that name wins, and ARD's `-NNN` suffix is ignored only when no row has it. It writes
  only to one unique row, never creates a row, never clears a fact, and is a
  dry run unless applied.
- **Staleness**: an observation older than 3600 seconds, or with no time, is
  stale. Its observed facts (client version, OS version, last check-in) are
  not written.

## T6 agent

Spec #856. Each studio Mac with Resolve Studio or Premiere Pro runs one T6 agent. It
pulls its own Mac's jobs from the t6 API over the LAN; nothing on Sixto reaches into a
Mac. Resolve writes follow ADR 0002 rule 10. A person may also write Resolve by hand
through Resolve's built-in MCP; those writes are the person's own, outside T6.

- **Agent**: the one T6 process on a Mac, started by `t6 agent run` (LaunchAgent
  `dev.t6.agent`). It holds the Mac's identity `agent:<host>`, claims only its Mac's
  jobs, runs each in a child process with a time limit, one at a time, and sends the
  **Heartbeat**. `agent list` (reader) shows every agent; `t6 agent status` shows the
  one on this Mac.
- **Adapter**: the part of the Agent for one app (Resolve first, then Premiere). It
  declares its job kinds and answers `ready()` and `run(job)`; its app's MCP status is
  reported apart and never blocks a job. `agent list` shows each Mac's adapters, ready
  or not and why.
- **Ready kinds**: the job kinds whose Adapter is ready now (the Resolve Adapter's are `resolve.plan`, `resolve.apply` and the read-only `resolve.observe`). A claim asks only for these,
  so a closed app or a busy scripting connection leaves the job queued, not failed.
  `agent list` shows them per Mac.
- **Heartbeat**: what the Agent reports every 30 s: versions, each Adapter ready or not
  and why, each app's MCP up or not, the open Resolve and Premiere projects, the
  **Pause** flag and the current job. Only the latest per host is kept. A Mac with no
  Heartbeat for 90 s is unobserved. `agent list` answers it, with the last Heartbeat time.
- **Pause**: a flag on the Mac that stops new claims; a running job finishes. It
  survives restarts, records who set it and when, and has no expiry. Set by
  `t6 agent pause` and cleared by `t6 agent resume` on the Mac; `agent list` shows it.
- **AI agent**: an AI app (for example an assistant in a chat) that acts for one Person with its own secret (#873, ADR 0005).
  It is not the Agent above, which is the T6 process on a Mac, and it is not a Person or a named service.
- **Agent change**: one previewed write of an AI agent, kept by the API under a change ID with its state: `previewed`,
  `waiting_for_tap`, `done`, `refused`, `declined` or `expired`. Only that agent of that Person confirms or
  reads it. It is not the Change plan of a schedule.

## Failed jobs

A job that used all its attempts is failed (dead, in the internal queue). It is never run again. An operator
**dismisses** it with a reason: the job keeps its row, failure and dedupe key, stops counting as failed, and the
dismissal is audited. There are two queues (ADR 0006): the internal jobs in the t6 database (verbs `queue failed` and
`queue dismiss`) and the webhook jobs in the VPS edge queue file (`t6 admin queue`, run on the edge host, with the
dismissal kept in that file). Failed jobs are not re-run: the operator fixes the data another way.

## Concern

A Concern is shared information. It is a waiting-on record, and it is also the
data that makes up the text of the brief (term: **Concern text**), so the
studio can count the Concerns raised at every PSR and see how they age and
close. An app keeps no Concern list of its own. Each Concern has a source:
`person`, `pm_notes_scan`, `date_rule`, `flag_rule`, `pm_notes_read` or
`leave`. A Concern may have no owner and may wait on nobody. None of these
sources is chat text (ADR 0007).

Terms fixed by the owner on 2026-11-23 (Concerns and JO turnover grill). Where
a term describes behaviour that is decided but not yet built, it says so.

- **PSR**: the Monday production status review meeting, and only that.
- **MOM**: the minutes of the PSR (the Notion minutes page and its send). Not
  "minutes draft". Paused from 2026-11-23 until the owner turns it back on.
- **Wednesday brief**: the whole weekly send at Wednesday 10:00 Manila. It
  replaces the Saturday 12:00 send ("PSR brief", "Saturday briefing"). Being
  built. It has two parts:
  - **Master brief**: a DM to each Person with `master_brief` on. It holds
    every Project, every Open Concern and every pending close. It replaces the
    "PSR digest".
  - **Coordinator brief**: the coordinators' Projects, posted to Sixto's
    channel topic. It replaces the per-coordinator "PSR briefing" DM. It holds
    no Concerns until the Concern DM setting says `coordinators` (it says
    `master` at rollout).
- **Open Concerns**: the brief section that lists every open Concern. It
  replaces "Raise at PSR".
- **Closing after PSR**: the brief section that lists the pending closes.
- **Concern line**: one bullet in either section: `Project: text · last
  evidence <date> · owner <name> · waiting on <party> · open N days`.
- **PM Notes**: the Projects text the coordinators write. A **dated line** is
  one under an "As of <date>" header; only dated lines are read.
- **Autoscan**: the run that reads new dated lines, archives them in the PM
  Notes history and matches them to Concerns. It runs daily at 21:00 Manila
  and not at API start; one catch-up runs at start when a run completed before the most recent 21:00
  and none since; the first start after the upgrade runs none. The Monday 21:00 run, after the PSR, is the one that
  settles pending closes.
- **PM Notes history**: every dated line the autoscan has read, one row per
  Project, date and line text, with first seen, last seen and removed (the
  first run the line was absent). It is kept for good; an edited line shows as
  removed plus a new line. Persons with `master_brief` on and the Project's
  coordinators read it
  (verb `project notes-history`).
- **Close**: a person's close of a Concern through Sixto (verb `resolve`). It
  becomes a pending close. Undo (verb `reopen`) cancels it. Over the API both
  follow the verb's role only.
- **Closer**: a Person who triages Concerns in the Concerns sheet. Access is Google
  sharing of the sheet; there is no Closer setting in t6.
- **Concerns sheet export**: a CSV with one row per Concern that is not
  closed (`Open` or `Closing after PSR`), with the actions a Closer may choose
  for it. The API pushes it to the VPS server after each completed 21:00
  autoscan, and the server serves the latest file only to the read token.
  Spec #732.
- **Sheet Submit**: the Concerns sheet's button. The VPS verifies its signed
  POST and queues one job; the main worker applies each changed row with the
  Concern verbs as actor `sheet:<email>`, keeps a result per row (shown as
  `last result` until the next Submit for that Concern) and pushes a fresh
  export. Spec #732.
- **Done line**: a dated line that says a Concern is finished (the scan's
  `settles`). It becomes a pending close. It replaces "announce".
- **Pending close**: a Close or Done line waiting for the next Monday 21:00
  autoscan. That run applies it at its end unless a veto came first. A close
  made after Monday 08:30 Manila waits for the following Monday. A failed run
  applies nothing; the next run that completes applies what it left. A run
  decides only the Projects whose lines it all read. A
  Concern with a pending close is still open, but `concern list` shows it only
  in its `pending` list.
- **Veto**: a dated line, dated between the pending close and that Monday's
  autoscan, that the scan reads as continuing the Concern. It cancels the
  pending close, and dated after the Concern's as-of date. The MOM does not
  count.
- **Data close**: an immediate close from data (a Job Order done, an approval
  granted, a milestone met, a Project date filled in). It replaces "settle".
- **Snooze**, **quiet** and **expired** are not used. Snooze is removed and
  every snoozed Concern was reopened; quiet and expired are legacy states that
  do nothing.

## Schedule snapshot

Modelled in `t6.schedule`; layout in [schedule-monthly-calendar.md](docs/schedule-monthly-calendar.md) (spec #694).

- **ScheduleSnapshot**: `ScheduleSnapshot/v1`, the versioned result of reading one
  tab of a client's calendar-style Sheet: source scope, source revision, layout
  version, read coverage, Groups and Candidates. The planner (#695) consumes it.
  It is never written back to the Sheet and holds no Instagantt IDs.
- **Source scope**: the document and tab a snapshot came from. One tab is one
  dated version of the whole schedule.
- **Group**: one independently read part of a tab (a month block). Its status is
  `complete`, `held` (a problem confined to it; it carries no Candidates) or
  `incomplete` (parts of it were not read).
- **Hold**: a typed exception that stops a Group or the year being guessed, such
  as `ambiguous_year`, `invalid_header` or `weekday_mismatch`.
- **Candidate**: one task the sheet shows: snapshot-local `candidate_key`, title,
  inclusive ISO `start` and `due`, optional tentative marker and source ID, and
  provenance. Its cell address is provenance, not identity across revisions.
- **Read coverage**: the ranges read against the tab's full extent. Incomplete
  coverage (a short read, an unreported size, no merge list) is whole-source
  uncertainty: every Group that is not held becomes `incomplete`. It is never
  evidence that a task is absent.
- **Day state**: what was read at a day-number cell: `read`, `blank`, `unread` or
  `invalid`. Only `read` lets an empty day mean "no task here".
- **Unsupported layout**: the typed result for a tab that is not a supported
  layout; it carries a diagnostic and no Candidates.
- **Month block**, **week band**, **day pair**: the layout's parts: a month name
  with its weekday header, the rows from one day-number row to the next, and the
  two columns that make one weekday.
- **Non-task**: availability ("NA:"), note or break text; never a Candidate.

## Live schedule

Modelled in `t6.integrations.instagantt` (spec #696, contract `t6.integrations.instagantt.live`). The browser sits behind the worker; callers see only these models.

- **ScheduleWorker**: the service interface to the live Instagantt project: `read` returns a LiveScheduleSnapshot, `apply`
  returns an ApplyResult. `BrowserScheduleWorker` also has `reconcile`, which is not on the interface yet.
- **LiveScheduleSnapshot**: `LiveScheduleSnapshot/v1`, one read of the whole grid: scope, read revision, evidence, Coverage,
  tasks keyed by Instagantt's own task ID, and the watched dependency and rollup links. Task state is accepted only when
  Coverage is complete (`usable_for_apply`).
- **Coverage**: rows rendered against rows expected in the live grid. Complete exactly when every expected row was seen once.
  A partial read is a valid response and is never treated as accepted state. (The source Sheet has its own **Read coverage**.)
- **ApplyResult**: `ApplyResult/v1`, what `apply` returns: stage statuses and one **Outcome** per operation, keyed by the
  plan's operation ID. An Outcome has a status (`verified`, `skipped_already_correct`, `blocked`, `failed`, `not_attempted`,
  `uncertain`) and a reason code, never a command.
- **Operation**: one edit or one addition of a ChangePlan, identified by its operation ID.

## Change plan

Modelled in `t6.integrations.instagantt.schedule_sync` (spec #695, ticket #814). Pure: no browser, network or model.

- **ChangePlan**: `ChangePlan/v1`, the planner's output from a ScheduleSnapshot, a
  live Instagantt read and a last-verified baseline: ordered `edits` and
  `additions`, plus `noops`, `conflicts` and `held`. `plan_id` is stable for one
  source tab and target, `plan_version` is the caller's counter, `plan_digest`
  is sha256 of the plan without that field.
- **Edit**: a date change to an existing task, safe because live equals the
  baseline. It names `expected_live`, `proposed` and a `downstream_scope`.
- **Addition**: a reviewed new task with an `expected_absence` check and a
  `placement`. A candidate with no reviewed association is **held**, not added.
- **Conflict**: source and live differ and live moved since the baseline. It has
  no winner. A missing task or cell is never a deletion.
- **Apply**: the worker acts on a ChangePlan in two stages, under one writer lock per project. The **edits stage** runs each
  edit in turn on a fresh read. The **additions stage** runs only if every edit is `verified` or
  `skipped_already_correct`, and creates one task at a time. An outcome is `verified` only after a reloaded read-back; only
  confirmed outcomes are checkpointed. See [docs/instagantt-apply-edits.md](docs/instagantt-apply-edits.md).
- **Checkpoint**: the worker's durable, append-only record for one project. It holds `outcome` lines (confirmed outcomes),
  `attempt` lines and `resolution` lines.
- **Attempt**: the intended values of one operation, written to the checkpoint before its first page step. An attempt is
  **open** until a later outcome or resolution line for the same operation ID closes it. An open attempt means the page may
  or may not have changed, so the operation is never repeated.
- **Reconcile** (#824): after an ambiguous or interrupted apply, the worker reloads and re-reads, then decides each open
  attempt from the live state and the durable attempt record: `verified` (it **landed**, with evidence), **not landed**
  (it did not land: the outcome status is `not_attempted`, a resolution line closes the attempt, and it is safe to re-plan)
  or `uncertain` (stays open). It never writes to the page and never advances a baseline; the caller reads the verified
  results. **Replay** of a plan whose operations are all confirmed makes zero writes and creates nothing twice.

## Consumer contract

The rules every app follows to use t6-core (scope, boundary, the API,
Notion IDs, CI enforcement, version pins) are recorded in
[ADR 0002](docs/adr/0002-consumer-contract.md). The related decisions are
[credential ownership](docs/adr/0003-one-owner-per-credential.md),
[entity identity, relations and history](docs/adr/0004-entity-identity-relations-and-history.md),
[studio verbs](docs/adr/0005-studio-verbs.md),
[the two queues](docs/adr/0006-two-queues.md), and
[no chat text](docs/adr/0007-no-chat-text.md).

## Resolve wheel

The wheel menu for hand work in Resolve (spec #889). Its writes are the
person's own, outside the T6 job path ([ADR 0002](docs/adr/0002-consumer-contract.md), rule 10).

- **Wheel**: the radial menu the overlay draws at the cursor.
- **Slice**: one entry on a Wheel; it runs one action or opens a Sub-wheel.
- **Sub-wheel**: a nested Wheel; at most 8 Slices per ring.
- **Helper**: `t6 wheel serve`, the Python process that talks to Resolve.
- **Target clips**: the selected video clips (`Timeline.GetSelectedClips()`, Resolve 21.0.4 or later); if none, the top video clip under the playhead (`GetCurrentVideoItem()`).
- **Undo last**: restore the composite modes recorded before the last wheel action.
- **Layout file**: the YAML that defines the Wheels and Slices.

## Project

A **client show** that T6 works on. Modelled in `t6.domain` (the descriptive
fields, read from Notion) and `t6.projects.registry` (identity).

- **Project registry**: the single T6-wide record of which Projects exist. It
  owns each Project's ID, code, rotation, bindings and audit history. Notion
  owns the descriptive fields. See
  `docs/adr/0001-project-registry-owns-project-identity.md`.
- **Project ID** (T6 Project ID): the permanent, opaque identifier the
  registry issues at registration, written `t6p_...`. It never changes and is
  never reused. It is not the Notion page ID.
- **Project Code**: the short human-facing code of a Project. Optional. It is
  not identity: codes are reused once a Project leaves rotation.
- **Rotation**: whether a Project currently holds its code. A Project is **in
  rotation** or **out of rotation**, set explicitly and never derived from
  production Status. A new Project starts out of rotation.
- **Historical Project**: a Project out of rotation. It keeps its code on
  record, and a bare-code lookup does not return it while another Project
  holds the code. It is found by its T6 Project ID.
- **Hold** (a code): only a Project in rotation holds its code, and only one
  Project across T6 holds a given code at a time. A Project out of rotation
  keeps its code on record without holding it, so another Project can take it.
- **Unclassified**: the rotation of an imported Project that nobody has
  reviewed yet. It blocks its recorded code until someone **classifies** it as
  in or out of rotation.
- **Binding**: the link from a Project to one external page that stands for
  it, today a Notion page. A page is bound to at most one Project. The
  **active** binding is the Project's current page; a replaced page stays as a
  **legacy** binding and still points to the same Project.
- **Migration**: registering the Projects that existed before the registry,
  one per Notion page, unclassified. It is previewed first, never matches by
  code or name, and keeps every ID on a rerun.
- **Classify**: to decide an unclassified Project is in or out of rotation.
  Only a person decides; Status never does.
- **Legacy reference**: a page ID that still names a Project in a Job Order,
  Deliverable, Drive Assignment or event. It resolves to the
  Project through its binding, including a replaced page's binding.
- **Projection**: the registry-owned values a Notion page displays: T6 ID,
  Project Code and Rotation. Notion shows them; it does not own them. An edit
  there is put back.
- **Sync**: showing an accepted registry change in Notion. It happens after
  the change is committed and its failure never undoes the change.
- **Reconcile**: to compare a Notion page as it is now with the registry and
  act on the difference. Reconciliation changes no Project.
- **Review item**: something reconciliation found that a person must look at:
  an unbound page, an edited projection, or an unavailable page.
- **Register**: to create a Project in the registry. Registration is always
  explicit; nothing is registered or merged by matching a code or a name.

## Frame.io

- **Frame.io worker**: the one process that holds the Frame.io token. It
  serves the `frameio` queue. Nothing else in T6 has Frame.io credentials.
- **Request** (Frame.io): one typed question or step for the Frame.io worker,
  sent as a job on the `frameio` queue. Its **result** is `Ok` or `Failed`.
  A **Frame.io project** is Frame.io's own object, never a T6 **Project**: this file
  writes "Frame.io project" for Frame.io's and "Project" for T6's, and a Project holds at most one
  Frame.io project through its frameio-project Media location.
- **Caller**: any part of T6 that asks the Frame.io worker and waits for the
  result: the main worker, the API (Project Start confirm), t6-notion-reports.
  Almost every request is a read; `CreateProjectFolders` is the one **write**
  request (a Frame.io project and its folders, never a share).
- **Review message**: the one Telegram message to the review chat that says a
  person has finished commenting on a Frame.io file. A **review timer** is
  kept per (file, commenting person) and restarts on each of their comments.
- **Unlinked Frame.io activity**: review activity on a Frame.io project that
  no Project holds (no active frameio-project Media location). The main worker
  **holds** it in the t6 database (the Frame.io worker never opens it) and posts one
  operator card per Frame.io project, a picker of Projects that a coordinator
  (`permission:coordinator`) answers. Tapping a Project runs `frameio project link`; the
  held activity is then **released**, each event once, whatever linked the project
  (the card, the verb, or anything else). It is never dropped and no comment text is
  stored with it. Skipping the card leaves it held and the next event posts a new card.
  When the Frame.io project is linked another way, the pending card is closed as linked elsewhere and edited in Telegram.
- **Link Frame.io project**: a button on the `/project` card, for any active staff
  Person (a staff Person who is not an operator gets the card with only this
  button). It lists the Frame.io projects of the configured T6 Frame.io account that
  no Project holds, most recently updated first, five to a page, with a typed search.
  A second Project choosing a Frame.io project another Project holds is refused, naming the holder.
- **Sign-in**: a person signing in to Adobe so the Frame.io worker has a
  token again. The **sign-in alert** is the Telegram message with the link.

## Ad-hoc lists

An **ad-hoc list** (spec #739) is a short numbered checklist that people make in a linked
chat with `/list CODE name`, on one Deliverable. It is a Package of kind `list` with its
own states, `open` and `closed`. It is not a delivery Package (no Package Spec, no
checklist of the Spec, never in the floor reads), not a Drive list or an Inventory, not
a "review list" of Contact matching and not the Concern list of a brief. "List" alone
means an ad-hoc list only inside `t6.deliverables.lists.lists` and the `list` verbs; elsewhere write what
it is a list of.

- A **list item** has a number, counted from 1 in the order added, that never changes
  and is never reused. It can be ticked and unticked by anyone in a linked chat, and
  dropped by the owner (kept in history, no longer counted). Item text is verb input
  (ADR 0007): the only chat text t6 keeps.
- A **list copy** is one Telegram message that shows the list in one chat and topic. A
  list has a copy in every chat linked to its Project; the worker keeps each copy equal
  to the list (its `rendered_revision` against the list's `revision`) and pins it.
  `/up` posts a fresh copy and turns the old one into "Moved ↓". A reply to a copy finds
  its list. A closed list's copies say "Closed · see Notion". `/copy` makes a new list
  from the unticked items of a closed list and names the list it continues.
- A **Timeline list** is an ad-hoc list with a Timeline attached: `/tl` imports the
  markers of one color of a stamped Timeline as items (each with its timecode), and
  `/tlsync` reads the markers again to add, strike through and rename items. `/tloff`
  detaches the Timeline. It is the same list with the same verbs, not another kind.
- The **ledger** is the Notion record of a closed list: a synced block on the
  Deliverable's page (header, to-dos, the history CSV) and a copy on the Project's page.
  It is written once, by the `list.ledger` job, and never read back.
- A **panel token** (or **link token**) is the random string in the link of a list
  item or a `/lists` line (`https://t.me/<bot>?startapp=<token>`). It is made for one
  copy and one revision, expires, and is replaced when the copy is edited. Opening it
  in Sixto's Mini App (the **panel**) ticks that item or wakes that list as the
  Person who opened it. The panel's paths are in `docs/deployment.md`.

## T6 database and IDs

The **t6 database** is the SQLite store for T6 entities. Its numbered schema
migrations run on open; each records whether it is forward-only. Each migration
must remain readable by the previous release or be marked forward-only. Migrations 2 through 4 are compatible with the previous release. The bindings
column named `project_id` holds IDs of any entity kind. Take a backup before upgrading.

A **T6 ID** is an opaque, permanent identifier whose prefix identifies its kind.
The prefixes are Project `t6p_`, Deliverable `t6v_`, Package `t6k_`, Version
`t6r_`, Timeline `t6t_`, Person `t6n_`, Bay `t6b_`, Booking `t6g_`, Media
location `t6m_`, Concern `t6c_`, Approval `t6a_`, Job Order `t6j_`, Drive
`t6d_`, Milestone `t6s_`, Chat link `t6h_`, Transcript `t6x_`, Abang relay `t6q_`, and VFX shot `t6f_`. Project
IDs retain their existing 24-hex-digit format; the others use 32 lowercase hex
digits. Drive IDs retain their UUID4 format. Existing IDs are never rewritten.
A binding links an external page to an entity ID; replaced pages remain legacy
bindings. Project bindings and registry behavior continue as before.

## Notion reads

Every Notion read goes through the reader layer (`t6.integrations.notion.source.NotionSource`),
never directly through `NotionClient` or `open_notion` (enforced by the AST
guard in `tests/test_notion_read_guard.py`).

- **Default freshness is `mirror`**: callers omit `freshness` or pass
  `freshness="mirror"` so routine reads can be served from the local mirror once
  enabled.
- **Explicit `live` reads**: callers pass `freshness="live"` only by explicit
  choice — for write confirmations and pre-write checks, live schema or option
  lookups, unmirrored page block bodies (`list_block_children`), webhook
  reconciliation, one-off migrations, or explicit live reads like `jo get`.
- **Allowlisted reasons**: every `freshness="live"` call site outside
  `t6.integrations.notion.source` must be listed in `LIVE_READ_ALLOWLIST` in
  `tests/test_notion_read_guard.py` with a one-line reason explaining why live
  Notion is required.
