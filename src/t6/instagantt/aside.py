"""`ScheduleBrowser` over the Aside CLI: one self-contained `aside repl` call per driver operation.

No state lives between calls except the browser itself (its tabs and the grid's scroll position). Each
call finds the Instagantt tab again, attaches to it and runs one read-only step in the page, then prints
one `RESULT {json}` line. The driver never opens a tab, never logs in and never clicks; it reads the DOM
and sets the grid's scroll position. It never reads cookies, tokens or request headers.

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

from t6.instagantt.browser import BrowserUnavailable, PageState, RawRow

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
    # [re-verify live #819] account and workbook stay None until the live probe finds where the page
    # shows them (see _notes/t6-core-696/qa-project-dom.md). None makes every read refuse (fail closed).
    "account": None,
    "workbook": None,
    "heading": "h1",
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


def _repl_code(op: str, project_id: str, rows_expected: int | None) -> str:
    cfg = {"selectors": SELECTORS, "rowsExpected": rows_expected}
    return f"""
const result = await (async () => {{
  const tabsList = await listBrowserTabs();
  const onHost = tabsList.filter((t) => {{ try {{ return new URL(t.url).host === {json.dumps(HOST)}; }} catch (e) {{ return false; }} }});
  const pick = onHost.find((t) => t.url.includes({json.dumps(project_id)})) || onHost.find((t) => t.active) || onHost[0];
  if (!pick) return {{ error: "no_instagantt_tab" }};
  await attachBrowserTab(pick.targetId);
  const out = await page.evaluate({_PAGE_STEP}, [{json.dumps(op)}, {json.dumps(cfg)}]);
  if ({json.dumps(op)} === "next") await sleep(400);
  return out;
}})();
console.log({json.dumps(RESULT_PREFIX)} + JSON.stringify(result));
"""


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

    def _step(self, op: str) -> dict[str, Any]:
        out = self._run(_repl_code(op, self._project_id, self._rows_expected))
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
