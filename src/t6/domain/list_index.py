"""The `/lists` index (spec #739, story 37-43): which open lists to show, and one line per list. No database, no t6 imports.

A line reads `TLR · VFX shots · 12/22 · +3 today`, or `... · last Mon 23 Nov` when nobody ticked an item today. A list that
nobody touched for `idle_days` or more has `⏸ ` in front. #750 turns each line into a panel link: `render_line` is the one
place a line is built, and `render_lines` is the one place that calls it, so a link goes in there.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from html import escape

DEFAULT_SIZE = 15
"""Most lists one `/lists` message shows."""
DEFAULT_IDLE_DAYS = 7
"""Days without a change before a list gets ⏸."""
DEFAULT_DELETE_MINUTES = 10
"""Minutes before the `/lists` message deletes itself."""
IDLE_MARK = '⏸'

MANILA = timezone(timedelta(hours=8))
"""Asia/Manila has no daylight saving, so a fixed offset is exact."""
_DAYS = ('Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun')
_MONTHS = ('Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec')


@dataclass(frozen=True, slots=True)
class ListRow:
    """One open list as the index sees it. Times are Unix seconds; `ticked` and `total` do not count dropped items."""

    list_id: str
    code: str
    episode: str | None
    name: str
    ticked: int
    total: int
    touched_at: float
    """The latest change of any kind (make, add, tick, untick)."""
    ticks_today: int
    """Items ticked today in Manila, less the ones unticked today (never below 0)."""
    last_tick_at: float | None


def matches(row: ListRow, word: str) -> bool:
    """`/lists word`: the word is part of the list name or the Deliverable (its code or its episode), case does not matter."""
    needle = word.strip().casefold()
    return not needle or any(needle in part.casefold() for part in (row.name, row.code, row.episode or ''))


def day_start(now: float) -> float:
    """Midnight Manila of the day `now` is in, as Unix seconds."""
    local = datetime.fromtimestamp(now, MANILA)
    return local.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


def date_text(at: float) -> str:
    """`Mon 23 Nov`, in Manila, whatever the machine's locale."""
    local = datetime.fromtimestamp(at, MANILA)
    return f'{_DAYS[local.weekday()]} {local.day} {_MONTHS[local.month - 1]}'


def is_idle(row: ListRow, now: float, idle_days: int) -> bool:
    return now - row.touched_at >= idle_days * 86400


def pick(rows: Iterable[ListRow], word: str, size: int) -> tuple[list[ListRow], int]:
    """The lists to show, most recently touched first and at most `size`, and how many more matched."""
    found = sorted((row for row in rows if matches(row, word)), key=lambda row: -row.touched_at)
    return found[:size], max(0, len(found) - size)


def render_line(row: ListRow, now: float, idle_days: int) -> str:
    """One list: `⏸ TLR · VFX shots · 12/22 · +3 today` (HTML)."""
    marker = f'last {date_text(row.last_tick_at if row.last_tick_at is not None else row.touched_at)}' if row.ticks_today <= 0 else f'+{row.ticks_today} today'
    line = f'{escape(row.code, quote=False)} · {escape(row.name, quote=False)} · {row.ticked}/{row.total} · {marker}'
    return f'{IDLE_MARK} {line}' if is_idle(row, now, idle_days) else line


def link_line(url_for: Callable[[ListRow], str | None]) -> Callable[[ListRow, float, int], str]:
    """A `line` for `render_index` that wraps each line in a link; `url_for` gives the URL (None leaves the line plain)."""
    def line(row: ListRow, now: float, idle_days: int) -> str:
        text, url = render_line(row, now, idle_days), url_for(row)
        return text if url is None else f'<a href="{escape(url)}">{text}</a>'
    return line


def render_lines(rows: Sequence[ListRow], now: float, idle_days: int, line: Callable[[ListRow, float, int], str] = render_line) -> list[str]:
    """A line for each list, in the order given. `link_line` (#750) makes each one a link."""
    return [line(row, now, idle_days) for row in rows]


def render_index(rows: Iterable[ListRow], now: float, *, word: str = '', size: int = DEFAULT_SIZE, idle_days: int = DEFAULT_IDLE_DAYS, title: str = 'Open lists',
                 line: Callable[[ListRow, float, int], str] = render_line) -> str:
    shown, more = pick(rows, word, size)
    heading = f'<b>{escape(title, quote=False)}</b>' + (f' · “{escape(word.strip(), quote=False)}”' if word.strip() else '')
    if not shown:
        return f'{heading}\n\nNo open lists.'
    body = '\n'.join(render_lines(shown, now, idle_days, line))
    return f'{heading}\n\n{body}' + (f'\n\n+{more} more' if more else '')
