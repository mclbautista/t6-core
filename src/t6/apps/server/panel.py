"""The lists panel (spec #739, #749): Sixto's Telegram Mini App, opened from an item link of a list copy.

Three paths on the public edge, all under `/panel` (netops #188 routes them):

- `GET /panel` the page. It holds no list data; it reads `Telegram.WebApp.initData` and calls the two paths below.
- `POST /panel/open` `{"init_data": "..."}` shows the item the link points to.
- `POST /panel/act` `{"init_data": "...", "action": "tick" | "untick", "request_id": "..."}` ticks or unticks it.

The staff pipeline page (#925) shares the sign-in: `GET /panel/pipeline` is the page, and `POST /panel/pipeline/open`
`{"init_data": "...", "lead_owner": "<name or null>"}` runs the `crm pipeline` read as that Person. It changes nothing.
The access list is the `pipeline` permission, checked on every call (403 without it).

Both calls check the `initData` signature with Telegram's Ed25519 public key (`t6.apps.server.init_data`, no bot token), refuse an
`auth_date` older than an hour, find the Person by Telegram user id and look the link token up. The token is Telegram's
`start_param`, so it is inside the signed data. A tick or untick is the `list tick` / `list untick` verb a reply would run,
under the tapper's Person, with no `chat` or `message` (so no 👍). The request body limit is `PANEL_BODY_BYTES`.

Refusals: 400 malformed, 401 bad signature or stale `auth_date`, 403 unknown Telegram user, 410 link expired, replaced or
unknown (`message` is the line to show), 409 the verb refused (closed list, dropped item), 503 not configured.
"""
from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import cast
from urllib.parse import urlsplit

from t6.apps.server.init_data import MAX_AGE_SECONDS, InitData, InitDataError, parse_public_key, verify_init_data
from t6.deliverables.lists.tokens import ListTokens, Target
from t6.deliverables.lists.lists import Lists
from t6.domain.events import JsonValue
from t6.verbs import Done
from t6.apps.server.app import PANEL_PATH, Request, Response
from t6.apps.server.pipeline_page import PIPELINE_PAGE
from t6.apps.server.verbs import VerbAPI

__all__ = ["PANEL_BODY_BYTES", "EXPIRED_MESSAGE", "Panel", "PanelConfig"]

PANEL_OPEN_PATH = PANEL_PATH + "/open"
PANEL_ACT_PATH = PANEL_PATH + "/act"
PIPELINE_PATH = PANEL_PATH + "/pipeline"
PIPELINE_OPEN_PATH = PIPELINE_PATH + "/open"
PANEL_BODY_BYTES = 8_000
"""initData is about 1 KB; the public listener lets these three paths carry no more than this (`t6.apps.server.http`)."""
EXPIRED_MESSAGE = "This link expired, reply /up to the list"

_REQUEST_ID = re.compile(r"[A-Za-z0-9_-]{8,64}")


@dataclass(frozen=True, slots=True)
class PanelConfig:
    public_key: bytes
    bot_id: int
    max_age_seconds: float = MAX_AGE_SECONDS

    @classmethod
    def from_env(cls, environ: Mapping[str, str]) -> PanelConfig | None:
        """`T6_TELEGRAM_BOT_ID` and `T6_TELEGRAM_MINIAPP_PUBLIC_KEY` together; neither set turns the panel off."""
        bot, key = (environ.get("T6_TELEGRAM_BOT_ID") or "").strip(), (environ.get("T6_TELEGRAM_MINIAPP_PUBLIC_KEY") or "").strip()
        if not bot and not key:
            return None
        if not bot or not key:
            raise ValueError("T6_TELEGRAM_BOT_ID and T6_TELEGRAM_MINIAPP_PUBLIC_KEY are needed together")
        if not bot.isdecimal():
            raise ValueError("T6_TELEGRAM_BOT_ID must be the bot's numeric id")
        return cls(parse_public_key(key), int(bot))


