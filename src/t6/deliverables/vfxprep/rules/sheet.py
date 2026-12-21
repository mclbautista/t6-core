"""The rename sheet codec: two columns, `name` and `stable_key`.

- `name`: the per-shot timeline name with every "_" written as ",", so a sheet tool can split it
  into one cell per part.
- `stable_key`: the only key; names come back by it.

Reading is forgiving in one way only: the LAST cell of a row is the stable key and every cell before
it is a part of the name, joined with "_". The quoted form ("A,B,C",key) and the split form
(A,B,C,key) read the same. The mapping is exact because generated names never hold a comma.
Text in, text out: the caller owns files and Google Sheets.
"""

from __future__ import annotations

import csv
import io
from collections.abc import Iterable

HEADER = ["name", "stable_key"]


class SheetError(ValueError):
    """The sheet or a name does not fit the codec."""


def encode_name(name: str) -> str:
    if "," in name:
        raise SheetError(f"a name with a comma cannot round-trip: {name!r}")
    return name.replace("_", ",")


def decode_row(cells: list[str]) -> tuple[str, str]:
    """-> (name, stable_key) from one row's cells."""
    if len(cells) < 2:
        raise SheetError(f"row needs a name and a stable key: {cells!r}")
    name = "_".join(cells[:-1]).replace(",", "_").strip()
    key = cells[-1].strip()
    if not name:
        raise SheetError(f"empty name for {key or '(no key)'}")
    if not key:
        raise SheetError(f"empty stable key for {name}")
    return name, key


def encode_sheet(pairs: Iterable[tuple[str, str]]) -> str:
    """CSV text from (name, stable_key) pairs. Refuses duplicate keys."""
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(HEADER)
    seen: set[str] = set()
    for name, key in pairs:
        if key in seen:
            raise SheetError(f"duplicate stable key: {key}")
        seen.add(key)
        writer.writerow([encode_name(name), key])
    return out.getvalue()


def decode_sheet(text: str) -> dict[str, str]:
    """-> {stable_key: name}. Refuses a wrong header, short rows, empty names or keys, duplicate keys."""
    rows = list(csv.reader(io.StringIO(text.removeprefix("\ufeff"))))
    if not rows or [c.strip() for c in rows[0]] != HEADER:
        raise SheetError("first row must be the header: name,stable_key")
    result: dict[str, str] = {}
    for cells in rows[1:]:
        if not any(c.strip() for c in cells):
            continue
        name, key = decode_row(cells)
        if key in result:
            raise SheetError(f"duplicate stable key: {key}")
        result[key] = name
    return result
