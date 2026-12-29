# CRM Sheet Log (Apps Script)

`Code.gs` adds the `CRM` menu to the CRM Sheet (t6-core #925). It holds no rules: t6 reads the `Log` tab, records what can go in, and writes
the results back with its service account.

- **Sync** first records every new or changed row, then shows the current version of every row you have not edited and adds entries logged
  elsewhere. An edit of a row that is behind goes in when nobody else changed the same field, and the row then shows every field of the
  current version. Pressing it twice is harmless. Ticking `Done` on several reminders and pressing Sync finishes them together.
- A row that cannot go in stays as typed, with the reason in `Result`. If it was refused with "Changed since your last refresh: ..." and you
  press Sync again without changing it, it shows the current version and keeps your text in `Result`.
- You can keep working while t6 fills the tab. It finds a row that moved. If you typed in a row meanwhile, your text stays and `Result` says
  "This row changed while t6 was working": press the CRM button again. The one limit: Sync can still overwrite text typed in the last moment
  before it writes, because Google Sheets cannot check and write in one step.
- Use a new row for a new contact. If you clear a row and type another contact there before pressing a button, t6 takes it as an edit of the
  old one.
- Move, copy or sort whole rows only. The hidden columns must stay with their row, or entries can be logged twice or swap contents. To get
  a cleared row back, press Sync; do not type it again.
- Paste a copy below its original, and press Sync before you sort or move the two. Until then t6 takes the upper one as the original. If
  that is the copy, it goes on with the original's entry and history, and the original becomes a new entry. If a field the copy changes was also
  changed in Sixto meanwhile, or the original was cancelled, the copy is refused and the original is logged a second time.
- A row removed from the tab is not removed from t6, and Sync adds it back. Cancel an entry in Sixto.
- The columns `Entry ID`, `Revision` and `Row key` are hidden. Do not type in them.

## Setup on the Mac mini

Run as Cyril, under his Google account, in a normal terminal. Never in a Sixto container.

1. `npm install -g @google/clasp`. Turn on the Apps Script API at https://script.google.com/home/usersettings for the account that owns the
   CRM Sheet, then sign in with `clasp --user crm login`. The name keeps this login beside the default one, which the Concerns sheet uses.
2. Copy `Code.gs`, `appsscript.json` and `.claspignore` to a private folder outside any repo and go there.
3. The first time, make the script inside the Sheet: `clasp --user crm create-script --title "T6 CRM Sheet" --parentId SHEET_ID`. This can
   replace `appsscript.json` with a blank one, so copy it from this folder again. Then `clasp --user crm push`. If the Sheet already has the
   script, put its id in `.clasp.json` (see `.clasp.json.example`) instead of making a second one.
4. In the editor, Project Settings > Script Properties, add `WEBHOOK_URL` (the edge URL `/webhook/sheets/crm`) and `SUBMIT_SECRET`
   (the value of `T6_CRM_SHEET_SUBMIT_SECRET`). These stay in private config and Script Properties, never in this repo.
5. Reload the sheet, press `CRM > Sync` and accept the permissions, then press Sync again. This records the rows already in the tab.

Anyone who can edit the sheet can press the button, and the entry records who did. The signature is the same as the Concerns sheet's
(see `../concerns-sheet/README.md` for the hand check), with its own secret.

## Manual check

Do this on the real sheet after the core release and the edge route are live, with Cyril's yes.

1. Type a row and press Sync: `Result` shows "Imported". Press it again: "Unchanged", and no second entry.
2. Type a row with no Project: `Result` gives the reason and the row stays.
3. Log a contact in Sixto and press Sync: a new row appears.
4. Change the note of one entry in Sixto, type another note in its row and press Sync: the row stays, and `Result` names `Note`. Press Sync
   again: the row shows the note from Sixto, and `Result` keeps your text.
