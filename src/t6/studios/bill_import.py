"""Load the bills of Projects that already started from a CSV file (#993), for `t6 admin bills import`."""
from __future__ import annotations

import csv
import re
import uuid
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from t6.studios.bills import KINDS, NAME_LIMIT, Bill, Bills

COLUMNS = ('project', 'bill', 'state', 'due_on', 'sent_on', 'paid_on', 'xero_invoice')
NEEDED = {'waiting': None, 'to_send': 'due_on', 'sent': 'sent_on', 'paid': 'paid_on'}
"""The states a row can have, each with the date it needs."""
_NAMED = {label.casefold(): kind for kind, label in KINDS.items() if kind != 'other'}


@dataclass(frozen=True)
class Row:
    number: int  # as a spreadsheet counts it: the header is row 1
    bill: Bill


class _Refused(Exception):
    pass


def _bill(cells: dict[str, str], bills: Bills) -> Bill:
    project_id, state = cells['project'], cells['state']
    if bills.registry.get(project_id) is None:
        raise _Refused('Unknown Project')
    name = cells['bill']
    if not name:
        raise _Refused('A bill needs a name')
    if len(name) > NAME_LIMIT:
        raise _Refused(f'The name is too long (at most {NAME_LIMIT} characters)')
    kind = _NAMED.get(' '.join(name.split()).casefold(), 'other')
    if state not in NEEDED:
        raise _Refused('Unknown state; use waiting, to_send, sent or paid')
    days: dict[str, date | None] = {}
    for column in ('due_on', 'sent_on', 'paid_on'):
        text = cells[column]
        try:
            if text and not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', text):
                raise ValueError
            days[column] = date.fromisoformat(text) if text else None
        except ValueError:
            raise _Refused(f'{column} is not a yyyy-mm-dd date') from None
    needed = NEEDED[state]
    if needed and days[needed] is None:
        raise _Refused(f'{state} needs {needed}')
    if state == 'waiting' and days['due_on']:
        raise _Refused('A waiting bill has no due_on')
    return Bill('bill_' + uuid.uuid4().hex, 1, project_id, kind, name if kind == 'other' else KINDS[kind], state,
                days['due_on'], days['sent_on'], cells['xero_invoice'] or None, days['paid_on'])


def _read(path: Path, bills: Bills) -> tuple[list[Row], dict[int, str]]:
    """The rows that can go in, and the reason for each that cannot. A ValueError means the file as a whole cannot be read."""
    with path.open(encoding='utf-8-sig', newline='') as file:
        lines = list(csv.reader(file, strict=True))
    header = [cell.strip() for cell in lines[0]] if lines else []
    if sorted(header) != sorted(COLUMNS):
        raise ValueError(f'The header must be {",".join(COLUMNS)}')
    rows: list[Row] = []
    refused: dict[int, str] = {}
    named: dict[tuple[str, str], int] = {}
    for number, line in enumerate(lines[1:], start=2):
        values = [cell.strip() for cell in line]
        if not any(values):
            continue
        try:
            if len(values) != len(header):
                raise _Refused(f'The row has {len(values)} columns, not {len(header)}')
            bill = _bill(dict(zip(header, values)), bills)
            if bill.kind != 'other':
                first = named.setdefault((bill.project_id, bill.kind), number)
                if first != number:
                    raise _Refused(f'Row {first} is already the {KINDS[bill.kind].lower()} bill of this Project')
            rows.append(Row(number, bill))
        except _Refused as reason:
            refused[number] = str(reason)
    return rows, refused


def _shown(row: Row) -> dict[str, Any]:
    bill = row.bill
    return {'row': row.number, 'bill': bill.name, 'kind': bill.kind, 'state': bill.state,
            'due_on': bill.due and bill.due.isoformat(), 'sent_on': bill.sent_on and bill.sent_on.isoformat(),
            'paid_on': bill.paid_on and bill.paid_on.isoformat(), 'xero_invoice': bill.invoice}


def load(path: Path, bills: Bills, *, actor: str, apply: bool) -> dict[str, Any]:
    """Each Project with its bills, and each refused row. With `apply` and no refused row, writes them all; else nothing."""
    rows, refused = _read(path, bills)
    held = bills.load([row.bill for row in rows], actor=actor, write=apply and not refused)
    refused.update({row.number: 'This Project already has bills' for row in rows if row.bill.project_id in held})
    projects: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        if row.number not in refused:
            projects.setdefault(row.bill.project_id, []).append(_shown(row))
    return {'applied': apply and not refused,
            'projects': [{'project': project, 'bills': listed} for project, listed in projects.items()],
            'refused': [{'row': number, 'reason': reason} for number, reason in sorted(refused.items())]}
