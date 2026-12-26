"""What the question cards read from Notion (#985): staff names, the Lead Owners of the open Leads and the Project Types in use."""
from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from datetime import date

from t6.domain import Project
from t6.integrations.notion import named
from t6.integrations.notion.generated import ProjectsRow
from t6.integrations.notion.reads import ContactReader
from t6.integrations.notion.source import NotionSource
from t6.persons.person import People
from t6.studios.leads import open_leads

OWNERS_SHOWN = 5


def staff(people: People, notion: NotionSource, contacts_source: str) -> dict[str, tuple[str, str]]:
    """Each active staff Person with a Contact page: Person ID to (page ID, name). Only they can be a Lead Owner."""
    found = {}
    for contact in ContactReader(notion, contacts_source).list():
        person = people.registry.bound_entity('notion', contact.page_id)
        if person is not None and contact.name and people.authorize(person, 'staff') is None:
            found[person] = (contact.page_id, contact.name)
    return found


def owners(people: People, names: dict[str, tuple[str, str]], projects: Sequence[Project], today: date) -> list[tuple[str, str]]:
    """(Contact page ID, name) of the people who own open Leads, most first, at most five."""
    counts = Counter(person for lead in open_leads(people.registry, projects, {}, {}, today) for person in lead.owner_ids if person in names)
    return [names[person] for person in sorted(counts, key=lambda person: (-counts[person], names[person][1]))[:OWNERS_SHOWN]]


def project_types(notion: NotionSource, projects_source: str, projects: Sequence[Project]) -> list[tuple[str, str]]:
    """(option ID, name) of every live Project Type, the most used first."""
    live = named.find_live(notion.retrieve_data_source(projects_source).get('properties') or {}, str(ProjectsRow.notion_id('project_type')))
    used = Counter(project.project_type for project in projects if project.project_type)
    found = [(str(option['id']), str(option['name'])) for option in named.live_options(live or {})]
    return sorted(found, key=lambda option: -used[option[1]])
