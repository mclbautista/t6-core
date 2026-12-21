"""`ScheduleBrowser` over the Aside CLI: one self-contained `aside repl` call per driver operation.

No state lives between calls except the browser itself (its tabs, the grid's scroll position and an open
picker). Each call finds the Instagantt tab again, attaches to it and runs one step in the page, then prints
one `RESULT {json}` line. The driver never opens a tab, never logs in and never reads cookies, tokens or
request headers. The read steps (`_PAGE_STEP`, `_PICKER_READ_STEP`) only read the DOM and set the grid's
scroll position. The write step (`_WRITE_STEP`, #822) is a separate constant: it can only choose a Start or
a Due on one task's row, by task ID, with the date passed as data. The create step (`_CREATE_STEP`, #823) is another:
it can only type one title into the create control. There is no run-any-JS method.

The READ selectors (`SELECTORS`, `_PAGE_STEP`) were verified on the live QA project on 2026-12-01 (see the
"LIVE verified" section of `_notes/t6-core-696/qa-project-dom.md`). The write constants (`PICKER`,
`_WRITE_STEP`, `_CREATE_STEP`) are marked where they are still unverified. A fact the page does not show
comes back as None and the read logic fails closed.

The signed-in account is NOT shown anywhere in the Instagantt DOM (no email, name or initials outside the
profile and workbook modals), so the driver has no account: identity is the configured Aside profile, and the
workbook and the project ID are checked on the page. `wrong_account` is never produced by this driver.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from functools import partial
from typing import Any, Final

from t6.integrations.instagantt.browser import BrowserUnavailable, PageState, PickerState, RawRow, SyncState, WriteNotPossible
from t6.integrations.instagantt.live_read import parse_grid_date

HOST: Final = "app.instagantt.com"
TIMEOUT_SECONDS: Final = 130  # `aside repl` itself stops a call at 120 s
RESULT_PREFIX: Final = "RESULT "

SELECTORS: Final = {  # [verified live 2026-12-01] unless marked
    # Task rows only: the left task list. `li[data-id]` alone also matches the sidebar's project items and the
    # chart's bar rows (150 elements for 69 tasks). Section rows (`priority_heading`) and the "Add task" /
    # "Add section" rows (`new-task-handler`) carry a data-id too and are not tasks.
    "row": "ul.tasks-list > li[data-id]:not(.priority_heading):not(.new-task-handler)",
    "section": "ul.tasks-list > li.priority_heading[data-id]",
    "cell": '[data-attribute="{name}"]',
    "title": '[data-attribute="name"] .inner-text',
    "number": ".index",
    "predecessors": '[data-attribute="dependent_of"]',
    "scroller": "div.tasks-container",
    "workbook": ".ig-workbook-picker .ig-workbook-title",
    "project_item": "ul.projects-list li.project-item.selected[data-id][data-type=project]",
    "project_header": ".project_list > [data-id]",
    "sync_row": "#toolbar .toolbar-row.not-collapsible",
    "modal_open": ".modal.in",
    "create": '[class*="create-task" i], [data-attribute="create"]',  # [re-verify live #823] the "Create task..." control
    "create_input": 'input, textarea, [contenteditable="true"]',
}

PICKER: Final = {  # [verified live 2026-12-01 by opening and cancelling a picker on QA Unlinked Task]
    # react-datepicker, rendered in a popper under <body>, not inside the task row. Both the Start and the Due
    # picker are labelled "Choose Date": the owner row and the endpoint come from the cell that is being edited
    # (`.cell.editing` inside the task list, its `data-attribute` is `start` or `due`).
    "dialog": '.react-datepicker[role="dialog"]',
    "editing": "ul.tasks-list .cell.editing[data-attribute]",
    "title": ".react-datepicker__current-month",  # "December 2026"
    "prev": ".react-datepicker__navigation--previous",
    "next": ".react-datepicker__navigation--next",
    "day": ".react-datepicker__day",  # aria-label "Choose Monday, December 7th, 2026", text is the day number
    "day_outside": ".react-datepicker__day--outside-month, .react-datepicker__day--disabled",
}

# Runs inside the page. `op` picks the one read-only step. Never clicks, never types. It only sets the grid's
# scroll position. [verified live 2026-12-01]
_PAGE_STEP: Final = r"""
async ([op, CFG]) => {
  const S = CFG.selectors;
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const text = (el) => (el === null || el === undefined ? null : (el.textContent || "").trim());
  const rowEls = () => [...document.querySelectorAll(S.row)];
  const scroller = () => {
    const known = document.querySelector(S.scroller);
    if (known) return known;
    let el = (rowEls()[0] || {}).parentElement;
    while (el && el !== document.body) {
      const o = getComputedStyle(el).overflowY;
      if ((o === "auto" || o === "scroll") && el.scrollHeight > el.clientHeight) return el;
      el = el.parentElement;
    }
    return document.scrollingElement;
  };
  const indentOf = (r) => { const m = r.className.match(/(?:^|\s)indent-(\d+)(?:\s|$)/); return m ? parseInt(m[1], 10) : 0; };
  const numberOf = (r) => { const n = text(r.querySelector(S.number)); return n && /^\d+$/.test(n) ? parseInt(n, 10) : null; };
  if (op === "state") {
    const a = document.activeElement;
    // The grid's own numbering counts section rows, which show no number. Sweep the grid once (scroll only),
    // then: tasks expected = highest row number seen - section rows seen.
    const s = scroller();
    s.scrollTop = 0;
    await sleep(200);
    let maxNumber = 0;
    const sections = new Set();
    for (let i = 0; i < 200; i++) {
      for (const r of rowEls()) { const n = numberOf(r); if (n !== null && n > maxNumber) maxNumber = n; }
      for (const el of document.querySelectorAll(S.section)) sections.add(el.getAttribute("data-id"));
      const before = s.scrollTop;
      if (before + s.clientHeight >= s.scrollHeight - 1) break;
      s.scrollTop = before + Math.floor(s.clientHeight * 0.6);
      await sleep(150);
    }
    s.scrollTop = 0;
    await sleep(200);
    const items = [...document.querySelectorAll(S.project_item)];
    const headers = [...document.querySelectorAll(S.project_header)];
    const fromList = items.length === 1 ? items[0].getAttribute("data-id") : null;
    const fromHeader = headers.length === 1 ? headers[0].getAttribute("data-id") : null;
    const wb = document.querySelector(S.workbook);
    const hasGrid = !!document.querySelector("ul.tasks-list");
    return {
      authenticated: !location.pathname.startsWith("/login") && !document.querySelector("input[type=password]") && hasGrid,
      workbook: text(wb),
      // two page sources must agree: the selected sidebar project and the project header
      project_id: fromList !== null && (fromHeader === null || fromHeader === fromList) ? fromList : null,
      view: hasGrid && document.querySelector(".bars-container") ? "gantt" : "unknown",
      editor_open: !!document.querySelector(S.modal_open) || (!!a && (a.tagName === "INPUT" || a.tagName === "TEXTAREA" || a.isContentEditable)),
      rows_expected: maxNumber > 0 ? maxNumber - sections.size : null,
    };
  }
  if (op === "end") {
    const s = scroller();
    return { at_end: s.scrollTop + s.clientHeight >= s.scrollHeight - 1 };
  }
  if (op === "top") { scroller().scrollTop = 0; return {}; }
  if (op === "next") {
    const s = scroller(), before = s.scrollTop;
    s.scrollTop = before + Math.floor(s.clientHeight * 0.6);
    return { moved: s.scrollTop > before };
  }
  if (op === "rows") {
    // Every row of the left list, in order, so a subtask finds its parent: the nearest earlier task row with
    // a lower indent. A parent outside the rendered window is reported as "?unresolved" (never a task ID).
    const all = [...document.querySelectorAll("ul.tasks-list > li[data-id]")];
    const parentOf = (r) => {
      const level = indentOf(r);
      if (level === 0) return null;
      for (let i = all.indexOf(r) - 1; i >= 0; i--) {
        const c = all[i];
        if (c.classList.contains("new-task-handler")) continue;
        if (c.classList.contains("priority_heading")) break;
        if (indentOf(c) < level) return c.getAttribute("data-id");
      }
      return "?unresolved";
    };
    return {
      rows: rowEls().map((r) => {
        const cell = (n) => r.querySelector(S.cell.replace("{name}", n));
        const pre = text(r.querySelector(S.predecessors));
        return {
          task_id: r.getAttribute("data-id"),
          title: text(r.querySelector(S.title)),
          start_text: text(cell("start")),
          due_text: text(cell("due")),
          row_number: numberOf(r),
          parent_id: parentOf(r),
          // "8" or "8,9": the number is the predecessor's row number; split first so a lag digit is never one
          predecessor_rows: pre ? pre.split(/[,;:\s]+/).map((t) => parseInt(t, 10)).filter((n) => Number.isInteger(n)) : [],
        };
      }),
    };
  }
  return { error: "unknown_op" };
}
"""


# Read-only: the open picker [re-verify live #822: a guess] and the sync label [verified live, In Sync state only].
_PICKER_READ_STEP: Final = r"""
([op, CFG]) => {
  const S = CFG.selectors, P = CFG.picker;
  const text = (el) => (el === null || el === undefined ? null : (el.textContent || "").trim());
  if (op === "picker") {
    const dlg = document.querySelector(P.dialog);
    if (!dlg) return { open: false };
    const cellEl = document.querySelector(P.editing);
    const owner = cellEl ? cellEl.closest(S.row) : null;
    const attr = cellEl ? cellEl.getAttribute("data-attribute") : null;
    const cell = (n) => (owner ? text(owner.querySelector(S.cell.replace("{name}", n))) : null);
    return { open: true, task_id: owner ? owner.getAttribute("data-id") : null, field: attr === "start" || attr === "due" ? attr : null, start_text: cell("start"), due_text: cell("due") };
  }
  if (op === "sync") {
    // [verified live 2026-12-01: only the In Sync state] `#toolbar .toolbar-row.inSync` holds the cloud-check icon and the
    // legend "In Sync". Any other sync row state is unobserved: it counts as "syncing" (never as in sync).
    const row = document.querySelector(S.sync_row);
    if (!row) return { state: null };
    const label = (text(row.querySelector(".legend")) || "").toLowerCase();
    if (row.classList.contains("inSync") && label === "in sync") return { state: "in_sync" };
    if (/error|fail|offline/.test(label)) return { state: "error" };
    return { state: "syncing" };
  }
  return { error: "unknown_op" };
}
"""

# The ONLY step that changes the page. Chooses a date on one task's row; both values arrive as data in CFG.
# Never touches the name or checkbox area, the detail panel, a menu or any other control. The picker's DOM is verified
# live (react-datepicker); that selecting a Start opens a Due picker on the same row is NOT yet verified. [re-verify #822]
_WRITE_STEP: Final = r"""
async ([op, CFG]) => {
  const S = CFG.selectors, P = CFG.picker;
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const text = (el) => (el === null || el === undefined ? null : (el.textContent || "").trim());
  const MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"];
  const waitFor = async (fn) => { for (let i = 0; i < 20; i++) { const v = fn(); if (v) return v; await sleep(100); } return null; };
  const rowFor = (id) => [...document.querySelectorAll(S.row)].find((r) => r.getAttribute("data-id") === id) || null;
  // the endpoint being edited: the task row and the cell's data-attribute (the popper itself names neither)
  const editing = () => {
    const cellEl = document.querySelector(P.editing);
    const row = cellEl ? cellEl.closest(S.row) : null;
    return row ? { id: row.getAttribute("data-id"), field: cellEl.getAttribute("data-attribute") } : null;
  };
  const pick = async (dlg, iso) => {
    const [y, m, d] = iso.split("-").map(Number);
    let aligned = false;
    for (let i = 0; i < 60 && !aligned; i++) {
      const mm = (text(dlg.querySelector(P.title)) || "").toLowerCase().match(/([a-z]{3})[a-z]*\.?\s+(\d{4})/);
      const mi = mm ? MONTHS.indexOf(mm[1]) : -1;
      if (mi < 0) return "picker_title_unreadable";
      const delta = y * 12 + (m - 1) - (parseInt(mm[2], 10) * 12 + mi);
      if (delta === 0) { aligned = true; break; }
      const btn = dlg.querySelector(delta > 0 ? P.next : P.prev);
      if (!btn) return "picker_nav_missing";
      btn.click();
      await sleep(120);
    }
    if (!aligned) return "picker_month_not_reached";
    const hits = [...dlg.querySelectorAll(P.day)].filter((el) => text(el) === String(d) && !el.matches(P.day_outside));
    const days = hits.filter((el) => !hits.some((o) => o !== el && o.contains(el)));  // a cell and its button are one day
    if (days.length !== 1) return "picker_day_not_unique";
    days[0].click();
    return null;
  };
  // the page must be the configured project: the selected project in the sidebar (the URL is only /r/)
  const items = [...document.querySelectorAll(S.project_item)];
  if (items.length !== 1 || items[0].getAttribute("data-id") !== CFG.projectId) return { refused: "wrong_project" };
  if (op === "choose_start") {
    if (document.querySelector(P.dialog)) return { refused: "picker_already_open" };
    const row = rowFor(CFG.taskId);
    const cell = row && row.querySelector(S.cell.replace("{name}", "start"));
    if (!cell) return { refused: "start_cell_not_found" };
    cell.click();
    const dlg = await waitFor(() => document.querySelector(P.dialog));
    if (!dlg) return { refused: "picker_did_not_open" };
    const who = editing();
    if (!who || who.id !== CFG.taskId || who.field !== "start") return { refused: "picker_on_other_row" };
    const why = await pick(dlg, CFG.value);
    return why ? { refused: why } : {};
  }
  if (op === "confirm_due") {
    const dlg = await waitFor(() => document.querySelector(P.dialog));
    if (!dlg) return { refused: "due_picker_not_open" };
    const who = editing();
    if (!who || who.id !== CFG.taskId || who.field !== "due") return { refused: "picker_on_other_row" };
    const why = await pick(dlg, CFG.value);
    return why ? { refused: why } : {};
  }
  return { error: "unknown_op" };
}
"""

# The ONLY step that creates a task (#823). Types a title into the "Create task..." control at the end of the project and
# returns the new row's ID. Title, project and operation ID arrive as data in CFG. It marks the operation as submitted in
# this page session BEFORE it acts, so a second call for the same operation is refused even after a throw. It sets no
# dates: `AsideBrowser.create_task` does that with the same picker steps as an edit. [re-verify live #823] all of it.
_CREATE_STEP: Final = r"""
async ([CFG]) => {
  const S = CFG.selectors;
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const text = (el) => (el === null || el === undefined ? null : (el.textContent || "").trim());
  const waitFor = async (fn) => { for (let i = 0; i < 30; i++) { const v = fn(); if (v) return v; await sleep(100); } return null; };
  const items = [...document.querySelectorAll(S.project_item)];
  if (items.length !== 1 || items[0].getAttribute("data-id") !== CFG.projectId) return { refused: "wrong_project" };
  const done = (window.__t6SubmittedOps = window.__t6SubmittedOps || {});
  if (done[CFG.operationId]) return { refused: "operation_already_submitted" };
  const rows = () => [...document.querySelectorAll(S.row)];
  const known = new Set(rows().map((r) => r.getAttribute("data-id")));
  const control = document.querySelector(S.create);
  if (!control) return { refused: "create_control_not_found" };
  done[CFG.operationId] = true;
  control.click();
  const input = await waitFor(() => {
    const a = document.activeElement;
    return a && a.matches(S.create_input) ? a : null;
  });
  if (!input) return { refused: "create_input_not_found" };
  const setter = Object.getOwnPropertyDescriptor(Object.getPrototypeOf(input), "value");
  if (!setter || !setter.set) return { refused: "create_input_not_settable" };
  setter.set.call(input, CFG.title);
  input.dispatchEvent(new Event("input", { bubbles: true }));
  for (const type of ["keydown", "keyup"]) {
    input.dispatchEvent(new KeyboardEvent(type, { key: "Enter", code: "Enter", keyCode: 13, bubbles: true }));
  }
  const fresh = await waitFor(() =>
    rows().find((r) => !known.has(r.getAttribute("data-id")) && text(r.querySelector(S.title)) === CFG.title) || null
  );
  return fresh ? { task_id: fresh.getAttribute("data-id") } : { refused: "new_row_not_found" };
}
"""

_TAB_PRELUDE: Final = """
  const tabsList = await listBrowserTabs();
  const onHost = tabsList.filter((t) => {{ try {{ return new URL(t.url).host === {host}; }} catch (e) {{ return false; }} }});
  const pick = onHost.find((t) => t.url.includes({project})) || onHost.find((t) => t.active) || onHost[0];
  if (!pick) return {{ error: "no_instagantt_tab" }};
  await attachBrowserTab(pick.targetId);
