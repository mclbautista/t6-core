"""Studio rules for ad-hoc lists (spec #739): parse a command body, number items and render one copy as text.

Pure functions and plain values. Nothing here reads a database or Telegram. The one `render_copy` writes the
text of every copy of a list, so a later change to the look of a list (fold, links, the closed notice) is a change
to this module and never to a caller.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from html import escape, unescape

from t6.domain.list_ledger import day

__all__ = [
    "CLOSED",
    "DEFAULT_LIMIT",
    "FOOTER",
    "ListItemView",
    "ListView",
    "MarkerOrigin",
    "TELEGRAM_LIMIT",
    "ParsedItem",
    "ParsedMake",
    "color_counts",
    "continues_text",
    "item_text",
    "is_done",
    "marker_item",
    "match_markers",
    "parse_items",
    "parse_make",
    "parse_numbers",
    "progress",
    "render_copy",
    "split_code",
    "visible_length",
]

FOOTER = "Reply to this list: /add text · /done 3 5 · /undo 3 · /drop 4 · /sync · /history"
"""The command line under every open copy (spec #739, story 16)."""

CLOSED = "Closed · see Notion"
"""The line a closed copy shows instead of its items (spec #739, #744)."""

DEFAULT_LIMIT = 1_000
"""Visible characters a copy may show before it folds (spec #739). A setting (`T6_LIST_LIMIT`) may change it."""

TELEGRAM_LIMIT = 4_096
"""The most visible characters Telegram accepts in one message. No limit setting goes past it."""

MAX_NAME = 200
"""The most characters of the list name a header shows, so a long name cannot push a copy past Telegram's limit."""

MAX_NUMBER = 10_000
"""The highest item number a command may name, so `/done 1-99999999` cannot build a huge range."""

_MARKER = re.compile(r"^\s*(?:(?:[-*–—]\s+|•\s*|\d+[.)]\s+))?(?:\[([ xX]?)\]\s*)?(.*?)\s*$")


@dataclass(frozen=True, slots=True)
class MarkerOrigin:
    """Where an item came from when it is a Resolve marker (`/tl`, #751): the stamp of the source timeline (`t6t_`) and the
    marker as it was read. `(timeline, name, frame)` is what a later sync matches the item to its marker by (#752)."""

    timeline: str
    frame: int
    color: str
    name: str
    note: str
    duration: int
    timecode: str | None


@dataclass(frozen=True, slots=True)
class ParsedItem:
    text: str
    ticked: bool
    origin: MarkerOrigin | None = None


@dataclass(frozen=True, slots=True)
class ParsedMake:
    """The first line of a `/list` body and the items under it."""

    heading: str
    items: tuple[ParsedItem, ...]


@dataclass(frozen=True, slots=True)
class ListItemView:
    number: int
    text: str
    ticked: bool
    dropped: bool = False
    link: str | None = None
    """The panel link of this item (`t6.domain.panel_links.panel_url`), or None when the panel is off. Set by the caller; the renderer only shows it."""
    removed: bool = False
    """The marker this item came from is gone from the timeline (`/tlsync`, #752): shown struck through, kept with its tick."""


@dataclass(frozen=True, slots=True)
class ListView:
    """What a copy shows: the Deliverable code, the list name, its items and whether it is closed."""

    code: str
    name: str
    items: tuple[ListItemView, ...]
    closed: bool = False
    continues: str | None = None
    """For a list made by `/copy`: the line that names the list it continues (`continues_text`), shown under the header."""


def continues_text(name: str, closed_at: float) -> str:
    """`Continues VFX shots, closed 24 Nov`: what a list made by `/copy` says about the closed list it came from (spec #739, story 57)."""
    short = name if len(name) <= MAX_NAME else name[: MAX_NAME - 1] + "…"
    return f"Continues {short}, closed {day(closed_at)}"


def parse_items(body: str | Iterable[str]) -> list[ParsedItem]:
    """One item per non-blank line. A bullet (`-`, `*`, `•`), a number (`1.`, `2)`) and a checkbox (`[ ]`, `[x]`) are
    stripped; a `[x]` line starts ticked."""
    lines = body.splitlines() if isinstance(body, str) else list(body)
    items: list[ParsedItem] = []
    for line in lines:
        match = _MARKER.match(line)
        assert match is not None  # every pattern part is optional
        box, text = match.groups()
        text = " ".join(text.split())
        if text:
            items.append(ParsedItem(text, box is not None and box.lower() == "x"))
    return items


def parse_make(args: str) -> ParsedMake:
    """`/list` arguments: the first non-blank line is the heading (code and name), the lines under it are the items."""
    lines = args.splitlines()
    for index, line in enumerate(lines):
        if line.strip():
            return ParsedMake(" ".join(line.split()), tuple(parse_items(lines[index + 1:])))
    return ParsedMake("", ())


def split_code(heading: str, codes: Iterable[str]) -> tuple[str | None, str]:
    """Split `TLR VFX shots` into the Deliverable code and the name. The first word is the code only when it is one of
    `codes` (ignoring case); otherwise there is no code and the whole heading is the name."""
    first, _, rest = heading.partition(" ")
    for code in codes:
        if code.casefold() == first.casefold():
            return code, rest.strip() or code
    return None, heading


def parse_numbers(text: str) -> list[int] | None:
    """`3 5`, `3-7`, `1,2 6-8` as item numbers in the order given, without repeats. None when anything is not a number
    or a range, or a number is not positive."""
    numbers: list[int] = []
    tokens = text.replace(",", " ").split()
    if not tokens:
        return None
    for token in tokens:
        found = re.fullmatch(r"(\d{1,5})(?:\s*-\s*(\d{1,5}))?", token)
        if found is None:
            return None
        first = int(found.group(1))
        last = int(found.group(2)) if found.group(2) else first
        if first < 1 or last < first or last > MAX_NUMBER:
            return None
        numbers.extend(number for number in range(first, last + 1) if number not in numbers)
    return numbers


def progress(view: ListView) -> tuple[int, int]:
    """Ticked and counted items. A dropped item and an item whose marker was removed are not counted: neither is work to do."""
    live = [item for item in view.items if not item.dropped and not item.removed]
    return sum(item.ticked for item in live), len(live)


def is_done(view: ListView) -> bool:
    """Every counted item is ticked, and there is at least one. Done is shown, it is not a state."""
    ticked, total = progress(view)
    return total > 0 and ticked == total


_TAG = re.compile(r"<[^>]*>")


def visible_length(html: str) -> int:
    """The characters Telegram counts in `html`: tags and link URLs do not count, an entity (`&amp;`) counts as one."""
    return len(unescape(_TAG.sub("", html)))


def render_moved(view: ListView, url: str | None) -> str:
    """The text of a copy that has moved: the title, then "Moved ↓" as a link to the new copy (plain text when there is no link)."""
    name = view.name if len(view.name) <= MAX_NAME else view.name[: MAX_NAME - 1] + "…"
    title = escape(f"{view.code} · {name}", quote=False)
    return f"<b>{title}</b>\n" + (f'<a href="{escape(url)}">Moved ↓</a>' if url else "Moved ↓")


def item_text(item: ListItemView) -> str:
    """The HTML of one item's text: a link to the panel when the item has one."""
    text = escape(item.text, quote=False)
    if item.removed:
        text = f"<s>{text}</s>"
    return f'<a href="{escape(item.link)}">{text}</a>' if item.link else text


def render_copy(view: ListView, limit: int = DEFAULT_LIMIT) -> str:
    """The HTML text of one copy of an open list: header, numbered items, footer.

    A copy whose visible text passes `limit` (never more than Telegram's 4,096) folds its ticked items into one line
    ("18 done, see /history"). When the open items alone still pass it, the copy shows the first open items that fit and
    "+N more" for the rest.
    """
    limit = max(1, min(limit, TELEGRAM_LIMIT))
    ticked, total = progress(view)
    name = view.name if len(view.name) <= MAX_NAME else view.name[: MAX_NAME - 1] + "…"
    title = escape(f"{view.code} · {name}", quote=False)
    header = f"<b>{title}</b> · {ticked}/{total}" + (" · ✅ Done" if is_done(view) else "")
    if view.closed:
        return f"<b>{title}</b> · {ticked}/{total}\n\n<i>{CLOSED}</i>"
    footer = f"<i>{escape(FOOTER, quote=False)}</i>"
    live = [item for item in view.items if not item.dropped]

    def line(item: ListItemView) -> str:
        return f"{item.number}. {'☑' if item.ticked else '☐'} {item_text(item)}"

    under_header = [f"<i>{escape(view.continues, quote=False)}</i>"] if view.continues else []

    def build(body: list[str]) -> str:
        return "\n".join([header, *under_header, "", *body, "", footer])

    full = build([line(item) for item in live])
    if visible_length(full) <= limit:
        return full
    done = [item for item in live if item.ticked and not item.removed]
    open_items = [item for item in live if not (item.ticked and not item.removed)]
    fold = [f"{len(done)} done, see /history"] if done else []
    folded = build(fold + [line(item) for item in open_items])
    if visible_length(folded) <= limit:
        return folded
    shown: list[str] = []
    for item in open_items:
        rest = len(open_items) - len(shown) - 1
        trial = fold + shown + [line(item)] + ([f"+{rest} more"] if rest else [])
        if visible_length(build(trial)) > limit:
            break
        shown.append(line(item))
    hidden = len(open_items) - len(shown)
    return build(fold + shown + ([f"+{hidden} more"] if hidden else []))


def match_markers(items: Sequence[tuple[int, str, int, bool]], markers: Sequence[tuple[str, int]]) -> dict[int, int]:
    """Pair the items of one timeline with the markers read from it again (`/tlsync`, #752). `items` are `(number, marker name,
    marker frame, removed)` as they were read last; `markers` are `(name, frame)` as read now. Returns item number -> index in
    `markers`; an item with no pair is not in the result, a marker nobody took is new.

    Order of trust: the same name and frame; then the same non-empty name (a moved marker: the nearest frame wins when a name is
    shared); then the same frame (a renamed marker). Items still on the timeline are paired before removed ones, so a marker that
    comes back goes to its struck item only when no live item wants it. Never matches on the item text."""
    order = sorted(items, key=lambda item: (item[3], item[0]))
    free = set(range(len(markers)))
    pairs: dict[int, int] = {}

    def take(number: int, index: int) -> None:
        pairs[number] = index
        free.discard(index)

    exact = {marker: index for index, marker in enumerate(markers)}
    for number, name, frame, _ in order:
        index = exact.get((name, frame))
        if index in free:
            take(number, index)
    for number, name, frame, _ in order:
        same = [index for index in free if markers[index][0] == name]
        if number not in pairs and name.strip() and same:
            take(number, min(same, key=lambda index: (abs(markers[index][1] - frame), index)))
    for number, _, frame, _ in order:
        same = [index for index in sorted(free) if markers[index][1] == frame]
        if number not in pairs and same:
            take(number, same[0])
    return pairs


def marker_item(origin: MarkerOrigin) -> ParsedItem:
    """The item for one marker: named by the marker name, or its note when it has none, with the timecode in front
    (`01:00:04:12 · Fix flicker`). A marker with neither is `Marker`."""
    label = " ".join(origin.name.split()) or " ".join(origin.note.split()) or "Marker"
    return ParsedItem(f"{origin.timecode} · {label}" if origin.timecode else label, False, origin)


def color_counts(colors: Iterable[str]) -> list[tuple[str, int]]:
    """`(color, count)` per color, the most markers first, then by name (`Cyan 22 · Red 3`). Colors are compared as given."""
    counts: dict[str, int] = {}
    for color in colors:
        counts[color] = counts.get(color, 0) + 1
    return sorted(counts.items(), key=lambda pair: (-pair[1], pair[0].casefold()))
