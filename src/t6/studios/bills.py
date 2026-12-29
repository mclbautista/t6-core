"""Bills to send, sent and paid (#990). A bill is a line in t6's own list, not an invoice: it has no amount.

`crm_bill_versions` and `crm_bill_periods` (a Project's own payment period) are append-only: every change adds a version with who,
when and from where. A bill is removed, never deleted. Each change also has one Undo record in `crm_actions`.
"""
from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from typing import Any

from t6.domain import CrmStage, ProductionStage
from t6.domain.studio_time import MANILA
from t6.projects.registry.sqlite import SqliteProjectRegistry
from t6.studios.entries import CHANGED, NOT_YOURS, STALE, EntryRefused, Request

KINDS = {'down_payment': 'Down payment', 'picture_lock': 'Picture lock', 'final_delivery': 'Final delivery', 'other': 'Other'}
"""A Project has at most one bill that was not removed of each kind but `other`."""
STARTING = (CrmStage.ONBOARDING.value, 'In-Progress')
"""A move to one of these, as the stage history labels them, makes the down payment due (#991)."""
_DELIVERED = (ProductionStage.FOR_DRIVES_TURNOVER, ProductionStage.WAITING_FOR_PAYMENT)
_AUTOMATIC = ('move:', 'notion:', 'stage:', 'undo:')
"""The `source` of a version that t6 wrote by itself, not somebody's change to the bill."""
NAME_LIMIT = 100
_COLUMNS = 'bill_id, revision, project_id, kind, name, state, due, sent_on, invoice, paid_on'
_NEWEST = 'revision = (SELECT MAX(revision) FROM crm_bill_versions n WHERE n.bill_id = v.bill_id)'


@dataclass(frozen=True)
class Bill:
    bill_id: str
    revision: int
    project_id: str
    kind: str
    name: str
    state: str  # waiting (no due date yet), to_send, sent, paid, removed
    due: date | None = None
    sent_on: date | None = None
    invoice: str | None = None
    paid_on: date | None = None  # only an imported bill has it (#993)

    def days_late(self, period: int, today: date) -> int:
        """Days past the sent date plus the payment period; only a sent bill that is not paid is late."""
        if self.state != 'sent' or self.sent_on is None:
            return 0
        return max(0, (today - self.sent_on - timedelta(days=period)).days)


@dataclass(frozen=True)
class Change:
    """What one write made: its Undo record, and the bill or the Project's own payment period as it left it."""
    action_id: str
    project_id: str
    bill: Bill | None = None
    days: int | None = None


def _day(text: str | None) -> date | None:
    return None if text is None else date.fromisoformat(text)


def _iso(day: date | None) -> str | None:
    return None if day is None else day.isoformat()


def _bill(row: tuple[Any, ...]) -> Bill:
    bill_id, revision, project_id, kind, name, state, due, sent_on, invoice, paid_on = row
    return Bill(bill_id, revision, project_id, kind, name, state, _day(due), _day(sent_on), invoice, _day(paid_on))


def _values(bill: Bill) -> dict[str, Any]:
    """What an Undo puts back. The name never changes."""
    return {'state': bill.state, 'due': _iso(bill.due), 'sent_on': _iso(bill.sent_on), 'invoice': bill.invoice}


