"""The staff pipeline page's one read (#925): open Leads, what is due, and the Log rows that need fixing. Real names, no IDs.

Malayo Pa, blank-Status and Lost Projects do not appear.
"""
from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

from t6.domain import CrmStage, Project
from t6.domain.project_rules import is_lead, status_key
from t6.projects.registry.core import normalize_page_id
from t6.projects.registry.sqlite import SqliteProjectRegistry
from t6.studios.entries import LogEntries, database_log
from t6.studios.log import due_reminders
from t6.studios.reminder import COLD_DAYS, project_stages, stage_changes

_HIDDEN = {'', 'malayo pa', 'lost'}
_PROJECT_ID = re.compile(r'[\s·]*(t6p_[0-9a-f]+)')


def pipeline(registry: SqliteProjectRegistry, projects: Sequence[Project], contact_names: Mapping[str, str],
             lead_owner: str | None) -> dict[str, Any]:
    """`contact_names` is keyed by normalized page ID. `lead_owner` narrows the Leads to one Lead Owner's."""
    today = LogEntries(registry).today()
    with registry._transaction() as db:
        registered = {str(row[0]) for row in db.execute('SELECT id FROM projects')}
        failures = db.execute('SELECT row, day, project, kind, note, reason FROM crm_import_failures ORDER BY row').fetchall()
    log, last_change = database_log(registry), stage_changes(registry)
    names: dict[str, str] = {}  # the Projects that may appear
    leads: list[dict[str, Any]] = []
    for project_id, project, stage in project_stages(registry, projects):
        if status_key(project.status) in _HIDDEN or stage is CrmStage.LOST:
            continue
        names[project_id] = project.name or '(untitled)'
        if stage is None or not is_lead(stage):
            continue
        last = log.last_contact(project_id, last_change)
        days = None if last is None else (today - last).days
        leads.append({'name': names[project_id], 'stage': stage.value,
                      'lead_owners': [contact_names[key] for key in map(normalize_page_id, project.lead_owner_ids) if contact_names.get(key)],
                      'last_contact': None if last is None else last.isoformat(), 'days_since_contact': days,
                      'cold': days is not None and days >= COLD_DAYS[stage]})
    owners = sorted({owner for lead in leads for owner in lead['lead_owners']})
    if lead_owner:
        leads = [lead for lead in leads if lead_owner in lead['lead_owners']]
    leads.sort(key=lambda lead: (-(lead['days_since_contact'] if lead['days_since_contact'] is not None else float('inf')), lead['name']))
    due = [{'project': names[row.project_id], 'kind': row.kind, 'remind_on': row.remind_on.isoformat(), 'note': row.note, 'link': row.link, 'by': row.by}
           for row in sorted(due_reminders(log, today), key=lambda r: (r.remind_on or today, names.get(r.project_id, '')))
           if row.project_id in names and row.remind_on]
    to_fix = []
    for row, day, label, kind, note, reason in failures:
        found = _PROJECT_ID.search(label or '')
        if found and found[1] in registered and found[1] not in names:  # a row with no real Project is still listed
            continue
        to_fix.append({'row': row, 'date': day, 'project': _PROJECT_ID.sub('', label or '').strip() or None,
                       'kind': kind, 'note': note, 'reason': reason})
    return {'leads': leads, 'due': due, 'to_fix': to_fix, 'lead_owners': owners}