"""


def _repl(project_id: str, body: str) -> str:
    prelude = _TAB_PRELUDE.format(host=json.dumps(HOST), project=json.dumps(project_id))
    return f"""
const result = await (async () => {{{prelude}
  {body}
}})();
console.log({json.dumps(RESULT_PREFIX)} + JSON.stringify(result));
"""


def _repl_code(op: str, project_id: str) -> str:
    cfg = {"selectors": SELECTORS}
    return _repl(
        project_id,
        f"""const out = await page.evaluate({_PAGE_STEP}, [{json.dumps(op)}, {json.dumps(cfg)}]);
  if ({json.dumps(op)} === "next") await sleep(400);
  return out;""",
    )


def _picker_read_code(op: str, project_id: str) -> str:
    cfg = {"selectors": SELECTORS, "picker": PICKER}
    return _repl(project_id, f"return await page.evaluate({_PICKER_READ_STEP}, [{json.dumps(op)}, {json.dumps(cfg)}]);")


def _write_code(op: str, project_id: str, task_id: str, value: str) -> str:
    """The write step for one task. `task_id` and `value` go in as JSON data, never spliced into JavaScript."""
    cfg = {"selectors": SELECTORS, "picker": PICKER, "projectId": project_id, "taskId": task_id, "value": value}
    return _repl(project_id, f"return await page.evaluate({_WRITE_STEP}, [{json.dumps(op)}, {json.dumps(cfg)}]);")


def _create_code(project_id: str, operation_id: str, title: str) -> str:
    """The create step. The operation ID and title go in as JSON data, never spliced into JavaScript."""
    cfg = {"selectors": SELECTORS, "projectId": project_id, "operationId": operation_id, "title": title}
    return _repl(project_id, f"return await page.evaluate({_CREATE_STEP}, [{json.dumps(cfg)}]);")


def aside_argv(code: str, profile: str | None) -> list[str]:
    """The `aside repl` command line. With a profile, every call carries `--profile <id>`."""
    return ["aside", "repl", *(["--profile", profile] if profile else []), code]


# Runs after `page.reload()`: waits (up to 30 s) until the page shows the workbook, exactly one selected project and the
# task rows with their date cells. [verified live 2026-12-01: for several seconds after a reload these are missing]
_WAIT_LOADED: Final = r"""
async (S) => {
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const ready = () => {
    const wb = document.querySelector(S.workbook);
    const rows = [...document.querySelectorAll(S.row)];
    return !!wb && (wb.textContent || "").trim() !== "" && document.querySelectorAll(S.project_item).length === 1 &&
      rows.length > 0 && rows.every((r) => r.querySelector('[data-attribute="start"]') && r.querySelector('[data-attribute="due"]'));
  };
  for (let i = 0; i < 150; i++) { if (ready()) { await sleep(500); return ready() ? {} : { refused: "reload_not_settled" }; } await sleep(200); }
  return { refused: "reload_not_settled" };
}
"""


def _reload_code(project_id: str) -> str:
    """Reload the page, then wait for it to show the workbook, the selected project and the rows (waitUntilLoaded)."""
    return _repl(project_id, f"await page.reload(); /* waitUntilLoaded */ return await page.evaluate({_WAIT_LOADED}, {json.dumps(SELECTORS)});")


def run_aside(code: str, profile: str | None = None) -> str:
    """Run one `aside repl` call and return its stdout. Any failure to reach the browser is `BrowserUnavailable`."""
    try:
        done = subprocess.run(aside_argv(code, profile), capture_output=True, text=True, timeout=TIMEOUT_SECONDS, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise BrowserUnavailable(f"aside repl did not run: {type(exc).__name__}") from exc
    if done.returncode != 0 or "not connected" in done.stderr:
        first = (done.stderr or done.stdout).strip().splitlines()[:1]
        raise BrowserUnavailable(f"aside repl failed (exit {done.returncode}): {first[0][:200] if first else 'no output'}")
    return done.stdout


class AsideBrowser:
    """Driver for the Instagantt tab in Aside Browser. `project_id` only helps pick the tab to attach.

    `profile` is the Aside browser profile that holds the signed-in session (`aside repl --profile <id>`); it goes
    on every call and is the driver's only notion of identity (see the module docstring).
    """

    def __init__(
        self,
        project_id: str,
        *,
        profile: str | None = None,
        run: Callable[[str], str] | None = None,
    ) -> None:
        self._project_id = project_id
        self._run = run if run is not None else partial(run_aside, profile=profile)
        # The task whose Start we chose as a draft: (task ID, saved start, saved due, chosen start). While its Due
        # picker is open the editing Due cell shows the page's own selection (see picker_state), not the saved Due.
        self._draft: tuple[str, str | None, str | None, str] | None = None

    def page_state(self) -> PageState:
        r = self._step("state")
        return PageState(
            authenticated=bool(r["authenticated"]),
            workbook=r["workbook"],
            project_id=r["project_id"],
            view=r["view"],
            editor_open=bool(r["editor_open"]),
            rows_expected=r["rows_expected"],
        )

    def scroll_to_top(self) -> None:
        self._step("top")

    def scroll_next(self) -> bool:
        return bool(self._step("next")["moved"])

    def read_rows(self) -> list[RawRow]:
        return [
            RawRow(
                task_id=r["task_id"],
                title=r["title"],
                start_text=r["start_text"],
                due_text=r["due_text"],
                row_number=r["row_number"],
                parent_id=r["parent_id"],
                predecessor_rows=tuple(r["predecessor_rows"]),
            )
            for r in self._step("rows")["rows"]
        ]

    def at_end(self) -> bool:
        return bool(self._step("end")["at_end"])

    def settle(self) -> None:
        self._run("await sleep(300);")

    # --- writes (#822). Selectors and the picker's DOM are unverified: a step that cannot find its control refuses. ---

    def choose_start(self, task_id: str, start: str) -> None:
        self._draft = None
        row = self._reveal(task_id)
        saved = (self._iso_or_none(row.start_text), self._iso_or_none(row.due_text))
        self._write("choose_start", task_id, start)
        self._draft = (task_id, saved[0], saved[1], start)

    def confirm_due(self, task_id: str, due: str) -> None:
        self._write("confirm_due", task_id, due)
        self._draft = None

    def picker_state(self) -> PickerState:
        r = self._run_json(_picker_read_code("picker", self._project_id))
        if not r.get("open"):
            return PickerState(open=False)
        field = r.get("field") if r.get("field") in ("start", "due") else None
        task_id = r.get("task_id")
        start, due = self._iso_or_none(r.get("start_text")), self._iso_or_none(r.get("due_text"))
        draft = self._draft
        if draft is not None and task_id == draft[0] and field == "due" and due in (draft[2], draft[3]):
            # Live: the Start cell keeps the SAVED Start, but the editing Due cell shows the picker's selection, which
            # the page moves to our draft Start when the saved Due would fall before it. The saved Due is the cached one.
            due = draft[2]
        return PickerState(open=True, task_id=task_id, field=field, committed_start=start, committed_due=due)

    def cancel_picker(self) -> None:
        self._draft = None
        self._run_json(_repl(self._project_id, 'await page.keyboard.press("Escape"); await sleep(200); return {};'))

    def sync_state(self) -> SyncState | None:
        state = self._run_json(_picker_read_code("sync", self._project_id)).get("state")
        return state if state in ("in_sync", "syncing", "error") else None

    def reload(self) -> None:
        self._draft = None
        if self._run_json(_reload_code(self._project_id)).get("refused"):
            raise BrowserUnavailable("the page did not finish loading after a reload")

    def supports_placement(self, after_task_id: str | None) -> bool:
        return after_task_id is None  # a row after another task is not supported until the live page shows how

    def create_task(self, operation_id: str, title: str, start: str, due: str, after_task_id: str | None) -> None:
        """Create the task at the end of the project, then give it its dates with the edit picker steps.

        Only the end of the project is supported until the live page shows how a row is inserted after another
        (`WriteNotPossible`, nothing touched). The page step reports the new row's ID to this method only; it is
        not returned. If the dates cannot be set the task exists with the title alone: `WriteNotPossible` is raised
        and the worker's read-back reports that, it never retries."""
        if after_task_id is not None:
            raise WriteNotPossible("placement_after_task_not_supported")
        result = self._run_json(_create_code(self._project_id, operation_id, title))
        refused = result.get("refused")
        if refused:
            raise WriteNotPossible(str(refused))
        new_id = result.get("task_id")
        if not isinstance(new_id, str) or not new_id:
            raise WriteNotPossible("new_row_not_found")
        self.choose_start(new_id, start)  # an undated task may take both endpoints from this one selection
        picker = self.picker_state()
        if picker.open and picker.task_id == new_id and picker.field == "due":
            self.confirm_due(new_id, due)
        elif due != start:
            self.cancel_picker()
            self.choose_start(new_id, start)
            picker = self.picker_state()
            if not (picker.open and picker.task_id == new_id and picker.field == "due"):
                self.cancel_picker()
                raise WriteNotPossible("due_picker_not_open")
            self.confirm_due(new_id, due)

    def _reveal(self, task_id: str) -> RawRow:
        """Scroll the grid until this task's row is rendered, and return it. Reads only."""
        self.scroll_to_top()
        for _ in range(500):
            found = next((r for r in self.read_rows() if r.task_id == task_id), None)
            if found is not None:
                return found
            if not self.scroll_next():
                break
        raise WriteNotPossible("the task row is not in the grid")

    def _write(self, op: str, task_id: str, value: str) -> None:
        refused = self._run_json(_write_code(op, self._project_id, task_id, value)).get("refused")
        if refused:
            raise WriteNotPossible(str(refused))

    @staticmethod
    def _iso_or_none(text: Any) -> str | None:
        """The picker read only has the row's cell text. A date the reader cannot parse is unknown, never a guess."""
        try:
            return parse_grid_date(text) if isinstance(text, str) and text.strip() else None
        except ValueError:
            return None

    def _step(self, op: str) -> dict[str, Any]:
        return self._run_json(_repl_code(op, self._project_id))

    def _run_json(self, code: str) -> dict[str, Any]:
        out = self._run(code)
        line = next((ln for ln in reversed(out.splitlines()) if ln.startswith(RESULT_PREFIX)), None)
        if line is None:
            raise BrowserUnavailable("aside repl printed no result")
        try:
            result = json.loads(line[len(RESULT_PREFIX) :])
        except ValueError as exc:
            raise BrowserUnavailable("aside repl printed an unreadable result") from exc
        if not isinstance(result, dict):
            raise BrowserUnavailable("aside repl printed an unexpected result")
        if "error" in result:
            raise BrowserUnavailable(f"browser step failed: {result['error']}")
        return result