class Panel:
    def __init__(self, api: VerbAPI, config: PanelConfig | None, clock: Callable[[], float]) -> None:
        self.api, self.config, self.clock = api, config, clock
        self.registry = api.people.registry
        self.tokens = ListTokens(self.registry)
        self.lists = Lists(self.registry)

    def __call__(self, request: Request) -> Response:
        path = urlsplit(request.path).path
        page = {PANEL_PATH: PAGE, PIPELINE_PATH: PIPELINE_PAGE}.get(path)
        if page is not None:
            return Response(200, raw=page.encode(), content_type="text/html; charset=utf-8") if request.method == "GET" else Response(405)
        if path not in (PANEL_OPEN_PATH, PANEL_ACT_PATH, PIPELINE_OPEN_PATH):
            return Response(404)
        if request.method != "POST":
            return Response(405)
        if len(request.body) > PANEL_BODY_BYTES:
            return Response(413)
        if self.config is None:
            return Response(503, {"error": "panel not configured"})
        try:
            body = json.loads(request.body)
        except (ValueError, UnicodeDecodeError):
            return Response(400, {"error": "malformed"})
        if not isinstance(body, dict):
            return Response(400, {"error": "malformed"})
        who = self._who(body)
        if isinstance(who, Response):
            return who
        person, data = who
        if path == PIPELINE_OPEN_PATH:
            return self._pipeline(body, person)
        target = self.tokens.resolve(data.start_param or "") if data.start_param else None
        if target is None:
            return Response(410, {"error": "expired", "message": EXPIRED_MESSAGE})
        if target.kind == "lists":
            return self._wake(body, target, person) if path == PANEL_OPEN_PATH else Response(400, {"error": "unsupported link"})
        if target.kind != "item" or target.item_number is None:
            return Response(400, {"error": "unsupported link"})
        if path == PANEL_OPEN_PATH:
            return self._item(target)
        return self._act(body, target, person, data)

    def _who(self, body: dict[str, object]) -> tuple[str, InitData] | Response:
        assert self.config is not None
        try:
            data = verify_init_data(body.get("init_data"), public_key=self.config.public_key, bot_id=self.config.bot_id,
                                    now=self.clock(), max_age=self.config.max_age_seconds)
        except InitDataError as error:
            return Response(400 if error.reason == "malformed" else 401, {"error": error.reason})
        with self.registry._transaction() as db:
            person = db.execute("SELECT id FROM persons WHERE telegram_id = ? AND active = 1", (data.user_id,)).fetchone()
        if person is None:
            return Response(403, {"error": "unknown user", "message": "Sixto doesn't know you. Ask a coordinator to add you."})
        return str(person[0]), data

    def _pipeline(self, body: dict[str, object], person: str) -> Response:
        owner = body.get("lead_owner")
        if owner is not None and not isinstance(owner, str):
            return Response(400, {"error": "malformed"})
        answer = self.api._dispatch(self.api.routes["/v1/crm/pipeline"], {"lead_owner": owner}, person)
        if answer.status == 200 and answer.body.get("outcome") == "done":
            return Response(200, cast(Mapping[str, JsonValue], answer.body["result"]))
        if answer.body.get("rule") == "permission":
            return Response(403, {"error": "not allowed", "message": "You are not on the access list for this page."})
        return Response(409, {"error": "refused", "message": str(answer.body.get("reason") or "refused")})

    def _wake(self, body: dict[str, object], target: Target, person: str) -> Response:
        """A `/lists` line: opening it is the tap, so it wakes the list (the `/up` command) in the chat and topic the token holds,
        never one from Telegram. The page sends one `request_id` per opening, so a retried call wakes once."""
        request_id = body.get("request_id")
        key = None
        if isinstance(request_id, str) and _REQUEST_ID.fullmatch(request_id):
            key = "panel-wake:" + hashlib.sha256(f"{target.token}:{person}:{request_id}".encode()).hexdigest()[:32]
        outcome = self.lists.wake(target.list_id, target.chat_id, target.topic_id, person, idempotency_key=key)
        if not isinstance(outcome, Done):
            reason = getattr(outcome, "reason", None) or "refused"
            return Response(409, {"error": "refused", "message": str(reason)})
        view = self.lists.item(target.list_id, 1)
        return Response(200, {"title": f"{view['code']} · {view['name']}" if view else "List", "woke": True, "message": "Posted at the bottom of the chat."})

    def _item(self, target: Target) -> Response:
        assert target.item_number is not None
        item = self.lists.item(target.list_id, target.item_number)
        if item is None or item["dropped"]:
            return Response(410, {"error": "expired", "message": EXPIRED_MESSAGE})
        return Response(200, {"title": f"{item['code']} · {item['name']}", "number": item["number"], "text": item["text"],
                              "ticked": item["ticked"], "closed": item["closed"]})

    def _act(self, body: dict[str, object], target: Target, person: str, data: InitData) -> Response:
        assert target.item_number is not None
        action, request_id = body.get("action"), body.get("request_id")
        if action not in ("tick", "untick") or not isinstance(request_id, str) or not _REQUEST_ID.fullmatch(request_id):
            return Response(400, {"error": "malformed"})
        # One key per tap: the page sends the same request_id when it retries, so a retry changes nothing.
        key = "panel:" + hashlib.sha256(f"{target.token}:{person}:{action}:{request_id}".encode()).hexdigest()[:32]
        answer = self.api._dispatch(self.api.routes[f"/v1/list/{action}"], {"list_id": target.list_id, "numbers": [target.item_number], "idempotency_key": key}, person)
        if answer.status != 200 or answer.body.get("outcome") != "done":
            return Response(409, {"error": "refused", "message": str(answer.body.get("reason") or "refused")})
        return self._item(target)


PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1">
<title>Sixto</title>
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<style>
body{font:16px/1.4 -apple-system,system-ui,sans-serif;margin:0;padding:20px;background:var(--tg-theme-bg-color,#fff);color:var(--tg-theme-text-color,#000)}
h1{font-size:14px;font-weight:600;color:var(--tg-theme-hint-color,#777);margin:0 0 12px}
#item{font-size:20px;margin:0 0 20px}
button{display:block;width:100%;padding:14px;margin:0 0 10px;border:0;border-radius:10px;font-size:17px;background:var(--tg-theme-button-color,#2481cc);color:var(--tg-theme-button-text-color,#fff)}
button.untick{background:var(--tg-theme-secondary-bg-color,#eee);color:var(--tg-theme-text-color,#000)}
#note{color:var(--tg-theme-hint-color,#777)}
</style></head>
<body><h1 id="title"></h1><p id="item"></p><div id="buttons"></div><p id="note">Opening...</p>
<script>
const tg = window.Telegram && window.Telegram.WebApp;
const openId = crypto.randomUUID();
const $ = id => document.getElementById(id);
function note(text) { $("note").textContent = text; }
async function call(path, extra) {
  const res = await fetch(path, {method: "POST", headers: {"Content-Type": "application/json"},
    body: JSON.stringify(Object.assign({init_data: tg.initData}, extra || {}))});
  return {ok: res.ok, body: await res.json().catch(() => ({}))};
}
function show(item) {
  $("title").textContent = item.title;
  if (item.woke) { $("item").textContent = ""; $("buttons").textContent = ""; note(item.message); setTimeout(() => tg.close(), 1200); return; }
  $("item").textContent = item.number + ". " + (item.ticked ? "\\u2611 " : "\\u2610 ") + item.text;
  $("buttons").textContent = "";
  note(item.closed ? "This list is closed." : "");
  if (item.closed) return;
  const button = document.createElement("button");
  button.className = item.ticked ? "untick" : "tick";
  button.textContent = item.ticked ? "Untick" : "Tick";
  button.onclick = () => act(item.ticked ? "untick" : "tick");
  $("buttons").appendChild(button);
}
function fail(result) { $("buttons").textContent = ""; note(result.body.message || "Could not open this link."); }
let pending = null;
async function act(action) {
  pending = pending && pending.action === action ? pending : {action: action, id: crypto.randomUUID()};
  note("Saving...");
  let result;
  try { result = await call("/panel/act", {action: action, request_id: pending.id}); } catch (e) { note("No connection. Tap again to retry."); return; }
  if (!result.ok) return fail(result);
  pending = null;
  show(result.body);
  note(action === "tick" ? "Ticked." : "Unticked.");
  setTimeout(() => tg.close(), 1200);
}
(async () => {
  if (!tg || !tg.initData) { note("Open this from a Sixto list in Telegram."); return; }
  tg.ready();
  try { const result = await call("/panel/open", {request_id: openId}); result.ok ? show(result.body) : fail(result); }
  catch (e) { note("No connection. Close and open the link again."); }
})();
</script></body></html>
"""
