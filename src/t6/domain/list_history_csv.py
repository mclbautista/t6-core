"""The `/history` CSV of an ad-hoc list (spec #739): one row per history row, oldest first, times in Manila.

Pure rules, no database. `history_csv` takes the rows `Lists.history` returns and gives the file bytes; #745 (the Notion
ledger at close) attaches the same bytes, so keep the columns here and nowhere else.
"""
from __future__ import annotations

import csv
import io
import re
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from t6.domain.studio_time import MANILA

COLUMNS = ('time', 'person', 'action', 'item', 'item_text', 'source')
"""Time (Manila), person, action, item number, item text, source (`typed` or `timeline`). A row with no item has the last three empty."""

_FORMULA_START = ('=', '+', '-', '@', '\t', '\r')


def manila_time(at: float) -> str:
    return datetime.fromtimestamp(at, MANILA).strftime('%Y-%m-%d %H:%M:%S')


def _safe(text: str) -> str:
    """Item text is typed by anyone in a chat: a spreadsheet must not read it as a formula."""
    return "'" + text if text.startswith(_FORMULA_START) else text


def history_csv(rows: Sequence[Mapping[str, Any]], names: Mapping[str, str] | None = None) -> bytes:
    """UTF-8 with a byte order mark (so Excel reads it right), a header line, then one line per history row in the order given.

    `rows` are the dicts of `Lists.history`. `names` maps a Person id to the name to show; an id it does not know is shown as is.
    """
    out = io.StringIO(newline='')
    writer = csv.writer(out)
    writer.writerow(COLUMNS)
    for row in rows:
        number = row['item_number']
        writer.writerow([manila_time(row['at']), _safe((names or {}).get(row['actor'], row['actor'])), row['action'],
                         '' if number is None else number, _safe(row['item_text'] or ''), (row['source'] or '') if number is not None else ''])
    return out.getvalue().encode('utf-8-sig')


def csv_filename(code: str, name: str) -> str:
    """`history-TLR-vfx-shots.csv`: letters, digits and dashes only, so any chat or mail client keeps it."""
    slug = re.sub(r'[^a-z0-9]+', '-', f'{code} {name}'.lower()).strip('-')[:60].strip('-')
    return f'history-{slug or "list"}.csv'