class Bills:
    def __init__(self, registry: SqliteProjectRegistry) -> None:
        self.registry = registry

    def today(self) -> date:
        return datetime.fromtimestamp(self.registry._clock(), MANILA).date()

    def current(self, project_id: str | None = None) -> list[Bill]:
        """The newest version of every bill, removed ones included, the latest changed last."""
        with self.registry._transaction() as db:
            rows = db.execute(f'SELECT {_COLUMNS} FROM crm_bill_versions v WHERE {_NEWEST} AND (? IS NULL OR project_id = ?) ORDER BY rowid',
                              (project_id, project_id)).fetchall()
        return [_bill(row) for row in rows]

    def get(self, bill_id: str) -> Bill | None:
        with self.registry._transaction() as db:
            return self._read(db, bill_id)

    def periods(self) -> dict[str, int]:
        """The Projects that have their own payment period, in days."""
        with self.registry._transaction() as db:
            rows = db.execute('SELECT project_id, days FROM crm_bill_periods p WHERE revision = '
                              '(SELECT MAX(revision) FROM crm_bill_periods n WHERE n.project_id = p.project_id)').fetchall()
        return {str(project): int(days) for project, days in rows if days is not None}

    def down_payment_due(self, db: sqlite3.Connection, project_id: str, *, actor: str, source: str) -> None:
        """The Project moved to Onboarding or In-Progress: add the stage bills it never had, and date a waiting down payment.

        A removed bill does not come back. One that the Undo of a move took away was never really added, so it does not count.
        """
        had = {str(row[0]) for row in db.execute(
            f"SELECT kind FROM crm_bill_versions v WHERE {_NEWEST} AND project_id = ? AND NOT (state = 'removed' AND source LIKE 'undo:%')",
            (project_id,))}
        for kind in ('down_payment', 'picture_lock', 'final_delivery'):
            if kind not in had:
                day = self.today() if kind == 'down_payment' else None
                state = 'waiting' if day is None else 'to_send'
                self._write(db, Bill('bill_' + uuid.uuid4().hex, 1, project_id, kind, KINDS[kind], state, day), actor, source)
        self._date(db, project_id, ('down_payment',), actor, source)

    def stage_reached(self, db: sqlite3.Connection, project_id: str, stage: ProductionStage, *, actor: str, source: str) -> None:
        """Date the waiting bills that this production Stage makes due. It adds none."""
        kinds = ('picture_lock', 'final_delivery') if stage in _DELIVERED else ('picture_lock',)
        self._date(db, project_id, kinds, actor, source)

    def take_back(self, db: sqlite3.Connection, action_id: str, *, actor: str) -> None:
        """Take back what the move `action_id` did to the bills, for each one that nobody touched since."""
        made = db.execute('SELECT bill_id, revision FROM crm_bill_versions WHERE source = ?', ('move:' + action_id,)).fetchall()
        for bill_id, revision in made:
            later = db.execute('SELECT source FROM crm_bill_versions WHERE bill_id = ? AND revision > ?', (bill_id, revision))
            current = self._read(db, bill_id)
            assert current is not None
            if current.state == 'removed' or not all(str(row[0]).startswith(_AUTOMATIC) for row in later):
                continue
            before = self._read(db, bill_id, revision - 1) if revision > 1 else None
            state, due = ('removed', current.due) if before is None else (before.state, before.due)
            self._write(db, replace(current, revision=current.revision + 1, state=state, due=due), actor, 'undo:' + action_id)

    def _date(self, db: sqlite3.Connection, project_id: str, kinds: tuple[str, ...], actor: str, source: str) -> None:
        """A waiting bill of these kinds is due today. One that already has a date keeps it."""
        rows = db.execute(f"SELECT {_COLUMNS} FROM crm_bill_versions v WHERE {_NEWEST} AND project_id = ? AND state = 'waiting'",
                          (project_id,)).fetchall()
        for bill in map(_bill, rows):
            if bill.kind in kinds:
                self._write(db, replace(bill, revision=bill.revision + 1, state='to_send', due=self.today()), actor, source)

    def add(self, project_id: str, *, kind: str, name: str | None, due: date | None, actor: str, source: str, request: Request) -> Change:
        """A new bill. An `other` one is due today unless a day is given; a stage kind with no day is waiting."""
        if kind not in KINDS:
            raise EntryRefused('kind', f'The kind must be {", ".join(list(KINDS)[:-1])} or other')
        name = (name or '').strip() or (None if kind == 'other' else KINDS[kind])
        if name is None:
            raise EntryRefused('name', 'A bill needs a name')
        if len(name) > NAME_LIMIT:
            raise EntryRefused('name', f'The name is too long (at most {NAME_LIMIT} characters)')

        def write(db: sqlite3.Connection) -> Change:
            self._only_one(db, project_id, kind)
            day = due or (self.today() if kind == 'other' else None)
            bill = Bill('bill_' + uuid.uuid4().hex, 1, project_id, kind, name, 'waiting' if day is None else 'to_send', day)
            self._write(db, bill, actor, source)
            return self._record(db, request, actor, 'bill', None, bill)

        return self._once(request, write)

    def update(self, bill_id: str, *, seen: int, actor: str, source: str, request: Request, state: str | None = None,
               due: date | None = None, invoice: str | None = None, remove: bool = False) -> Change:
        """Add one version: mark it Sent or Paid, move its due date, set its Xero invoice number (blank clears it) or remove it.

        `seen` is the revision the caller read; an outdated one is refused, so two people cannot save the same step twice.
        """
        def write(db: sqlite3.Connection) -> Change:
            current = self._read(db, bill_id)
            if current is None:
                raise EntryRefused('bill', 'Bill not found')
            if current.revision != seen:
                raise EntryRefused('stale', STALE)
            if current.state == 'removed':
                raise EntryRefused('state', 'This bill was removed')
            bill = replace(current, revision=current.revision + 1)
            if due is not None:
                bill = replace(bill, due=due, state='to_send' if bill.state == 'waiting' else bill.state)
            if state == 'sent':
                if current.state not in ('waiting', 'to_send'):
                    raise EntryRefused('state', 'This bill is already sent')
                bill = replace(bill, state='sent', sent_on=self.today())
            elif state == 'paid':
                if current.state != 'sent':
                    raise EntryRefused('state', 'Only a sent bill can be marked paid')
                bill = replace(bill, state='paid')
            elif state is not None:
                raise EntryRefused('state', 'The state must be sent or paid')
            if invoice is not None:
                bill = replace(bill, invoice=invoice.strip() or None)
            if remove:
                bill = replace(bill, state='removed')
            if replace(bill, revision=current.revision) == current:
                raise EntryRefused('input', 'Nothing to change')
            self._write(db, bill, actor, source)
            return self._record(db, request, actor, 'bill', current, bill)

        return self._once(request, write)

    def load(self, bills: Sequence[Bill], *, actor: str, write: bool) -> set[str]:
        """The Projects of `bills` that already have a bill, a removed one included. With `write` and none of them, adds them all."""
        with self.registry._transaction() as db:
            held = {bill.project_id for bill in bills
                    if db.execute('SELECT 1 FROM crm_bill_versions WHERE project_id = ?', (bill.project_id,)).fetchone()}
            if write and not held:
                for bill in bills:
                    self._write(db, bill, actor, 'import')
            return held

    def set_period(self, project_id: str, days: int, *, actor: str, source: str, request: Request) -> Change:
        """The payment period of one Project, in place of the default."""
        if days < 0:
            raise EntryRefused('payment_days', 'The payment period cannot be negative')

        def write(db: sqlite3.Connection) -> Change:
            revision, before = self._period(db, project_id)
            self._write_period(db, project_id, revision + 1, days, actor, source)
            return self._record(db, request, actor, 'bill_days', {'days': before},
                                {'project_id': project_id, 'revision': revision + 1, 'days': days})

        return self._once(request, write)

    def undo(self, action_id: str, *, actor: str, source: str, request: Request) -> Change:
        """Put back what one change did. Refused once anything newer changed it; a repeat writes nothing more."""
        def write(db: sqlite3.Connection) -> Change:
            row = db.execute("SELECT kind, actor, before, after, undone_at FROM crm_actions WHERE id = ? AND kind IN ('bill', 'bill_days')",
                             (action_id,)).fetchone()
            if row is None:
                raise EntryRefused('action', 'There is no such change to undo.')
            kind, maker, before, after, undone = row[0], row[1], json.loads(row[2]), json.loads(row[3]), row[4] is not None
            if maker != actor:
                raise EntryRefused('person', NOT_YOURS)
            if kind == 'bill':
                current = self._read(db, after['bill_id'])
                assert current is not None
                if not undone:
                    if current.revision != after['revision']:
                        raise EntryRefused('changed', CHANGED)
                    if before is None:
                        current = replace(current, revision=current.revision + 1, state='removed')
                    else:
                        if current.state == 'removed':
                            self._only_one(db, current.project_id, current.kind, refusal=EntryRefused('changed', CHANGED))
                        current = replace(current, revision=current.revision + 1, state=before['state'], due=_day(before['due']),
                                          sent_on=_day(before['sent_on']), invoice=before['invoice'])
                    self._write(db, current, actor, source)
                    after = {**after, 'revision': current.revision}
                change = Change(action_id, current.project_id, current)
            else:
                project_id = after['project_id']
                revision, days = self._period(db, project_id)
                if not undone:
                    if revision != after['revision']:
                        raise EntryRefused('changed', CHANGED)
                    revision, days = revision + 1, before['days']
                    self._write_period(db, project_id, revision, days, actor, source)
                    after = {**after, 'revision': revision, 'days': days}
                change = Change(action_id, project_id, days=days)
            if not undone:
                db.execute('UPDATE crm_actions SET after = ?, undone_at = ? WHERE id = ?', (json.dumps(after), self.registry._clock(), action_id))
            db.execute('INSERT OR IGNORE INTO verb_requests VALUES (?, ?, ?)', (request.key, request.fingerprint, json.dumps({'action': action_id})))
            return change

        with self.registry._transaction() as db:
            self._previous(db, request)
            return write(db)

    def _record(self, db: sqlite3.Connection, request: Request, actor: str, kind: str, before: Any, after: Any) -> Change:
        action_id = 'act_' + uuid.uuid4().hex
        if isinstance(after, Bill):
            change = Change(action_id, after.project_id, after)
            before = None if before is None else _values(before)
            after = {'bill_id': after.bill_id, 'revision': after.revision, **_values(after)}
        else:
            change = Change(action_id, after['project_id'], days=after['days'])
        db.execute('INSERT INTO crm_actions (id, idempotency_key, kind, actor, at, before, after) VALUES (?, ?, ?, ?, ?, ?, ?)',
                   (action_id, request.key, kind, actor, self.registry._clock(), json.dumps(before), json.dumps(after)))
        return change

    def _previous(self, db: sqlite3.Connection, request: Request) -> dict[str, Any] | None:
        """What the first call with this key kept; the key with another request is refused."""
        row = db.execute('SELECT fingerprint, result FROM verb_requests WHERE idempotency_key = ?', (request.key,)).fetchone()
        if row is None:
            return None
        if row[0] != request.fingerprint:
            raise EntryRefused('idempotency_key', 'Idempotency key was used for a different request')
        return dict(json.loads(row[1]))

    def _once(self, request: Request, write: Callable[[sqlite3.Connection], Change]) -> Change:
        """Run `write` in one transaction. A repeated key returns what the first call made and writes nothing."""
        with self.registry._transaction() as db:
            made = self._previous(db, request)
            if made is not None:
                bill = None if made['bill_id'] is None else self._read(db, made['bill_id'], made['revision'])
                return Change(made['action'], made['project_id'], bill, made['days'])
            change = write(db)
            bill = change.bill
            db.execute('INSERT INTO verb_requests VALUES (?, ?, ?)', (request.key, request.fingerprint, json.dumps(
                {'action': change.action_id, 'project_id': change.project_id, 'days': change.days,
                 'bill_id': bill and bill.bill_id, 'revision': bill and bill.revision})))
            return change

    def _only_one(self, db: sqlite3.Connection, project_id: str, kind: str, *, refusal: EntryRefused | None = None) -> None:
        if kind != 'other' and db.execute(f"SELECT 1 FROM crm_bill_versions v WHERE {_NEWEST} AND project_id = ? AND kind = ? AND state != 'removed'",
                                          (project_id, kind)).fetchone():
            raise refusal or EntryRefused('duplicate', f'This Project already has a {KINDS[kind].lower()} bill')

    @staticmethod
    def _read(db: sqlite3.Connection, bill_id: str, revision: int | None = None) -> Bill | None:
        row = db.execute(f'SELECT {_COLUMNS} FROM crm_bill_versions WHERE bill_id = ? AND (? IS NULL OR revision = ?) ORDER BY revision DESC LIMIT 1',
                         (bill_id, revision, revision)).fetchone()
        return None if row is None else _bill(row)

    def _write(self, db: sqlite3.Connection, bill: Bill, actor: str, source: str) -> None:
        db.execute(f'INSERT INTO crm_bill_versions ({_COLUMNS}, actor, at, source) VALUES ({", ".join("?" * 13)})',
                   (bill.bill_id, bill.revision, bill.project_id, bill.kind, bill.name, bill.state, _iso(bill.due), _iso(bill.sent_on),
                    bill.invoice, _iso(bill.paid_on), actor, self.registry._clock(), source))

    @staticmethod
    def _period(db: sqlite3.Connection, project_id: str) -> tuple[int, int | None]:
        row = db.execute('SELECT revision, days FROM crm_bill_periods WHERE project_id = ? ORDER BY revision DESC LIMIT 1', (project_id,)).fetchone()
        return (0, None) if row is None else (int(row[0]), row[1])

    def _write_period(self, db: sqlite3.Connection, project_id: str, revision: int, days: int | None, actor: str, source: str) -> None:
        db.execute('INSERT INTO crm_bill_periods (project_id, revision, days, actor, at, source) VALUES (?, ?, ?, ?, ?, ?)',
                   (project_id, revision, days, actor, self.registry._clock(), source))
