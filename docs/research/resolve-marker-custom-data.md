# Resolve timeline marker custom data: fact check (t6-core#185)

Research date: 2026-11-14. Scope: [issue #185](https://github.com/mclbautista/t6-core/issues/185),
a fact check under [spec #178](https://github.com/mclbautista/t6-core/issues/178).

**Status: complete 2026-12-03 (#579), see the last section.** All four #579 questions are answered there. The 2026-11-14 text below is kept as written.

**Status on 2026-11-14: partly done.** Question 3 (reading markers without Resolve open) is
answered from the project server's database catalog. Questions 1 and 2 need
Resolve's scripting API and a test project, and are NOT answered yet. The
first-frame marker stamp is therefore **not** declared viable or not viable
here. See "Still open" and "Verdict so far".

## How this was checked

- Date, host and approval: 2026-11-14, Cyril's written approval for a
  read-only inspection of the Resolve project server on Sixto.
- Read-only only: process and file checks, then `SELECT` on catalog tables
  (`information_schema`, `pg_catalog`) of ONE database. The session was set
  `default_transaction_read_only=on`. No project content was read, no project
  name appears in this note or was written anywhere, and nothing was changed,
  locked, dumped, backed up or restored.
- The database is called "database 1 of 4" here: the largest of the four
  non-template databases on the server, picked by size so that no name is needed.

## The setup (what is true today)

| Item | Finding |
| --- | --- |
| Project server | DaVinci Resolve Project Server **20.0.0**, installed on Sixto |
| Database | Native PostgreSQL **13.4** (EnterpriseDB build), not a container. Data in `/Library/PostgreSQL/13/data`, started at boot by the launchd job `com.edb.launchd.postgresql-13`, port 5432 |
| Databases | 4 non-template databases (sizes in MB, largest first: 27145, 22, 7, 7) |
| Use | Live: editors' machines hold open connections (5 sessions at the time of the check). Treat it as production. |
| Resolve Studio on Sixto | **Not installed.** Only the project server app. No `Developer/Scripting` folder, so `DaVinciResolveScript` and `fusionscript` are not available on Sixto. |
| Resolve on the 202 Mac Pro | DaVinci Resolve **21.1.0** at `/Applications/DaVinci Resolve`, scripting folder present (`DaVinciResolveScript.py`, `fusionscript.so`, README, Examples). Whether it is the Studio edition is not shown by the app's `Info.plist`; a scripting call (`GetProductName()`) will say. Resolve was not running. |
| Version gap | The client on the Mac Pro (21.1.0) is newer than the project server (20.0.0). A newer client may ask to upgrade the server's database format. This matters for any test that copies a project to the project server. |

## Question 3: how can markers be read without Resolve open?

**Answer: not as plain columns.** In database 1 of 4 (schema `public`, 136
tables, all with `uuid` ids):

- The only column named like a marker is `Sm2TiItem.MarkersBA`, type `bytea`
  (a serialized byte array; "BA" is Resolve's name for byte array). It belongs
  to a timeline item (a clip placed on a track). The only other match is
  `SmTimelineFilter.FilterMarkerSubMode` (a filter setting, not marker data).
- No table has "marker" in its name. No column is named for custom data.
- Timelines are in `Sm2Timeline` (about 34,000 rows by the planner estimate),
  which is linked to `Sm2Sequence` and the track tables `Sm2TiTrack` (about
  267,000 rows) and `Sm2TiItem` (about 10,400,000 rows). Their columns are
  mostly `bytea` blobs: `Sm2Timeline.FieldsBlob`, `Sm2Timeline.ImportExportMetadataBA`,
  `Sm2Sequence.FieldsBlob`, `Sm2Sequence.PinsBA`, `Sm2Sequence.UIElementsState`,
  `Sm2TiItem.FieldsBlob`, `Sm2TiItem.MarkersBA`, `Sm2TiTrack.FieldsBlob`.
- A timeline has a plain `Name` and a `Sm2Timeline_id` (uuid), and plain
  creation and modification times. The first-frame marker would live in a blob.

So marker custom data, if it is stored at all, sits inside a binary blob, most
likely `Sm2TiItem.MarkersBA` for markers on items, and somewhere in the
`FieldsBlob` / `PinsBA` columns for markers on the timeline itself. This
catalog check cannot say which blob holds a timeline marker, or whether the
custom data string is stored there in a readable form, because that needs
reading blob content (project data), which was out of scope.

**What this means for T6 (not a verdict on the stamp):** reading a timeline's
`t6t_` marker without Resolve open would mean decoding Resolve's undocumented
binary format from PostgreSQL. That is fragile and tied to Resolve's version.
The expected answer in #185 stands: reading depends on Resolve running (its
scripting API) or on the bay scanner (#18), not on plain SQL.

## Still open (needs Resolve's scripting API)

1. Can marker custom data be written and read through the scripting API
   (`Timeline.AddMarker(frameId, color, name, note, duration, customData)`,
   `Timeline.GetMarkerByCustomData(customData)`, `Timeline.GetMarkerCustomData(frameId)`)
   in Resolve Studio 21.1.0?
2. Does the custom data survive: a `.drt` export and import; a project backup
   and restore; copying the project to the project server; duplicating the
   timeline (and does the duplicate keep the same stamp, which would be a
   "conflict")?
3. (Follow-up to question 3) In a test project on a PostgreSQL database, is the
   custom data readable inside the marker blob, so a scanner could read it
   without Resolve?

A test plan with a throwaway project is in the thread for Cyril's approval; it
uses only a new project named `T6-TEST-185-<date>` and never an existing project
or the live project server.

## Verdict so far

Not yet. Question 3 is answered (not plain columns). Whether the first-frame
marker stamp is viable depends on questions 1 and 2. If the scripting API
cannot read the stamp back after an export or a restore, the proposed
alternative is to keep the `t6t_` ID in the timeline's name or in a Project
database table that T6 owns, and not in Resolve's data. That is a proposal, not
a finding, and it is not decided here.

## Results 2026-11-14 and 2026-11-15 (from the #185 comments)

Scripted test on the 202 Mac Pro, Resolve Studio 21.1.0.14, throwaway projects in a new local disk database.

- `AddMarker` with customData, `GetMarkerByCustomData`, `GetMarkerCustomData` and `UpdateMarkerCustomData` work.
- The stamp survives `.drt` export and import and `.drp` project export and import.
- `DuplicateTimeline` keeps the same stamp: a conflict T6 must detect and re-stamp.
- `Timeline.GetUniqueId()` is stable across reloads but changes after a duplicate, a `.drt` import and a `.drp` import. It can only be a hint, never the key.
- Verdict: the first-frame marker stamp is viable, with those conditions.

## Results 2026-11-22 (#579)

Scripted test on the 202 Mac Pro (macOS 15.6.1), `GetProductName()` "DaVinci Resolve Studio", `GetVersionString()` 21.1.0.14. Owner's written OK, throwaway projects only. The scripting API cannot create a database, so a new disk database entry `T6-TEST-579` was added to Resolve's database list (config backed up and restored afterwards); every call checked `GetCurrentDatabase()` first. No existing database was opened or listed, and no upgrade prompt appeared.

- **frameId is an offset from the timeline start.** On a 24 fps timeline starting at 01:00:00:00 (`GetStartFrame()` 86400), `AddMarker(0, ...)` sits on the first frame; frameId 86400 is a separate marker one hour in. `AddMarker(-1, ...)` returns False.
- **Saving persists the stamp.** `SaveProject()` returned True; after `CloseProject` and `LoadProject` the marker kept its customData, including a value set by `UpdateMarkerCustomData`.
- **A script runs against an open Resolve** (default project, then the test project) without trouble. Not tested with an editor's real project open.
- **Project server write and read: not tested.** It needs a database on the project server; only the live one is reachable, and the 21.1 client against the 20.0 server may offer a format upgrade, so it was left alone.
- **Project open by another user: not tested** (no safe second client). Resolve's log shows it takes a project lock on load and releases it on close.
- **Restore: not tested.** `ArchiveProject(name, path, False, False, False)` returned False with a file or a directory path. **Calling `ArchiveProject(name, path)` with two arguments made Resolve's process disappear; never call it that way.** With no archive, `RestoreProject` was not run.
- `ExportProject(name, path.drp, False)` and `ImportProject` returned True, and the imported timeline kept its stamp.

Open: writing a project on the project server, a project locked by another user, and restore. Until then the Resolve worker treats every load or write failure as a final job failure with its reason.

## Results 2026-11-24 (#579, project server)

Scripted test on the 175 Mac mini (`202A-Mac-Mini-M4`), `GetProductName()` "DaVinci Resolve Studio", `GetVersionString()` 20.0.0.49, in the owner's Resolve session. Owner's OK in chat, 2026-11-24. The project was `<test-project>`, a project on the network project server that was already open in Resolve (the one timeline, "Timeline 1", started at frame 86400 with no markers). No other project was loaded, no database was switched, and `ArchiveProject` was not called. The scripts were run over SSH from the Mac mini the owner uses, composed for this test; they are not committed.

- **Project server write and read: works.** `AddMarker(0, "Blue", "T6 test 579", "throwaway", 1, "t6t_TEST579A")` returned True and `GetMarkers()`, `GetMarkerCustomData(0)` and `GetMarkerByCustomData(...)` returned it. `UpdateMarkerCustomData(0, "t6t_TEST579B")` returned True. Frame id 0 is the first frame, as in 21.1.
- **Save and reload keep the stamp.** `ProjectManager.SaveProject()` returned True. `CloseProject`, then `LoadProject("<test-project>")`, then `GetMarkerCustomData(0)` returned `t6t_TEST579B`. In Resolve 20, `SaveProject` is on the ProjectManager; `Project.SaveProject` does not exist.
- **The worker can run while Resolve is open with the project loaded.** The test ran against a Resolve that had the project open; nothing blocked. An editor actively working in the project was not tested.
- **A woken Resolve answers `None`.** Right after the Mac woke from sleep, project and timeline reads worked but `GetCurrentPage()`, `GetCurrentDatabase()` and `AddMarker` returned `None`, and nothing was written. About 10 minutes later, with the Mac awake, the same calls worked. The worker must treat `None` from a call that should return a value as a failed job (`scripting_not_ready`), never as an empty result, and must not retry silently. `GetCurrentDatabase()` still returned `None` on this version; do not depend on it in 20.
- **Locking:** Resolve's log shows `Lock project <id>` when a project loads and `Unlock project <id>` when it closes, also on the project server. Another user holding the project was not tested (no safe second client).
- **Restore: not tested.** `ArchiveProject` crashed Resolve on the 202 Mac Pro (above) and was not called.

Left on the project server: the marker `t6t_TEST579B` on the first frame of `<test-project>` / "Timeline 1". The worker's rule is never to delete a marker, so it was not removed.

Open: a project locked by another user, restore, and an editor using the project at the same time.

## Results 2026-12-03 (#579, second client, restore, copies)

Scripted tests over SSH, with the owner's OK in chat on 2026-12-03:
- **The 175 Mac mini** (`202A-Mac-Mini-M4`): "DaVinci Resolve Studio" 20.0.0.49, connected to the network project server.
- **A second client, the 180 Mac** (`202-Edit-M2-Max-9`): "DaVinci Resolve Studio" 20.3.1.6. It had no Python, so a standalone CPython 3.12 was copied to a temporary folder.

Only `<test-project>` and the copies the owner made were touched. Every test timeline and marker was removed afterwards, and `ArchiveProject` was not called. These results are the input to the T6 agent's `timeline.stamp` (#863) and the Resolve adapter (#860) under spec #856. The single Resolve worker that the earlier sections assume is being retired (#861).

### Question 1: project server write and read, with a project the script loads

- **A write that is never saved survives a close and a load.** `AddMarker(0, "Blue", "T6", "T6 Timeline stamp", 1, stamp)` on a new timeline, with no save, then `ProjectManager.CloseProject(project)` (True, 0.26 s), then `LoadProject("<test-project>")` (4.3 s). The timeline and its stamp were there. The project server keeps the write. Even so, call `ProjectManager.SaveProject()` after a write.
- **A project the script loads itself takes writes too.** On a project opened with `LoadProject`, `AddMarker` returned True and read back exactly. `ProjectManager.SaveProject()` returned True, and the stamp survived another close and load.
- **After `CloseProject`, Resolve opens "Untitled Project".** `GetCurrentProject()` is never `None` after a close.
- **`CreateEmptyTimeline` sets a start frame of 86400 (01:00:00:00), but frame id 0 is still the first frame,** as in 21.1.

### Question 2: a project open on another Mac

- **Loading a project that another Mac has open blocks the script.** On the 175 Mac, `LoadProject` of a project the 180 Mac had open put a modal "project in use, open read-only?" prompt on screen. The scripting call did not return until the script was killed. Resolve was left on "Untitled Project" with no current page (`GetCurrentPage()` `None`) until the owner cancelled the prompt.
- **In a read-only session, writes look like they work but go nowhere.** The 180 Mac held `<test-project>` read-only while the 175 Mac had it open:
  - `AddMarker` and `CreateEmptyTimeline` returned True, but the changes showed only in that session. The 175 Mac never saw them.
  - `ProjectManager.SaveProject()` did not return.
  - `DeleteMarkerAtFrame` and `DeleteMarkerByCustomData` returned `None` and changed nothing.
  - `GetCurrentDatabase()` returned `None`.
- **In a read-only session, `GetMarkerCustomData(0)` returned `None`** while `GetMarkers()[0]["customData"]` and `GetMarkerByCustomData(stamp)` still returned the stamp. A reader that relies only on `GetMarkerCustomData` would report a stamped timeline as unstamped.
- **An unsaved read-only change can travel in a copy.** A probe marker that existed only in the read-only session came along when the owner copied that open project. It was removed from the copy afterwards.

### Question 3: restore and copies

- **Timeline restore.** `Timeline.Export(path, resolve.EXPORT_DRT)` (True, 16 KB), then `MediaPool.ImportTimelineFromFile(path, {"timelineName": ..., "importSourceClips": False})`. The imported timeline kept its stamp and got a new unique id, so the project then held a duplicate stamp. Resolve ignored `timelineName` and named the timeline after the file.
- **Project restore.** `ProjectManager.ExportProject("<test-project>", path, False)` (True, 41 KB `.drp`), then `ImportProject(path, "<temporary name>")` (True). In the restored project all 6 timelines kept their stamps and all 6 unique ids changed. The temporary project was closed and deleted with `DeleteProject` (True).
- **Copies between databases.** The owner copied `<test-project>` from the network project server to a local disk database on the 180 Mac, then back to the network server, twice. Every copy kept `t6t_TEST579B` on Timeline 1, and every copy has a new project unique id and a new timeline unique id. Three network projects now carry the same stamp. **The stamp alone does not say which project copy a reading came from.** A reading needs the Mac, the database and the project unique id as well (#381's design).

### Question 4: a write while an editor uses Resolve

Under spec #856 the agent runs in the editor's own Resolve session, so this is answered by the agent's Pause and `ready()` check (#860). Two facts from these tests:
- loading any project closes the one the editor has open;
- loading a project that is open elsewhere raises a modal prompt on the editor's screen.

### Idempotency

The T6 stamp rule (`src/t6/integrations/resolve/timelines.py`) was applied twice to test timelines, with these results:
- **The same stamp** reported "already" on both runs and changed nothing.
- **A different stamp** was refused.
- **Duplicates** were re-stamped through `UpdateMarkerCustomData` on the first run, and the second run found none.
- **Deleting the test timelines** (`MediaPool.DeleteTimelines`) removed 5 on the first run and none on the second.

### Rules for the agent's Resolve writes (#860, #863)

1. **Never call `LoadProject` on a project that may be open on another Mac.** It raises a modal prompt on that screen, and the call never returns. Stamp only the project that is already open, or check first that no other client holds it.
2. **Run every scripting call under a time limit.** On timeout, fail the job with a reason such as `resolve_blocked`, and do not retry silently.
3. **Detect a read-only session before writing.** In one, writes return True but are never saved, and deletes return `None`. A write in a read-only session is a failed job, not a success.
4. **Read a stamp both ways.** Read `GetMarkers()[0]["customData"]` as well as `GetMarkerCustomData(0)`. A `None` from one of them is never `no_stamp`.
5. **Save after writing.** Call `ProjectManager.SaveProject()` after a write. Close the project only when the agent opened it, and expect "Untitled Project" afterwards.
6. **Identify timelines by the stamp, never by Resolve's unique id.** Duplicates, imports, restores and copies all change the unique id and keep the stamp. Because the same stamp can sit in several projects and databases, a reading also records the Mac, the database and the project unique id.

Left behind:
- the stamp `t6t_TEST579B` on Timeline 1 of `<test-project>` and of the owner's two copies of it on the network server (`<test-project> copy`, `<test-project> (Copy)`);
- the temporary CPython folder on the 180 Mac, which is removed when testing ends.

None of these stamps are in the T6 `timelines` ledger. On 2026-12-03 that ledger held one row, a #266 test link.

