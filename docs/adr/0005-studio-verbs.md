# 5. Studio verbs

Date: 2026-11-14. Status: accepted. Source: spec #178.

## Context

Today's commands have unrelated shapes, and callers cannot rely on one typed
contract for studio rules, safe writes and future tool discovery.

## Decision

Commands use `t6 <noun> <verb>`. Writes use studio verbs, with no generic
`update` or `delete`; common reads are `list`, `get`, `find` and `activity`.
A declarative verb registry describes each verb for the CLI, JSON command
catalogue and MCP server (read-only until the amendment of 2026-12-23 below).

Every verb returns one of **Done | Preview | NeedsPerson | Refused(rule) |
Ambiguous**. Every write is previewed before confirmation. Preview returns a
signed, single-use token; confirm sends that token back. When a preview needs
work only a worker can do, the call returns a job ID and the job result is the
Preview with its token. Tokens expire and refuse changed input. Every write is
idempotent by key, so callers can retry safely. (2026-11-15: the resume of a begun
`project start`, one whose Approval was made under its key, skips only the token
expiry, so a begun Start may be finished after its token expired. 2026-11-16 (#382): confirm only requests the Approval; the apply is a job, which needs no token, and a failed Start is applied again by confirming it with the same key and token, even past its expiry.)

The actor is the authenticated Person or named service, never a flag supplied
by the caller. Each API secret is bound to one Person or named service; only
the gateway may act on behalf of a Telegram ID. A role-to-verb table decides
authorization.

Every verb has Pydantic input and output models; JSON schemas are generated
from those models. Keep the hand-written standard-library HTTP server for the
API: the typed models and schemas do not require a server framework, and
retaining the existing server avoids adding one solely for this contract.

## Consequences

- Callers must handle all five outcomes and preserve idempotency keys across
  retries. A preview alone does not perform the write.
- The server must enforce authentication, authorization, token and idempotency
  rules; keeping it does not remove those responsibilities.
- Adding a verb includes its models and registry entry, keeping command
  discovery and the API contract aligned. A write verb's entry also has its AI
  agent group (see "AI agent groups").

## Exception, 2026-12-01: the `list` write verbs apply at once

The write verbs of ad-hoc lists (spec #739) are exceptions to "every write is previewed": `list make`, `list add`, `list tick`,
`list untick`, `list drop`, `list owner`, `list close`, `list copy`, `list up`, `list import`, `list sync` and `list detach` return
Done (or Refused or Ambiguous) at once, with no Preview and no token. They are typed as a chat reply (`/add`, `/done 3`) or tapped
in the panel, and a chat reply has no second step: a preview would stand between the person and the 👍. The write is small, and the
append-only history makes it visible and undoable by a later verb (`list untick`).

The guard that replaces the preview:

- The caller must be an active Person (role `person`, like `approval`, `package` and `abang`). Anyone in a linked chat may tick or
  add; `list drop`, `list owner`, `list close` and `list copy` are the owner's only, and a closed list is final.
- Every call is idempotent by key (`verb_requests`, as for the other studio verbs). The chat command key or the panel `request_id` is
  the key, so a retried command or tap changes nothing the second time. A key reused for a different request is Refused.
- Every change writes a row to `list_history`, which is only appended to. Item numbers never change.

Reads of lists (`list history`, `list lists`) are ordinary read verbs. No other noun may skip the preview without a new note here.

## Exception, 2026-12-23: `vfxprep plan` applies at once

`vfxprep plan` (#936) queues the read of a Resolve project that the vfxprep writes are planned from. It returns Done with the job number, with
no Preview and no token, because it writes nothing in Resolve: the person previews and confirms the write made from that read. The grant, the
gate and the idempotency key are those of the writes.

## Exception, 2026-12-23: `drive approve` applies at once and has a one-tap undo

`drive approve` (#724) settles one Inbox Item from a single choice, with no preview. A verb may skip its preview only if the action
can be undone in one tap and nothing leaves the studio (decision on #178, 2026-12-01), so `drive approve undo` (#829) takes one
Approval back, also with no preview. It takes the Item (capture and item number) and needs `drives`, like `drive approve`.

- It undoes the last `drive`, `new` or `not_a_drive` Approval of the Item. `none` settles nothing and has no undo.
- History stays: a Movement gets an appended correction, never a delete, and custody goes back to what it was. A Drive that `new`
  created is removed, and the audit log records it. The Short name confirmation and the Reference photo go back.
- There is no time limit. It is refused once anything newer was recorded on a Drive the Approval touched (a Movement, custody
  event, Assignment, edit, scan or later Approval, undone or not), when the Capture was undone, and for an Approval made before
  the undo existed, whose earlier state was not kept.
- The guard for retries is the idempotency key: a repeat under the same key returns the first result and writes nothing, so a late
  retry of an undone Approval does not approve the Item again. Telegram buttons shown after an undo carry a new count, so a late
  tap on an older button is rejected. A tap, and the `inputs` it hands back for a typed answer, carry a key made from the
  button and the undo count (`undos`) or Approval number (`approval`) it was offered for; the write refuses an outdated one
  (`stale`) inside its transaction, also when that answer never arrived before.

## AI agent groups

Date: 2026-12-24. Status: accepted by the owner. Source: spec #873, #954.

An AI agent is an AI app that acts for one Person with its own secret. Every write verb (`read_only` false) declares what such an agent
may do with it, as `Verb.ai_group` in the registry. `t6 commands --json` and the API's command catalogue show it as `ai_group`; a read
shows none. A write verb without a group is closed to AI agents (the catalogue shows `not_offered`), and `tests/test_ai_groups.py` fails
and names it. The API enforces the groups (#955).

| `ai_group` | The AI agent |
| --- | --- |
| `alone` | does it alone |
| `tap` | prepares it, and the Person taps to confirm |
| `never` | never does it |
| `not_offered` | is not offered it in the first version |

To choose the group of a new write verb, take the first row that fits:

1. `never`: it decides who may do what or who counts as whom (permissions, granting or denying an approval, a Person's Telegram account
   or classification), it is a decision only one named party may take for themselves (`abang accept`: the freelancer), or it is an
   owner-only restore.
2. `not_offered`: a technical reason, not a question of trust: it takes or returns photos, only one service or schedule calls it, it is
   an LLM call an agent has no need for, it depends on a Telegram command, or it has no idempotency key.
3. `tap`: it is hard to take back or reaches other people. That is any of these:
   - no other verb can correct it;
   - it sends somebody a new message, also by releasing a held one;
   - it writes on a studio Mac, or writes a file others work from (`vfxprep export`: a Google Sheet);
   - it records that a person checked something;
   - it starts, ends, locks or removes something others rely on (a Project's state, `close`, `cancel`, `deliver`, `accept`, `reject`);
   - it changes who owns or is assigned to something other than a Job Order or a Drive, or how t6 is wired to a sheet, Mac, chat,
     Timeline or Frame.io project.
4. `alone`: everything else. Another verb can correct it, nobody gets a new message and nothing is written on a studio Mac. A verb that
   only adds a record or a note (`version add`, `contact create`, `jo note`) counts as correctable: a later entry supersedes it.

In doubt, choose `tap`. Accepted cases that the rows alone would not settle:

- `jo raise`, `jo assign` and `jo reassign` are `alone`: T6 sends the assignee no message, although the Job Order appears under their name
  in Notion.
- The `list` verbs that are `alone` stay so although, with a chat given, `list make` and `list copy` post the list there and a tick edits
  the posted copies: they already apply at once (below).
- `list drop`, `list detach`, `media unlink` and `crm cancel` remove something and are `alone`: the change is small and its history stays.
- `bay book`, `booking move` and `booking extend` are `alone`: Google Calendar sends no invitations for them.
- `drive approve` and `drive approve undo` are `alone`: the undo (#829) takes an Approval back.

## Role-to-verb table

Each verb declares one role in `t6.verbs` (`Verb.role`); `t6 commands` lists every verb with its role. A role is `reader` (any active
staff Person and every named service), `person` (any active Person), `staff` (an active staff Person), or a permission (`admin` is
the owner). A change to a row is a change to the verb's declaration and to this table. Rows added with spec #856:

| Verb | Role | Who |
| --- | --- | --- |
| `change confirm`, `change get` (#955) | `person` | Any active Person, and only for an Agent change their own AI agent previewed. Anyone else is told there is no such change. |
| `agent list` | `reader` | Every Mac's T6 agent from its last heartbeat. Also a `t6 mcp` tool. Read by the fleet page and the Ansible inventory through a service identity. |
| `agent usage` | `admin` or `agent_usage` | The owner, and the fleet page: weekly calls per verb and identity (and AI agent, #953) for the last 12 weeks, from the verb-call table (kept 90 days); `include_outcomes` adds `by_outcome`, split by outcome (#910). Also a `t6 mcp` tool; the API refuses it to any caller without `admin` or `agent_usage`, the `mcp` service included. |
| `crm log`, `crm update`, `crm done`, `crm cancel`, `crm entries` (#925) | `staff` | Any active staff Person. A billing entry exists only for a Person with `pipeline`: for anyone else it is not listed, and changing it answers "Entry not found". Anyone may log one. `project crm-links` and `project links` leave out billing links, and `project activity` leaves out the history of billing entries, in the same way. A `project links` lookup by chat never shows billing links. Without `pipeline` a note is left out of every `crm` answer and `note_hidden` says there is one, except a note the caller sent in that request. |
| `lead move` (#982) | `staff` | Any active staff Person. Refused `crm_cards_off` while `T6_CRM_CARDS` is unset. |
| `lead capture` (#985) | `staff` | Any active staff Person. Refused `crm_cards_off` while `T6_CRM_CARDS` is unset. |
| `lead defer` (#987) | `staff` | Any active staff Person. Refused `crm_cards_off` while `T6_CRM_CARDS` is unset. |
| `lead undo` (#981) | `staff` | Any active staff Person, and only for a change they made themselves. Refused `crm_cards_off` while `T6_CRM_CARDS` is unset. |
| `bill list`, `bill add`, `bill update`, `bill remove`, `bill undo` (#990) | `pipeline` | Only holders of `pipeline`; `admin` does not include it. Anyone else gets the same refusal whether or not a bill exists. `bill undo` takes back only the caller's own change. Refused `crm_cards_off` while `T6_CRM_CARDS` is unset, and `bills_off` without `T6_CRM_BILL_PAYMENT_DAYS`. |
| `vfxprep plan` (#936) | `staff` | The owner, or a staff Person with a live `vfxprep_write` grant on the Package (`no_grant` otherwise). |
| `vfxprep job` (#936) | `staff` | A staff Person, for the plan and apply jobs they started; the owner for all. Anyone else is told there is no such job. |
| `person set-google` (#1017) | `admin` | The owner: who counts as whom at the CRM web app's sign-in. Never an AI agent. `person get` shows the address only to `admin`. |
| `crm pipeline` (#925) | `pipeline` | Only the Persons on the pipeline page's access list; it shows billing. `admin` does not include it. |

`agent_usage` (#872) is a read permission that allows `agent usage` and nothing else; `admin` includes it. The fleet page's service
`fleet-page` (mclbautista/t6-fleet#1) and the operations stewardship service `hermes` (#910, to follow verb adoption, refusals, errors
and previews never confirmed) are the services meant to hold it, through `T6_API_SERVICE_PERMISSIONS`. Not `admin`, which is far
broader, and not `fleet`, which also allows `machine sync`, a write.

`agent usage` with `include_outcomes: true` also returns `by_outcome`: counts per week, verb, identity and outcome (`done`, `preview`,
`refused:<rule>`, `error:<status>`), with no input or result. Without it the result is unchanged.

Staff roles (spec #856 D14):

| Staff role | Verbs |
| --- | --- |
| Assistant editors | `/vfxprep` in Telegram: the `vfxprep` reads (`reader`) and writes (`staff`). A write needs the owner or a live `vfxprep_write` grant on the Package (`no_grant` otherwise). |
| Online editors, TOC and colorists | The read-only fleet status: `agent list` (`reader`). No record links a person to a Mac, so they see every agent Mac. |
| The owner | Everything above, and `agent usage` (`admin`, which includes `agent_usage`). |
## Exception, 2026-12-23: the CRM log write verbs apply at once

`crm log`, `crm update`, `crm done` and `crm cancel` (#925) apply without a preview, like `crm snooze`: they are typed in a chat or tapped on
the DM. Nothing is lost by a wrong one: every change is an append-only version, `crm done` has an undo, and `crm update`, `crm done`,
`crm cancel` and the DM buttons refuse an outdated revision, also when the change would write nothing. Two repeats are harmless instead of
refused: a DM button is not outdated by the same person's own earlier Done and Undo, and a row of the CRM Sheet that already reads like the
current entry, or that nobody edited, imports as "Unchanged" and writes nothing. Each write and each DM tap needs an idempotency key
(`verb_requests`), so a retry changes nothing.

Changed 2026-12-26 (owner, #1010): `crm update` and a row of the CRM Sheet refuse an outdated revision only when the same field changed.
An edit changes the fields that differ from the version it started from. It goes in on top of the current version unless one of those was
changed to another value since; then the whole edit is refused (`stale`) and the reason names the field. An unknown starting version and a
cancelled entry are still refused. The Sheet row then shows every field of the new version. `crm done`, `crm cancel`, the DM buttons and
`lead undo` still refuse any newer change.

## Exception, 2026-12-26: a CRM card saves on one tap, and `lead undo` takes it back

A tap on a CRM card saves at once, with no preview (owner, #838): **Call**, **Message**, **Meeting** and **Quote sent** (#981) write a
`crm log` entry. Every saved card has **Undo**, which calls `lead undo`. Both apply at once. Nothing leaves the studio.
The typed answer after **Quote sent** (#1004) puts a link, a note, or both on that entry, at once and as part of the same action.

- Each action has one row in `crm_actions`: who, when, and the values before and after. A note is not among them (ADR 0007).
- `lead undo` puts back what that action changed: for a logged contact it cancels the entry, as `crm cancel` does, and nothing is
  deleted. Only the Person who made the change can undo it, and there is no time limit. It is refused once anything newer changed
  the entry ("Changed after this, so I can't undo it.").
- Each write and each tap has a key, so a retry changes nothing. A tap's key is its card and version, so one button saves once. A version of the review card (#987) also counts only the first button tapped, so two buttons tapped together save once.
- `lead undo` is `alone` for an AI agent (owner, 2026-12-26).

**Moving a Lead (#982).** `lead move` and the card's move buttons apply at once too. A move adds its stage history row and queues
its Notion Status write in one transaction; `lead undo` puts back both, and is refused after a newer change, also one made in
Notion. A Status changed in Notion before the write is kept. `lead move` needs an idempotency key and is `tap` for an AI agent,
because it can start a Project (owner, 2026-12-26). It does not replace `project start`, which keeps its Approval.

**Bills (#990).** The same exception covers **Sent**, **Paid**, **Remind me next week**, **Remove** and **Add a bill** on a `/bills` card,
and the verbs `bill add`, `bill update`, `bill remove` and `bill undo` that do the same. They apply at once and nothing leaves the studio.

- A bill and a Project's own payment period are append-only versions (`crm_bill_versions`, `crm_bill_periods`). Nothing is deleted.
- Each change has one row in `crm_actions`, and `bill undo` puts back what it changed, on the rules of `lead undo`. Undoing an added bill
  removes it.
- `bill update` and `bill remove` name the revision the caller read; an outdated one is refused, so a second tap saves nothing.
- Each write and each tap has a key, so a retry changes nothing.
- The `bill` write verbs are `alone` for an AI agent (owner, 2026-12-26).
- While `/bills` is on, `crm log`, `crm update` and the CRM Sheet's Import make no new billing reminder ("Use /bills for this").
- t6 itself adds and dates the three stage bills, from a move and from the Notion `Stage` (#991). `lead undo` of a move takes back those
  it added that nobody changed since.

**Capturing a fact (#985).** `lead capture` and the answers on a question card set one Notion field of a Lead at once, with no
preview: Lead Owner, Lead Type, Project Type, Eps, Playdate, session limits or Lost Reason. `lead undo` puts back the value before,
and is refused when the field no longer holds what was written or a newer capture set it, unless that newer capture was itself undone; a field that already holds the value
before counts as undone only after an earlier Undo that got no answer. A Playdate with an end date is never written over, nor is a Lead
Type or Lost Reason that t6 does not know, because Undo could not put it back. `lead
capture` does not check that the Project is a Lead. `lead capture` needs an idempotency key and is `alone` for an AI agent. A typed
answer counts once per card, also after Undo: the gateway key of a reply, never its text, is kept before anything is written. The
API server handles the taps and replies of one question card one at a time, and drops one whose card changed while it waited. It
also handles the captures and undos of one Project one at a time, so that a change asked for twice at once is written to Notion
once. A write whose answer was lost reads Notion before it is tried again: the requested value counts as saved, the value before is
written again unless a newer capture that was not undone set the field, and any other value is a newer edit, which is refused. An answer that waits for
Try again and did reach Notion is kept as saved when its card moves on or closes, if Notion answers that check; otherwise its value
is dropped. A card closed because its move was taken back keeps the Undo of every saved answer, also one saved while it was closing.
A Lead Owner is written, tried again and put back as the Contact page that the Person has at that moment.

**Asking about a Lead later (#987).** `lead defer` and the review card's **Ask in 2 weeks** and **Ask in 6 weeks** apply at once. It
hides the Lead from the Monday message until that day; it is not a contact and the stage stays. `lead undo` ends it, and is refused when
the Lead was deferred again since, unless that newer deferral was itself undone. `lead defer` needs an idempotency key and is `alone` for an AI agent (owner, 2026-12-26).

## Amendment, 2026-12-23: AI agents change data through the API (#873)

Accepted by the owner in a grilling session on 2026-12-23; the groups of write verbs were accepted on 2026-12-24. This replaces the
read-only rule for MCP clients in the Decision above, for **AI agent** secrets only. The `mcp` service stays masked and read-only.
The rules hold in the API, so they are the same through `t6 mcp`, the `t6` command and a direct call.

1. **Identity.** Each AI agent of a Person has its own secret, mapped to the Person, the agent name and a real-names switch in
   `T6_API_AI_AGENT_SECRETS`, apart from `T6_API_SECRETS`, so that a previous API version still starts. The agent acts as that
   Person: the Person's role checks apply first, and an agent never has more access than its Person. The history also shows the agent.
2. **Real names.** The switch is off unless set. It is on for the four agents of the owner named in the grill result on #873 and
   off for every other agent. With it off, every read is masked, also for the owner, and every write is refused. It
   belongs to the agent, not to the model behind it.
3. **Preview, then confirm.** Each write tool returns a Preview that says nothing is saved yet. One confirm tool is shared by all
   writes. t6 makes the idempotency key at the Preview and the confirm reuses it, so a retry never writes twice. Writes that this
   ADR lets apply at once stay one step.
4. **Which writes.** Every write verb is in a group: the agent does it alone; the agent previews and the Person confirms with a tap
   on Telegram; never through an agent (permissions, granting approvals, owner-only restores). A verb that is not offered in the
   first version, or has no group, is closed to agents.
5. **Files.** An AI agent never sends a file path. It sends the contents. Photos are not in the first version.

Built so far: decisions 1 and 2 (#953), and the taps of decision 4 (#957, #958, below).
Decision 3 and, for decision 4, the group `alone` (#955): an AI agent with real names
previews such a verb, gets a change ID and "Not saved yet", and saves it with `change confirm`; `change get` reads it. The API
makes the idempotency key, keeps the inputs, key and preview token, runs the original verb at the confirm (so the Person's role
checks apply again), and clears the inputs once the change is finished or expired (15 minutes). `force` on a Booking is dropped.
The `alone` verbs with no Preview are saved at once (#956). The answer carries an idempotency key, made by `t6 mcp` or the API when
the agent sends none, and `t6 mcp` gives it back also when the API gave no answer. The same agent's same call with that key returns
the first result, after the Person's permissions are checked
again; the key with another call is refused. The API keeps a hash of the call, not its inputs. `meeting-notes append`
writes to Notion, so its key is taken before the write and a call that got no sure result answers `unconfirmed` afterwards.
Still refused: the groups `never` and `not_offered`, a verb without a group (`ai_agent_never`,
`ai_agent_not_offered`).

**The tap (#957).** `change confirm` of a `tap` verb saves nothing: the change waits (`waiting_for_tap`) and the Person gets an
operator card in their own Telegram chat with the agent, the command, the plan with real names, **Confirm** and **Decline**.
Only that Person's tap counts, through the existing `/tap` route. The card is valid for 24 hours; the life of a preview token does
not apply, because at the tap the API makes a new Preview from the kept inputs and confirms it, so the Person's role checks apply
again. A tap is also refused when the agent has since been switched off or lost real names. The inputs and plan are cleared once
the change is saved, refused, declined or expired.

**Changed data, no Preview, Approvals (#958).** When the Preview made at the tap differs from the card's plan, nothing is saved:
the card shows the new plan and asks again, and Confirm on the older card saves nothing. Values that are new in every Preview are
left out of the comparison (the `media_id` of `media link` and `frameio project link`; a Timeline's generated stamp is kept under the change's key). A `tap`
verb with no Preview (`list up`, `list owner`, `list close`, `meeting-notes trash`, `meeting-notes mark-sent`, `lead move`) is not run at the
agent's call: after the Person's role check its card shows the inputs, and it runs at the tap. `project start`,
`project link-chat` and `project unlink-chat` send only their Approval card, at `change confirm`, and the Approval's own rule
decides who may tap. A granted Approval writes the chat link even after the preview token's 15 minutes; a Project Start is
applied by the worker and the change stays `waiting_for_tap` until then; a denied Approval leaves the change `declined`. Once
the Approval is decided the change no longer expires: it ends, and its write is recorded, when the chat link is written or the
worker applies the Start, whether or not the agent reads it. What a worker, a Mac agent or the transcribe worker writes for an
agent's change names the agent in Audit and Activity. The
agent reads the plan of `project start` with the same call and `job`, without a token.

Decision 5 (#959): an AI agent sends a file's text (`file_contents`, or `csv` for `transcript speakers`), at most 100,000 bytes.
The API refuses a path (`ai_agent_file_path`), in every verb that has one (also the workbooks of `drive reload`, and the
turnover folder and file names of `vfxprep read`, which therefore cannot be done by an AI agent (it stays in the group `alone` but is
not offered as a tool, because an agent cannot send a turnover folder), and the turnover folder of `vfxprep mark`,
`nest`, `rename` and `undo`, for which the API uses the folder of the Package's last `vfxprep read` (`undo`: that of the apply job it
reverses)), data-source settings (`ai_agent_data_sources`) and longer text
(`ai_agent_file_size`), and uses its own data sources for `package prepare` and `vfxprep prepare`.

Amendment, 2026-12-24 (#974), accepted by the owner: an AI agent may send a NAS folder path in `media link`. This is an exception to
decision 5 above (#959) and to the rule of #873 that an agent never sends a file path. It is safe because:

- `media link` saves the path as a Media location. It opens nothing.
- It is in the group `tap`: the Person sees the path on the card and approves each link.
- The transcribe worker opens a linked folder only inside a configured share (`resolve_share_folder` in
  `src/t6/integrations/transcribe/worker.py`).

The limit: the exception covers only the `ref` of `media link`. Every other path named above is still refused.
