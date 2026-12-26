"""What `/leads` shows (#980): the open Leads by stage, five at a time, and one Lead's card. Reads only."""
from __future__ import annotations

import html
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any

from t6.domain import CrmStage, Project
from t6.domain.project_rules import is_lead, status_key
from t6.projects.registry.core import normalize_page_id
from t6.projects.registry.sqlite import SqliteProjectRegistry
from t6.studios.cards import Buttons
from t6.studios.entries import database_log
from t6.studios.reminder import project_stages, stage_changes

QUIET_DAYS = {CrmStage.LEADS: 28, CrmStage.NEGOTIATIONS: 7, CrmStage.PROPOSAL_MADE: 3, CrmStage.ONBOARDING: 7}
"""A Lead is quiet once this many Manila days have passed since its last contact. The 10:00 message has its own until its ticket."""
STAGES = tuple(QUIET_DAYS)
PAGE = 5
BUTTON_TEXT = 60


@dataclass(frozen=True)
class OpenLead:
    project_id: str
    name: str
    stage: CrmStage
    days: int | None  # since the last contact
    owner_ids: tuple[str, ...]  # Person IDs
    owners: tuple[str, ...]  # names
    studio: str | None
    client_contacts: tuple[str, ...]

    @property
    def quiet(self) -> bool:
        return self.days is None or self.days >= QUIET_DAYS[self.stage]


def open_leads(registry: SqliteProjectRegistry, projects: Sequence[Project], contact_names: Mapping[str, str],
               studio_names: Mapping[str, str], today: date) -> list[OpenLead]:
    """The open Leads, the quietest first. Names are keyed by normalized page ID."""
    log, last_change = database_log(registry), stage_changes(registry)

    def named(pages: Sequence[str]) -> tuple[str, ...]:
        return tuple(contact_names[key] for key in map(normalize_page_id, pages) if contact_names.get(key))

    leads = []
    for project_id, project, stage in project_stages(registry, projects):
        if stage is None or not is_lead(stage) or status_key(project.status) in {'', 'malayo pa', 'lost'}:
            continue
        last = log.last_contact(project_id, last_change)
        owners = (registry.bound_entity('notion', page) for page in project.lead_owner_ids)
        leads.append(OpenLead(
            project_id, project.name or '(untitled)', stage, None if last is None else (today - last).days,
            tuple(o for o in owners if o is not None), named(project.lead_owner_ids),
            studio_names.get(normalize_page_id(project.studio_id)) if project.studio_id else None,
            named((*project.delegate_producer_ids, *project.line_producer_ids, *project.prod_coor_supe_ids))))
    return sorted(leads, key=lambda lead: (-(lead.days if lead.days is not None else float('inf')), lead.name))


def _escape(text: str) -> str:
    return html.escape(text, quote=False)


def _days(days: int | None) -> str:
    return 'no contact recorded' if days is None else f'{days} day{"" if days == 1 else "s"}'


def _pairs(buttons: Sequence[tuple[str, str]]) -> Buttons:
    return [list(buttons[start:start + 2]) for start in range(0, len(buttons), 2)]


def _menu(leads: Sequence[OpenLead]) -> tuple[dict[str, Any], str, Buttons]:
    quiet = sum(lead.quiet for lead in leads)
    counts = [(number, stage, sum(lead.stage is stage for lead in leads)) for number, stage in enumerate(STAGES)]
    text = (f'<b>Open Leads: {len(leads)}</b>\n{quiet} Lead{"" if quiet == 1 else "s"} quiet too long.'
            + ('\n\nTap a stage.' if leads else ''))
    return {}, text, _pairs([(f'{stage.value} ({count})', f'l{number}.0') for number, stage, count in counts if count])


def _list(leads: Sequence[OpenLead], number: int, page: int) -> tuple[dict[str, Any], str, Buttons]:
    chosen = [lead for lead in leads if lead.stage is STAGES[number]]
    if not chosen:
        return _menu(leads)
    page = max(0, min(page, (len(chosen) - 1) // PAGE))
    start = page * PAGE
    shown = chosen[start:start + PAGE]
    text = '\n'.join([f'<b>{STAGES[number].value}</b>, {start + 1} to {start + len(shown)} of {len(chosen)}', 'The quietest are first.', '',
                      *(f'· {_escape(lead.name)}, {_days(lead.days)}' for lead in shown)])
    buttons = _pairs([(lead.name[:BUTTON_TEXT], f'o{index}') for index, lead in enumerate(shown)])
    buttons.append([('Back', f'l{number}.{page - 1}' if page else 'm'),
                    *([('Next', f'l{number}.{page + 1}')] if start + PAGE < len(chosen) else [])])
    return {'stage': number, 'page': page, 'ids': [lead.project_id for lead in shown]}, text, buttons


def _card(leads: Sequence[OpenLead], state: Mapping[str, Any], project_id: str) -> tuple[dict[str, Any], str, Buttons]:
    back: Buttons = [[('Back', f'l{state["stage"]}.{state["page"]}')]]
    lead = next((lead for lead in leads if lead.project_id == project_id), None)
    if lead is None:
        return dict(state), 'This is no longer one of your open Leads.', back
    since = _days(lead.days) if lead.days is None else f'{_days(lead.days)} since last contact'
    lines = [f'<b>{_escape(lead.name)}</b>', f'{lead.stage.value}, {since}',
             f'Lead Owner: {_escape(", ".join(lead.owners)) or "nobody"}', f'Studio: {_escape(lead.studio or "none")}',
             f'Client contact: {_escape(", ".join(lead.client_contacts)) or "none"}']
    missing = [label for label, value in (('Lead Owner', lead.owners), ('Studio', lead.studio), ('client contact', lead.client_contacts)) if not value]
    if missing:
        lines.append(f'Missing: {", ".join(missing)}')
    return dict(state), '\n'.join(lines), back


def view(leads: Sequence[OpenLead], state: Mapping[str, Any], choice: str) -> tuple[dict[str, Any], str, Buttons] | None:
    """The new state, text and buttons after `choice` on a card in `state`; None for a choice the card does not have.

    `m` is the stage menu, `l<stage>.<page>` a list, `o<n>` the n-th Lead of the list shown.
    """
    if choice == 'm':
        return _menu(leads)
    kind, rest = choice[:1], choice[1:]
    if kind == 'l':
        number, _, page = rest.partition('.')
        if number.isdecimal() and page.isdecimal() and int(number) < len(STAGES):
            return _list(leads, int(number), int(page))
    if kind == 'o' and rest.isdecimal() and int(rest) < len(state.get('ids', ())):
        return _card(leads, state, state['ids'][int(rest)])
    return None
