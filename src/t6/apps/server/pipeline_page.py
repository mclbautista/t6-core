"""The staff pipeline page (#925), served by `t6.apps.server.panel`. View only: it holds no data and no rules.

It asks `/panel/pipeline/open`, which runs the `crm pipeline` read as the signed-in Person, and shows the three sections.
"""
from __future__ import annotations

PIPELINE_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>T6 pipeline</title>
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<style>
body{font:15px/1.4 -apple-system,system-ui,sans-serif;margin:0;padding:16px;background:var(--tg-theme-bg-color,#fff);color:var(--tg-theme-text-color,#000)}
h2{font-size:16px;margin:24px 0 8px}
table{width:100%;border-collapse:collapse}
td,th{text-align:left;vertical-align:top;padding:4px 8px 4px 0;border-bottom:1px solid var(--tg-theme-secondary-bg-color,#eee);overflow-wrap:anywhere}
tr.cold td{font-weight:600}
#note{color:var(--tg-theme-hint-color,#777)}
</style></head>
<body><p id="note">Opening...</p>
<label>Lead Owner <select id="owner"><option value="">All</option></select></label>
<h2>Open Leads</h2><table id="leads"></table>
<h2>Due</h2><table id="due"></table>
<h2>Log rows that need fixing</h2><table id="to_fix"></table>
<script>
const tg = window.Telegram && window.Telegram.WebApp;
const $ = id => document.getElementById(id);
function note(text) { $("note").textContent = text; }
function table(id, heads, rows) {
  const target = $(id);
  target.textContent = "";
  const add = (cells, tag) => {
    const tr = target.insertRow();
    for (const value of cells) {
      const cell = document.createElement(tag);
      if (typeof value === "string" && /^https?:\\/\\//.test(value)) {
        const link = document.createElement("a");
        link.href = value; link.textContent = "link"; link.target = "_blank"; link.rel = "noopener noreferrer";
        cell.appendChild(link);
      } else cell.textContent = value === null || value === undefined ? "" : value;
      tr.appendChild(cell);
    }
    return tr;
  };
  if (!rows.length) { add(["Nothing."], "td"); return []; }
  add(heads, "th");
  return rows.map(cells => add(cells, "td"));
}
function show(data) {
  const picked = $("owner").value;
  $("owner").length = 1;
  for (const name of data.lead_owners) $("owner").add(new Option(name, name));
  $("owner").value = picked;
  table("leads", ["Project", "Stage", "Lead Owner", "Last contact", "Days"],
    data.leads.map(l => [l.name, l.stage, l.lead_owners.join(", "), l.last_contact, l.days_since_contact]))
    .forEach((tr, i) => { if (data.leads[i].cold) tr.className = "cold"; });
  table("due", ["Due", "Project", "Kind", "Note", "Link", "By"],
    data.due.map(d => [d.remind_on, d.project, d.kind, d.note, d.link, d.by]));
  table("to_fix", ["Sheet row", "Date", "Project", "Kind", "Note", "Why"],
    data.to_fix.map(r => [r.row, r.date, r.project, r.kind, r.note, r.reason]));
}
async function load() {
  note("Loading...");
  try {
    const res = await fetch("/panel/pipeline/open", {method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({init_data: tg.initData, lead_owner: $("owner").value || null})});
    const body = await res.json().catch(() => ({}));
    if (!res.ok) { note(body.message || "Could not open this page. Close it and open it again."); return; }
    note("");
    show(body);
  } catch (e) { note("No connection. Close and open the page again."); }
}
$("owner").onchange = load;
if (!tg || !tg.initData) note("Open this from Sixto in Telegram.");
else { tg.ready(); tg.expand(); load(); }
</script></body></html>
"""
