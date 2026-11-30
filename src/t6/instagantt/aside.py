"""`ScheduleBrowser` over the Aside CLI: one self-contained `aside repl` call per driver operation.

No state lives between calls except the browser itself (its tabs, the grid's scroll position and an open
picker). Each call finds the Instagantt tab again, attaches to it and runs one step in the page, then prints
one `RESULT {json}` line. The driver never opens a tab, never logs in and never reads cookies, tokens or
request headers. The read steps (`_PAGE_STEP`, `_PICKER_READ_STEP`) only read the DOM and set the grid's
scroll position. The write step (`_WRITE_STEP`, #822) is a separate constant: it can only choose a Start or
a Due on one task's row, by task ID, with the date passed as data. The create step (`_CREATE_STEP`, #823) is another:
it can only type one title into the create control. There is no run-any-JS method.

Every selector and DOM fact below is a best guess from the Instagantt skill notes and is NOT yet
verified on the live QA project (see `_notes/t6-core-696/qa-project-dom.md`). A guess that is wrong must
make the read refuse, not mislead it: an unknown account, workbook, project or row count comes back as
None and the read logic fails closed. Re-verify the `SELECTORS` and the account, workbook and row-count
sources on the QA project before trusting a live read.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from typing import Any, Final

from t6.instagantt.browser import BrowserUnavailable, PageState, PickerState, RawRow, SyncState, WriteNotPossible
from t6.instagantt.live_read import parse_grid_date

HOST: Final = "app.instagantt.com"
TIMEOUT_SECONDS: Final = 130  # `aside repl` itself stops a call at 120 s
RESULT_PREFIX: Final = "RESULT "

SELECTORS: Final = {  # [re-verify] all of them
    "row": "li[data-id]",
    "cell": '[data-attribute="{name}"]',
    "title": '[data-attribute="name"] [class*="title" i]',
    "number": '[data-attribute="number"]',
    "predecessors": '[data-attribute="dependencies"]',
    "parent_attr": "data-parent-id",
    "create": '[class*="create-task" i], [data-attribute="create"]',  # [re-verify live #823] the "Create task..." control
    "create_input": 'input, textarea, [contenteditable="true"]',
    # [re-verify live #819] account and workbook stay None until the live probe finds where the page
    # shows them (see _notes/t6-core-696/qa-project-dom.md). None makes every read refuse (fail closed).
    "account": None,
    "workbook": None,
    "heading": "h1",
}

PICKER: Final = {  # [re-verify live #822] the date picker's DOM is a guess; unknown parts make a write refuse
    "dialog": '[role="dialog"]',
    "title": '[class*="title" i], [class*="month" i], [class*="caption" i]',
    "prev": '[aria-label*="prev" i]',
    "next": '[aria-label*="next" i]',
    "day": 'button, [role="gridcell"], td',
    "day_outside": '[class*="outside" i], [class*="disabled" i], [aria-disabled="true"]',
}

# Runs inside the page. `op` picks the one read-only step. Never clicks, never types.
_PAGE_STEP: Final = r"""
([op, CFG]) => {
  const S = CFG.selectors;
  const text = (el) => (el === null || el === undefined ? null : (el.textContent || "").trim());
  const rowEls = () => [...document.querySelectorAll(S.row)];
  const scroller = () => {
    let el = (rowEls()[0] || {}).parentElement;
    while (el && el !== document.body) {
      const o = getComputedStyle(el).overflowY;
      if ((o === "auto" || o === "scroll") && el.scrollHeight > el.clientHeight) return el;
      el = el.parentElement;
    }
    return document.scrollingElement;
  };
  if (op === "state") {
    const a = document.activeElement;
    // [re-verify live #819] the project path segment shape is a guess
    const m = location.pathname.match(/^\/(?:p|project|projects)\/([A-Za-z0-9]{20})(?:\/|$)/);
    return {
      authenticated: !location.pathname.startsWith("/login") && !document.querySelector("input[type=password]"),
      account: S.account ? text(document.querySelector(S.account)) : null,
      workbook: S.workbook ? text(document.querySelector(S.workbook)) : null,
      project_id: m ? m[1] : null,
      view: "gantt",
      editor_open: !!a && (a.tagName === "INPUT" || a.tagName === "TEXTAREA" || a.isContentEditable),
      rows_expected: CFG.rowsExpected,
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
    return {
      rows: rowEls().map((r) => {
        const cell = (n) => r.querySelector(S.cell.replace("{name}", n));
        const num = text(r.querySelector(S.number));
        const pre = text(r.querySelector(S.predecessors));
        return {
          task_id: r.getAttribute("data-id"),
          title: text(r.querySelector(S.title)),
          start_text: text(cell("start")),
          due_text: text(cell("due")),
          row_number: num && /^\d+$/.test(num) ? parseInt(num, 10) : null,
          parent_id: r.getAttribute(S.parent_attr),
          predecessor_rows: pre ? (pre.match(/\d+/g) || []).map(Number) : [],
        };
      }),
    };
  }
  return { error: "unknown_op" };
}
"""


# Read-only: the open picker and the sync label. [re-verify live #822] both are guesses.
_PICKER_READ_STEP: Final = r"""
([op, CFG]) => {
  const S = CFG.selectors, P = CFG.picker;
  const text = (el) => (el === null || el === undefined ? null : (el.textContent || "").trim());
  if (op === "picker") {
    const dlg = document.querySelector(P.dialog);
    if (!dlg) return { open: false };
    const owner = (document.activeElement && document.activeElement.closest(S.row)) || dlg.closest(S.row);
    const label = ((dlg.getAttribute("aria-label") || "") + " " + (text(dlg.querySelector("h1,h2,h3,legend")) || "")).toLowerCase();
    const field = label.includes("due") ? "due" : label.includes("start") ? "start" : null;
    const cell = (n) => (owner ? text(owner.querySelector(S.cell.replace("{name}", n))) : null);
    return { open: true, task_id: owner ? owner.getAttribute("data-id") : null, field: field, start_text: cell("start"), due_text: cell("due") };
  }
  if (op === "sync") {
    for (const el of document.querySelectorAll("*")) {
      if (el.children.length) continue;
      const t = (el.textContent || "").trim().toLowerCase();
      if (t === "in sync") return { state: "in_sync" };
      if (t.startsWith("syncing")) return { state: "syncing" };
      if (t.includes("sync") && t.includes("error")) return { state: "error" };
    }
    return { state: null };
  }
  return { error: "unknown_op" };
}
"""

# The ONLY step that changes the page. Chooses a date on one task's row; both values arrive as data in CFG.
# Never touches the name or checkbox area, the detail panel, a menu or any other control.
_WRITE_STEP: Final = r"""
async ([op, CFG]) => {
  const S = CFG.selectors, P = CFG.picker;
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const text = (el) => (el === null || el === undefined ? null : (el.textContent || "").trim());
  const MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"];
  const waitFor = async (fn) => { for (let i = 0; i < 20; i++) { const v = fn(); if (v) return v; await sleep(100); } return null; };
  const rowFor = (id) => [...document.querySelectorAll(S.row)].find((r) => r.getAttribute("data-id") === id) || null;
  const ownerOf = (dlg) => {
    const el = (document.activeElement && document.activeElement.closest(S.row)) || dlg.closest(S.row);
    return el ? el.getAttribute("data-id") : null;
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
  // [re-verify live #822] same path shape as the read step; the page must be the configured project
  const m = location.pathname.match(/^\/(?:p|project|projects)\/([A-Za-z0-9]{20})(?:\/|$)/);
  if (!m || m[1] !== CFG.projectId) return { refused: "wrong_project" };
  if (op === "choose_start") {
    if (document.querySelector(P.dialog)) return { refused: "picker_already_open" };
    const row = rowFor(CFG.taskId);
    const cell = row && row.querySelector(S.cell.replace("{name}", "start"));
    if (!cell) return { refused: "start_cell_not_found" };
    cell.click();
    const dlg = await waitFor(() => document.querySelector(P.dialog));
    if (!dlg) return { refused: "picker_did_not_open" };
    if (ownerOf(dlg) !== CFG.taskId) return { refused: "picker_on_other_row" };
    const why = await pick(dlg, CFG.value);
    return why ? { refused: why } : {};
  }
  if (op === "confirm_due") {
    const dlg = await waitFor(() => document.querySelector(P.dialog));
    if (!dlg) return { refused: "due_picker_not_open" };
    if (ownerOf(dlg) !== CFG.taskId) return { refused: "picker_on_other_row" };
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
  const m = location.pathname.match(/^\/(?:p|project|projects)\/([A-Za-z0-9]{20})(?:\/|$)/);
  if (!m || m[1] !== CFG.projectId) return { refused: "wrong_project" };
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


def _repl_code(op: str, project_id: str, rows_expected: int | None) -> str:
    cfg = {"selectors": SELECTORS, "rowsExpected": rows_expected}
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


def run_aside(code: str) -> str:
    """Run one `aside repl` call and return its stdout. Any failure to reach the browser is `BrowserUnavailable`."""
    try:
        done = subprocess.run(["aside", "repl", code], capture_output=True, text=True, timeout=TIMEOUT_SECONDS, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise BrowserUnavailable(f"aside repl did not run: {type(exc).__name__}") from exc
    if done.returncode != 0 or "not connected" in done.stderr:
        first = (done.stderr or done.stdout).strip().splitlines()[:1]
        raise BrowserUnavailable(f"aside repl failed (exit {done.returncode}): {first[0][:200] if first else 'no output'}")
    return done.stdout


class AsideBrowser:
    """Read-only driver for the Instagantt tab in Aside Browser. `project_id` only picks the tab to attach."""

    def __init__(
        self,
        project_id: str,
        *,
        rows_expected: int | None = None,
        run: Callable[[str], str] = run_aside,
    ) -> None:
        self._project_id = project_id
        self._rows_expected = rows_expected  # stopgap until the page's own row count source is known
        self._run = run

    def page_state(self) -> PageState:
        r = self._step("state")
        return PageState(
            authenticated=bool(r["authenticated"]),
            account=r["account"],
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
        self._reveal(task_id)
        self._write("choose_start", task_id, start)

    def confirm_due(self, task_id: str, due: str) -> None:
        self._write("confirm_due", task_id, due)

    def picker_state(self) -> PickerState:
        r = self._run_json(_picker_read_code("picker", self._project_id))
        if not r.get("open"):
            return PickerState(open=False)
        field = r.get("field") if r.get("field") in ("start", "due") else None
        return PickerState(
            open=True,
            task_id=r.get("task_id"),
            field=field,
            committed_start=self._iso_or_none(r.get("start_text")),
            committed_due=self._iso_or_none(r.get("due_text")),
        )

    def cancel_picker(self) -> None:
        self._run_json(_repl(self._project_id, 'await page.keyboard.press("Escape"); await sleep(200); return {};'))

    def sync_state(self) -> SyncState | None:
        state = self._run_json(_picker_read_code("sync", self._project_id)).get("state")
        return state if state in ("in_sync", "syncing", "error") else None

    def reload(self) -> None:
        self._run_json(_repl(self._project_id, "await page.reload(); await sleep(1500); return {};"))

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
        if self._rows_expected is not None:
            self._rows_expected += 1  # the grid now holds one more row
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

    def _reveal(self, task_id: str) -> None:
        """Scroll the grid until this task's row is rendered. Reads only."""
        self.scroll_to_top()
        for _ in range(500):
            if any(r.task_id == task_id for r in self.read_rows()):
                return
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
        return self._run_json(_repl_code(op, self._project_id, self._rows_expected))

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
