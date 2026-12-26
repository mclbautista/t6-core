"""Show registry-owned Project values in Notion, and reconcile Notion with the registry.

Two job handlers for the main worker (needs the `notion` extra):

- `registry.sync`: a Project changed in the registry. Write its *current*
  state to its active Notion page, whatever revision the job was queued for,
  so an old or repeated job can never put old values back.
- `notion.page_changed`: Notion says a page changed. Read the page as it is
  now and tell the registry what it shows. The registry decides what that
  means; this handler registers nothing and changes no Project.

Both read current state and are safe to run twice or out of order.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Final
from urllib.parse import unquote

from t6.domain.events import JobKind, JsonValue
from t6.integrations.notion import codec
from t6.integrations.notion.named import live_option_name
from t6.integrations.notion.errors import NotionError
from t6.integrations.notion.editor import editor as notion_editor
from t6.integrations.notion.models import ProjectsProperties
from t6.integrations.notion.generated import ProjectsRow
from t6.integrations.notion.source import NotionSource, as_source
from t6.integrations.notion.sync import NotionClient
from t6.projects.registry import normalize_page_id
from t6.apps.worker.client import WorkerJob
from t6.apps.worker.registry import RegistryClient
from t6.apps.worker.runner import Handler, Refused
from t6.studios.moves import status_of

JSON = dict[str, Any]

T6_ID: Final = "T6 ID"  # rich_text
ROTATION: Final = "Rotation"  # select
"""Projection properties on the Projects data source, beside `Project Code`.
The registry owns their values: an edit in Notion is put back."""

__all__ = ["ROTATION", "T6_ID", "ProjectProjection"]


class ProjectProjection:
    def __init__(
        self,
        notion: NotionSource | NotionClient,
        registry: RegistryClient,
        projects_data_source_id: str,
        offer: Callable[[str, str], None] | None = None,
    ) -> None:
        self._offer = offer
        self._notion = as_source(notion)
        self._registry = registry
        self._projects = normalize_page_id(projects_data_source_id)

    def handlers(self) -> dict[str, Handler]:
        return {JobKind.REGISTRY_SYNC.value: self.sync, JobKind.NOTION_PAGE_CHANGED.value: self.reconcile, 'project.status_sync': self.sync_status}

    def sync_status(self, job: WorkerJob) -> JsonValue:
        if 'crm_intent_id' in job.payload:
            return self._write_move_status(int(str(job.payload['crm_intent_id'])))
        intent_id = int(str(job.payload['intent_id']))
        state = self._registry.status_sync_state(intent_id)
        if state is None or state['done']:
            return {'skipped': 'completed or missing intent'}
        page = state['page_id']
        if page and state['held'] == state['current_held']:
            before = ProjectsRow.from_page(self._notion.retrieve_page(page, freshness='live')).status
            allowed = self._registry.projection(page, {'project_status': before}).get('allowed', {})
            if not allowed.get('project_status'):
                raise ValueError('Project Status changed in Notion; reconcile before projecting')
            wanted = 'Archived' if state['held'] == 2 else 'Standby' if state['held'] else 'In-Progress'
            try:
                status = live_option_name(self._notion.retrieve_data_source(self._projects, freshness='live'), ProjectsRow.notion_id('status') or 'Status', wanted)
            except ValueError as error:
                raise Refused(str(error)) from error
            self._notion.update_page(page, {'properties': {ProjectsRow.notion_id('status'): {'select': {'name': status}}}})
            self._registry.projection(page, {'project_status': status}, record=True)
        self._registry.report_status_sync(intent_id)
        return {'project_id': state['project_id']}

    def _write_move_status(self, intent_id: int) -> JsonValue:
        """Set the Status a move in t6 asked for, by option ID, unless somebody changed it in Notion meanwhile (#982)."""
        state = self._registry.crm_status_state(intent_id)
        if state is None:
            return {'skipped': 'nothing waits'}
        page_id, target = state['page_id'], state['target']
        if page_id is None:  # the Project lost its page: there is nothing to write
            self._registry.report_crm_status(state['project_id'], state['intent'], replaced=False, status_id=None, status_name=None)
            return {'skipped': 'no page'}
        page = self._notion.retrieve_page(page_id, freshness='live')
        status_id, status_name = status_of(page)
        replaced = status_id != target and status_id not in state['ours']
        if not replaced:
            if status_id != target:
                option = None if target is None else {'id': target}
                status_id, status_name = status_of(self._notion.update_page(page_id, {'properties': {ProjectsRow.notion_id('status'): {'select': option}}}))
            # The written Status is the baseline, so the page-changed job for this write adds nothing.
            self._registry.projection(page_id, {'project_status': status_name}, record=True)
        editor_id = (page.get('last_edited_by') or {}).get('id') if replaced else None
        self._registry.report_crm_status(state['project_id'], state['intent'], replaced=replaced, status_id=status_id, status_name=status_name,
                                         editor_id=editor_id)
        return {'project_id': state['project_id'], 'replaced': replaced}

    def sync(self, job: WorkerJob) -> JsonValue:
        project_id = str(job.payload["project_id"])
        project = self._registry.project(project_id)
        if project is None:
            return {"skipped": "no such project"}
        revision = int(project["revision"])
        page = next((b["page_id"] for b in project["bindings"] if b["status"] == "active"), None)
        if page is None:
            self._registry.report_sync(project_id, revision, ok=True)
            return {"synced": revision, "page": None}
        body = {
            "properties": {
                T6_ID: {"rich_text": [{"text": {"content": project["id"]}}]},
                ProjectsProperties.PROJECT_CODE: {"select": {"name": project["code"]} if project["code"] else None},
                ROTATION: {"select": {"name": project["rotation"]}},
            }
        }
        try:
            before = self._notion.retrieve_page(page, freshness="live")
            if _gone(before):
                raise NotionError(404, "object_not_found", "the page is in the trash")
            self._notion.update_page(page, body)
        except NotionError as error:
            if error.status == 404:
                self._registry.observed(page, available=False)
                self._registry.report_sync(project_id, revision, ok=False, detail="page unavailable", final=True)
                return {"unavailable": page}
            self._registry.report_sync(project_id, revision, ok=False, detail=error.code, attempt=job.attempt)
            raise
        self._registry.projection(page, {'t6_id': str(project['id']), 'code': project['code'], 'rotation': project['rotation']}, record=True)
        status = ProjectsRow.from_page(before).status
        # Initialize the status baseline only if none has been observed yet.
        health = ProjectsRow.from_page(before).health
        self._registry.projection(page, {'project_status': status, 'project_health': health}, initialize=True)
        self._registry.report_sync(project_id, revision, ok=True)
        return {"synced": revision, "page": page}

    def _page_name(self, page_id: str) -> str:
        """A related Contact or Studio page's title, never its ID."""
        try:
            related = self._notion.retrieve_page(page_id)
        except NotionError as error:
            if error.status != 404:
                raise
            return '(unavailable)'
        title = next((p for p in (related.get('properties') or {}).values() if p.get('type') == 'title'), None)
        return (codec.title(title) or '').strip() or '(untitled)'

    def reconcile(self, job: WorkerJob) -> JsonValue:
        page_id = str(job.payload["page_id"])
        try:
            page = self._notion.retrieve_page(page_id, freshness="live")
        except NotionError as error:
            if error.status != 404:
                raise
            return {"outcome": self._registry.observed(page_id, available=False)}
        if _gone(page):
            return {"outcome": self._registry.observed(page_id, available=False)}
        parent = page.get("parent") or {}
        if normalize_page_id(str(parent.get("data_source_id", ""))) != self._projects:
            return {"outcome": "not_a_project_page"}
        properties: JSON = page.get("properties") or {}
        shown = {
            "t6_id": codec.rich_text(properties.get(T6_ID)),
            "code": codec.select(properties.get(ProjectsProperties.PROJECT_CODE)),
            "rotation": codec.select(properties.get(ROTATION)),
        }
        editor, editor_id = notion_editor(self._notion, job)
        updated = job.payload.get("updated_properties")
        changed = None
        if isinstance(updated, list) and updated:
            changed = [key for key, name in (("t6_id", T6_ID), ("code", ProjectsProperties.PROJECT_CODE), ("rotation", ROTATION))
                       if any(unquote(str(item)) in (name, unquote(str((properties.get(name) or {}).get("id", "")))) for item in updated)]
        outcome = self._registry.observed(page_id, available=True, shown=shown, editor=editor, changed=changed, editor_id=editor_id)
        if outcome != 'unbound':
            from datetime import datetime
            from t6.domain.studio_time import MANILA
            row = ProjectsRow.from_page(page)
            def day(value: Any) -> str | None:
                if isinstance(value, datetime):
                    value = value.astimezone(MANILA).date() if value.tzinfo else value.date()
                return value.isoformat() if value else None
            self._registry.observe_project_dates(page_id, {name: day(getattr(row, name)) for name in ('playdate', 'submission_deadline', 'archival_deadline')}, list(row.t6_post_coordinator))
        for field in ('status', 'health'):
            prop_id = ProjectsRow.notion_id(field)
            prop: JSON = next((p for p in properties.values() if unquote(str(p.get('id', ''))) == unquote(str(prop_id))), {})
            if outcome != 'unbound' and isinstance(updated, list) and updated and any(unquote(str(item)) == unquote(str(prop_id)) for item in updated) and prop:
                self._registry.observe_project_status(page_id, codec.select(prop), editor, str(job.payload.get('event_id') or job.dedupe_key), editor_id, field, (prop.get('select') or {}).get('id'))
        stage_id = unquote(str(ProjectsRow.notion_id('stage')))
        if outcome != 'unbound' and isinstance(updated, list) and any(unquote(str(item)) == stage_id for item in updated):
            stage: JSON = next((p for p in properties.values() if unquote(str(p.get('id', ''))) == stage_id), {})
            if stage:
                self._registry.observe_production_stage(page_id, stage.get('select'), editor, str(job.payload.get('event_id') or job.dedupe_key),
                                                        editor_id)
        if outcome != 'unbound' and isinstance(updated, list) and updated:
            row = ProjectsRow.from_page(page)
            event = str(job.payload.get('event_id') or job.dedupe_key)
            for field, label in CRM_RELATIONS:
                if any(unquote(str(item)) == unquote(str(ProjectsRow.notion_id(field))) for item in updated):
                    names = [self._page_name(related) for related in getattr(row, field)]
                    self._registry.observe_crm_edit(page_id, label, names, editor, event)
        if outcome == "unbound" and job.payload.get("event_type") == "page.created":
            return {"outcome": self._register_lead(job, page)}
        if outcome == "unbound" and self._offer is not None:
            heading = next((p for p in properties.values() if p.get("type") == "title"), None)
            self._offer(page_id, codec.title(heading) or "")
        return {"outcome": outcome}

    def _register_lead(self, job: WorkerJob, page: JSON) -> str:
        """A new Projects page is a Lead: register it, and give a blank Status the value Leads."""
        page_id = str(job.payload["page_id"])
        row = ProjectsRow.from_page(page)
        status = row.status
        option_id = ((page.get("properties") or {}).get(ProjectsProperties.STATUS) or {}).get("select", {}).get("id") if status else None
        refusal: Refused | None = None
        if not status:
            try:
                status = live_option_name(self._notion.retrieve_data_source(self._projects, freshness="live"), ProjectsRow.notion_id("status") or "Status", "Leads")
                self._notion.update_page(page_id, {"properties": {ProjectsRow.notion_id("status"): {"select": {"name": status}}}})
            except ValueError as error:
                status, refusal = None, Refused(str(error))
        relations = {label: [self._page_name(related) for related in getattr(row, field)] for field, label in CRM_RELATIONS if getattr(row, field)}
        outcome = self._registry.register_created_page(page_id, str(job.payload.get("event_id") or job.dedupe_key), status, option_id, relations)
        if refusal is not None:
            raise refusal  # registered, but the Status default failed: show the job as failed
        return outcome


CRM_RELATIONS: Final = (('lead_owner', 'Lead Owner'), ('delegate_producer', 'Delegate Producer'), ('line_producer', 'Line Producer'),
                         ('prod_coor_supe', 'Prod Coor/Supe'), ('studio', 'Studio'))
"""The Lead relations whose edits go to the CRM Sheet History tab (#713), as `ProjectsRow` field and History label."""


def _gone(page: JSON) -> bool:
    return bool(page.get("in_trash") or page.get("archived"))
