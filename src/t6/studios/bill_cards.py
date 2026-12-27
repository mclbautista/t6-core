"""What `/bills` shows (#990): the counts, one Project's bills, one bill, and going through them one at a time. Reads only."""
from __future__ import annotations

import html
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any

from t6.studios.bills import Bill
from t6.studios.cards import Buttons

PAGE = 5
BUTTON_TEXT = 60
View = tuple[dict[str, Any], str, Buttons]


@dataclass(frozen=True)
class Board:
    """The bills as they are now, with what the cards need to show them."""
    bills: Sequence[Bill]  # removed ones included, the latest changed last
    names: Mapping[str, str]  # Project names by Project ID
    periods: Mapping[str, int]  # the Projects with their own payment period
    default_period: int
    today: date

    def live(self, project_id: str | None = None) -> list[Bill]:
        return [bill for bill in self.bills if bill.state != 'removed' and project_id in (None, bill.project_id)]

    def bill(self, bill_id: str) -> Bill:
        return next(bill for bill in self.bills if bill.bill_id == bill_id)

    def name(self, project_id: str) -> str:
        return self.names.get(project_id, '(untitled)')

    def late(self, bill: Bill) -> int:
        return bill.days_late(self.periods.get(bill.project_id, self.default_period), self.today)

    def to_send(self) -> list[Bill]:
        return sorted((bill for bill in self.live() if bill.state == 'to_send' and bill.due is not None and bill.due <= self.today),
                      key=lambda bill: bill.due or self.today)

    def not_paid(self) -> list[Bill]:
        return sorted((bill for bill in self.live() if bill.state == 'sent'), key=lambda bill: -self.late(bill))


def _escape(text: str) -> str:
    return html.escape(text, quote=False)


def _date(day: date, today: date) -> str:
    return f'{day.day} {day:%b}' + ('' if day.year == today.year else f' {day.year}')


def _state(board: Board, bill: Bill) -> str:
    if bill.state == 'to_send' and bill.due:
        return f'to send, due {_date(bill.due, board.today)}'
    if bill.state == 'sent' and bill.sent_on:
        late = board.late(bill)
        return f'sent {_date(bill.sent_on, board.today)}, ' + (f'{late} day{"" if late == 1 else "s"} late' if late else 'not paid')
    return {'waiting': 'waiting, no due date yet'}.get(bill.state, bill.state)


def menu(board: Board) -> View:
    recent = list(dict.fromkeys(bill.project_id for bill in reversed(board.live())))[:PAGE]
    to_send, not_paid = len(board.to_send()), len(board.not_paid())
    text = f'<b>Bills</b>\nTo send: {to_send}\nNot paid: {not_paid}\n\nReply with part of a project name, or tap a recent one.'
    buttons = [[('Go through them', 'g')]] if to_send or not_paid else []
    buttons.extend([(board.name(project_id)[:BUTTON_TEXT], f'o{index}')] for index, project_id in enumerate(recent))
    return {'mode': 'bills', 'view': 'menu', 'ids': recent, 'ask': 'name'}, text, buttons


def found(board: Board, term: str) -> View:
    """The Projects with `term` in their name: one opens its bills, more show as at most five buttons."""
    wanted = ' '.join(term.split()).casefold()
    matches = sorted((project_id for project_id, name in board.names.items() if wanted in ' '.join(name.split()).casefold()),
                     key=lambda project_id: board.names[project_id])
    if len(matches) == 1:
        return project(board, matches[0])
    state: dict[str, Any] = {'mode': 'bills', 'view': 'menu', 'ids': matches[:PAGE]}
    if not matches:
        return {**state, 'ask': 'name'}, 'No project has that in its name. Try another part of it.', []
    buttons = [[(board.name(project_id)[:BUTTON_TEXT], f'o{index}')] for index, project_id in enumerate(matches[:PAGE])]
    text = f'<b>{len(matches)} projects match.</b>'
    if len(matches) > PAGE:
        return {**state, 'ask': 'name'}, f'{text}\nHere are the first {PAGE}. Reply with more of the name.', buttons
    return state, f'{text}\nTap one.', buttons


def project(board: Board, project_id: str) -> View:
    bills = board.live(project_id)
    lines = [f'<b>{_escape(board.name(project_id))}</b>',
             *([f'· {_escape(bill.name)}: {_state(board, bill)}' for bill in bills] or ['No bills.'])]
    buttons = [[(bill.name[:BUTTON_TEXT], f'b{index}')] for index, bill in enumerate(bills)]
    state = {'mode': 'bills', 'view': 'project', 'project': project_id, 'bills': [bill.bill_id for bill in bills]}
    return state, '\n'.join(lines), [*buttons, [('Add a bill', 'a')], [('Back', 'm')]]


def _text(board: Board, bill: Bill) -> str:
    state = _state(board, bill)
    lines = [f'<b>{_escape(board.name(bill.project_id))}</b>', _escape(bill.name), state[0].upper() + state[1:]]
    if bill.invoice:
        lines.append(f'Xero invoice: {_escape(bill.invoice)}')
    return '\n'.join(lines)


def _way_on(queue: list[str] | None) -> list[tuple[str, str]]:
    """Next while going through the bills, else back to the Project."""
    return [('Back', 'j')] if queue is None else [('Next', 'n')]


def bill(board: Board, bill_id: str, queue: list[str] | None = None, note: str | None = None) -> View:
    """One bill with its buttons. `queue` holds the bills still to go through."""
    shown = board.bill(bill_id)
    steps = {'waiting': [('Sent', 's')], 'to_send': [('Sent', 's'), ('Remind me next week', 'w')], 'sent': [('Paid', 'p')], 'paid': []}
    buttons = [[*steps[shown.state], ('Remove', 'x')], _way_on(queue)] if shown.state != 'removed' else [_way_on(queue)]
    state = {'mode': 'bills', 'view': 'bill', 'bill': bill_id, 'revision': shown.revision, 'project': shown.project_id, 'queue': queue}
    return state, _text(board, shown) + (f'\n\n{note}' if note else ''), buttons


def saved(board: Board, bill_id: str, action_id: str, queue: list[str] | None, note: str = 'Saved.') -> View:
    """A bill just after a change, with Undo."""
    shown = board.bill(bill_id)
    state = {'mode': 'bills', 'view': 'saved', 'action': action_id, 'project': shown.project_id, 'queue': queue}
    return state, f'{_text(board, shown)}\n\n{note}', [[('Undo', 'z'), *_way_on(queue)]]


def undone(board: Board, bill_id: str, queue: list[str] | None, note: str) -> View:
    shown = board.bill(bill_id)
    state = {'mode': 'bills', 'view': 'saved', 'project': shown.project_id, 'queue': queue}
    return state, f'{_text(board, shown)}\n\n{note}', [_way_on(queue)]


def ask_name(board: Board, project_id: str) -> View:
    text = f'Reply with the name of the new bill for <b>{_escape(board.name(project_id))}</b>. It is due today.'
    return {'mode': 'bills', 'view': 'add', 'project': project_id, 'queue': None, 'ask': 'bill'}, text, [[('Back', 'j')]]


def following(board: Board, queue: list[str]) -> View:
    """The next bill of `queue` that is still to send or not paid."""
    open_ids = {b.bill_id for b in (*board.to_send(), *board.not_paid())}
    for index, bill_id in enumerate(queue):
        if bill_id in open_ids:
            return bill(board, bill_id, queue[index + 1:])
    return {'mode': 'bills', 'view': 'done'}, 'That was the last one.', [[('Back', 'm')]]
