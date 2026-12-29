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
from t6.projects.registry.core import normalize_page_id
from t6.studios.leads import open_leads

OWNERS_SHOWN = 5


def staff(people: People, notion: NotionSource, contacts_source: str) -> dict[str, tuple[str, str]]:
    """Each active staff Person with a Contact page: Person ID to (page ID, name). Only they can be a Lead Owner.

    A page that a newer one replaced is passed over, because the page ID is what gets written.
    """
    with people.registry._transaction() as db:
        in_use = {row[0] for row in db.execute("SELECT page_id FROM bindings WHERE system = 'notion' AND active = 1")}
    found = {}
    for contact in ContactReader(notion, contacts_source).list():
        person = people.registry.bound_entity('notion', contact.page_id)
        if normalize_page_id(contact.page_id) in in_use and person is not None and contact.name and people.authorize(person, 'staff') is None:
            found[person] = (contact.page_id, contact.name)
    return found


def contact_in_use(people: People, page_id: str) -> str:
    """The Contact page now used for the Person of this one, which a newer page may have replaced since it was offered."""
    with people.registry._transaction() as db:
        row = db.execute("SELECT now.page_id FROM bindings AS offered JOIN bindings AS now USING (system, project_id) "
                         "WHERE offered.system = 'notion' AND offered.page_id = ? AND now.active = 1", (normalize_page_id(page_id),)).fetchone()
    return page_id if row is None or row[0] == normalize_page_id(page_id) else str(row[0])


def owners(people: People, names: dict[str, tuple[str, str]], projects: Sequence[Project], today: date) -> list[tuple[str, str]]:
    """(Contact page ID, name) of the people who own open Leads, most first, at most five."""
    counts = Counter(person for lead in open_leads(people.registry, projects, {}, {}, today) for person in lead.owner_ids if person in names)
    return [names[person] for person in sorted(counts, key=lambda person: (-counts[person], names[person][1]))[:OWNERS_SHOWN]]


def project_types(notion: NotionSource, projects_source: str, used: Sequence[str]) -> list[tuple[str, str]]:
    """(option ID, name) of every live Project Type, the most used first. `used` holds the option ID of each Project that has one."""
    live = named.find_live(notion.retrieve_data_source(projects_source).get('properties') or {}, str(ProjectsRow.notion_id('project_type')))
    counts = Counter(used)
    found = [(str(option['id']), str(option['name'])) for option in named.live_options(live or {})]
    return sorted(found, key=lambda option: -counts[option[0]])
