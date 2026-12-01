"""The `t6 vfxprep` verb group: models, handlers and catalogue entries, kept apart from `t6.verbs` (spec #771).

`t6.verbs` registers the group in one line (`VERBS = (*VERBS, *entries(Verb))`, after its own entries). Nothing here imports `t6.verbs`
at module level, because `t6.verbs` imports this module while it loads. Add a verb with its models and handler below, and one row in
`entries`. The CLI flags come from the input model's fields (see `add_parsers`), so no parser code is needed.
"""
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel

if TYPE_CHECKING:
    from t6.verbs import Outcome
    from t6.vfxprep import VfxPrepStore
    from t6.vfxprep_writes import VfxprepWrites

# -- models ------------------------------------------------------------------------------------------------------------------


class VfxPrepPrepareInput(BaseModel):
    deliverable: str
    show: str
    to: str | None = None
    recipient: str | None = None
    client_spec: str | None = None
    note: str | None = None
    data_sources: Path | None = None
    idempotency_key: str | None = None
    confirm: str | None = None


class VfxPrepPrepareOutput(BaseModel):
    package_id: str
    project_id: str
    action: str
    idempotency_key: str


class VfxPrepListInput(BaseModel):
    deliverable: str | None = None
    state: str | None = None


class VfxPrepPackageInput(BaseModel):
    package: str


class VfxPrepActivityInput(BaseModel):
    package: str
    limit: int | None = None


class ChecklistItemView(BaseModel):
    text: str
    kind: Literal['mise', 'pipeline', 'handoff'] = 'handoff'
    blocking: bool
    checked_by: str | None = None
    checked_at: float | None = None
    evidence: str | None = None
    automated_by: str | None = None


class GrantView(BaseModel):
    person_id: str
    expires_at: float


class VfxPrepSummary(BaseModel):
    id: str
    deliverable_id: str
    project_id: str
    state: str
    revision: int
    show: str | None
    profile_version: str | None
    spec_version: str | None
    kasado: bool
    open_items: int
    shots: int


class VfxPrepListOutput(BaseModel):
    packages: list[VfxPrepSummary]


class VfxPrepPackage(BaseModel):
    id: str
    deliverable_id: str
    project_id: str
    kind: str
    from_person: str
    to: str
    recipient: str
    note: str | None
    state: str
    reason: str | None
    revision: int
    kasado: bool
    missing: list[str]
    checklist: list[ChecklistItemView]
    spec: dict[str, Any]
    show_profile: dict[str, Any] | None
    grants: list[GrantView]


class VfxPrepGetOutput(BaseModel):
    package: VfxPrepPackage


class ChecklistCount(BaseModel):
    kind: Literal['mise', 'pipeline', 'handoff']
    done: int
    open_blocking: int
    open_advisory: int


class GateView(BaseModel):
    step: Literal['pipeline', 'handoff']
    open: bool
    rule: str | None
    items: list[str]


class VfxPrepStatusOutput(BaseModel):
    package_id: str
    state: str
    revision: int
    kasado: bool
    checklist: list[ChecklistCount]
    gates: list[GateView]
    shots: dict[str, int]
    shot_count: int
    plates: int
    grants: list[GrantView]


class PlateView(BaseModel):
    timeline_id: str
    track_name: str
    timeline_name: str
    source_clips: list[str]
    ocf: str | None
    source_in: str | None
    source_out: str | None
    resolution: str | None
    camera: str | None
    stable_key: str


class ShotView(BaseModel):
    id: str
    code: str
    category: str | None
    task: str | None
    record_in: str | None
    record_out: str | None
    marker_frame: int | None
    graphic_index: int | None
    state: str
    plates: list[PlateView]


class VfxPrepShotsOutput(BaseModel):
    package_id: str
    shots: list[ShotView]


class ActivityEntryView(BaseModel):
    at: float
    actor: str
    action: str
    summary: str


class VfxPrepActivityOutput(BaseModel):
    package_id: str
    entries: list[ActivityEntryView]


# -- writes (#788, #790): mark, nest, rename, check, undo, restore ----------------------------------------------------------------


class VfxPrepResolveWriteInput(BaseModel):
    """The inputs every Resolve-bound write shares: the Package, where Resolve runs, and a finished `resolve.plan` job of its current state."""
    package: str
    host: str
    resolve_project: str
    plan_job: int
    turnover: str
    idempotency_key: str | None = None
    confirm: str | None = None


class VfxPrepMarkInput(VfxPrepResolveWriteInput):
    shots: list[dict[str, Any]]  # a JSON file on the CLI (`--shots FILE`): the Shot fields


class VfxPrepNestInput(VfxPrepResolveWriteInput):
    shots: list[dict[str, Any]]  # as `mark`, each shot also carrying `plates`


class VfxPrepRenameInput(VfxPrepResolveWriteInput):
    sheet: str  # the CSV text of the vendor sheet


class VfxPrepRecoveryInput(VfxPrepResolveWriteInput):
    apply_job: int  # undo: the apply job to reverse; restore: the apply job whose restore point to import


class VfxPrepCheckInput(BaseModel):
    package: str
    item: str
    idempotency_key: str | None = None
    confirm: str | None = None


class VfxPrepWriteOutput(BaseModel):
    verb: str
    host: str
    resolve_project: str
    fingerprint: str
    operations: list[dict[str, Any]]
    apply_job: int


class VfxPrepCheckOutput(BaseModel):
    package_id: str


# -- handlers ----------------------------------------------------------------------------------------------------------------


def _store() -> 'VfxPrepStore':
    from t6.verbs import _people
    from t6.vfxprep import VfxPrepStore
    people = _people()
    return VfxPrepStore(people.registry, people.tokens)


def _read(call: Callable[['VfxPrepStore'], Any], wrap: Callable[[dict[str, Any]], BaseModel]) -> 'Outcome':
    from t6.verbs import Done, Refused
    found = call(_store())
    return found if isinstance(found, Refused) else Done(result=wrap(found))


def vfxprep_prepare(inputs: VfxPrepPrepareInput, open_notion: Callable[..., Any]) -> 'Outcome':
    from t6.cli import TOKEN_VARIABLE, _read_data_sources
    from t6.notion import NotionError
    from t6.notion.package_specs import PackageSpecReader
    from t6.notion.show_profiles import ShowProfileReader
    from t6.verbs import Refused, _actor, _notion_source, _verb_notion_source
    from t6.vfxprep_rules.profile import ProfileError
    import os
    store = _store()
    try:
        token = os.environ.get(TOKEN_VARIABLE)
        if inputs.data_sources is None:
            return Refused(rule='config', reason='The Package Spec and Show Profiles data sources are required (--data-sources)')
        if _notion_source.get() is None and not token:
            return Refused(rule='credentials', reason=f'set {TOKEN_VARIABLE}')
        notion = _verb_notion_source(open_notion, token or '')
        sources = _read_data_sources(inputs.data_sources)
        store.packages.specs = PackageSpecReader(notion, sources['package_specs'])
        store.packages.profiles = ShowProfileReader(notion, sources['show_profiles'])
        return store.prepare(inputs.model_dump(exclude={'idempotency_key', 'confirm', 'data_sources'}), actor=_actor.get(),
                             idempotency_key=inputs.idempotency_key, confirm=inputs.confirm)
    except (OSError, ValueError, KeyError, NotionError, ProfileError) as error:
        return Refused(rule='spec', reason=str(error))


def vfxprep_list(inputs: VfxPrepListInput, open_notion: Callable[..., Any]) -> 'Outcome':
    from t6.verbs import Done
    return Done(result=VfxPrepListOutput(packages=[VfxPrepSummary(**p) for p in _store().list(inputs.deliverable, inputs.state)]))


def vfxprep_get(inputs: VfxPrepPackageInput, open_notion: Callable[..., Any]) -> 'Outcome':
    return _read(lambda store: store.get(inputs.package), lambda found: VfxPrepGetOutput(package=VfxPrepPackage(**{
        key: found[key] for key in VfxPrepPackage.model_fields if key in found})))


def vfxprep_status(inputs: VfxPrepPackageInput, open_notion: Callable[..., Any]) -> 'Outcome':
    return _read(lambda store: store.status(inputs.package), lambda found: VfxPrepStatusOutput(**found))


def vfxprep_shots(inputs: VfxPrepPackageInput, open_notion: Callable[..., Any]) -> 'Outcome':
    return _read(lambda store: store.shots(inputs.package), lambda found: VfxPrepShotsOutput(**found))


def vfxprep_activity(inputs: VfxPrepActivityInput, open_notion: Callable[..., Any]) -> 'Outcome':
    return _read(lambda store: store.activity(inputs.package, inputs.limit), lambda found: VfxPrepActivityOutput(**found))


def _writes() -> 'VfxprepWrites':
    from t6.verbs import _people
    from t6.vfxprep_writes import VfxprepWrites
    people = _people()
    return VfxprepWrites(people.registry, people.tokens, people)


def _write(verb: str, inputs: VfxPrepResolveWriteInput) -> 'Outcome':
    from t6.verbs import _actor
    return _writes().write(verb, inputs.model_dump(exclude={'idempotency_key', 'confirm'}), actor=_actor.get(),
                           idempotency_key=inputs.idempotency_key, confirm=inputs.confirm)


def vfxprep_mark(inputs: VfxPrepMarkInput, open_notion: Callable[..., Any]) -> 'Outcome':
    return _write('mark', inputs)


def vfxprep_nest(inputs: VfxPrepNestInput, open_notion: Callable[..., Any]) -> 'Outcome':
    return _write('nest', inputs)


def vfxprep_rename(inputs: VfxPrepRenameInput, open_notion: Callable[..., Any]) -> 'Outcome':
    return _write('rename', inputs)


def vfxprep_undo(inputs: VfxPrepRecoveryInput, open_notion: Callable[..., Any]) -> 'Outcome':
    return _write('undo', inputs)


def vfxprep_restore(inputs: VfxPrepRecoveryInput, open_notion: Callable[..., Any]) -> 'Outcome':
    return _write('restore', inputs)


def vfxprep_check(inputs: VfxPrepCheckInput, open_notion: Callable[..., Any]) -> 'Outcome':
    from t6.verbs import _actor
    return _writes().check(inputs.model_dump(exclude={'idempotency_key', 'confirm'}), actor=_actor.get(),
                           idempotency_key=inputs.idempotency_key, confirm=inputs.confirm)


# -- catalogue ---------------------------------------------------------------------------------------------------------------


def entries(verb: Callable[..., Any]) -> tuple[Any, ...]:
    """The group's `Verb` rows. `verb` is `t6.verbs.Verb`."""
    return (
        verb('vfxprep', 'prepare', 'Prepare a vfx_prep Package on a Deliverable', (), VfxPrepPrepareInput, VfxPrepPrepareOutput, 'admin',
             'Owner only. The checklist comes from the Package Spec; the show profile is snapshotted. One Package per Deliverable.', vfxprep_prepare),
        verb('vfxprep', 'list', 'List vfx_prep Packages', (), VfxPrepListInput, VfxPrepListOutput, 'reader',
             'Filter by Deliverable or state.', vfxprep_list, read_only=True),
        verb('vfxprep', 'get', 'Get a vfx_prep Package', (), VfxPrepPackageInput, VfxPrepGetOutput, 'reader',
             'The checklist with kinds, the spec and show profile snapshots, and the live grants.', vfxprep_get, read_only=True),
        verb('vfxprep', 'status', 'Show the gates and counts of a vfx_prep Package', (), VfxPrepPackageInput, VfxPrepStatusOutput, 'reader',
             'Open blocking items per kind, the two gates, shot and plate counts.', vfxprep_status, read_only=True),
        verb('vfxprep', 'shots', 'List the shots and plates of a vfx_prep Package', (), VfxPrepPackageInput, VfxPrepShotsOutput, 'reader',
             'Shots in record order, each with its plates.', vfxprep_shots, read_only=True),
        verb('vfxprep', 'activity', 'Read the activity of a vfx_prep Package', (), VfxPrepActivityInput, VfxPrepActivityOutput, 'reader',
             'Newest first; includes grants, revokes and expiries.', vfxprep_activity, read_only=True),
        # The writes (#788, #790) stay together. Preview, then confirm; never MCP tools. Role `staff`: the store decides the grant (`no_grant`) and,
        # for restore, the owner (`owner_only`).
        verb('vfxprep', 'mark', 'Add the shot markers to a Resolve timeline', (), VfxPrepMarkInput, VfxPrepWriteOutput, 'staff',
             'Owner or a live vfxprep_write grant on the Package; stopped by open mise items. Queues one apply job.', vfxprep_mark),
        verb('vfxprep', 'nest', 'Nest the plates of the shots in Resolve', (), VfxPrepNestInput, VfxPrepWriteOutput, 'staff',
             'Owner or a live vfxprep_write grant on the Package; stopped by open mise items. Queues one apply job.', vfxprep_nest),
        verb('vfxprep', 'rename', 'Rename the plates from the vendor sheet', (), VfxPrepRenameInput, VfxPrepWriteOutput, 'staff',
             'Owner or a live vfxprep_write grant on the Package; matched by stable key; stopped by open mise items.', vfxprep_rename),
        verb('vfxprep', 'check', 'Tick a checklist item of a vfx_prep Package', (), VfxPrepCheckInput, VfxPrepCheckOutput, 'staff',
             'Package rules: a pipeline item waits for the mise items. No Resolve job, so no grant.', vfxprep_check),
        verb('vfxprep', 'undo', 'Reverse a finished vfxprep write', (), VfxPrepRecoveryInput, VfxPrepWriteOutput, 'staff',
             'Owner or a live grant; not stopped by the gates. Reverses only what the apply job changed.', vfxprep_undo),
        verb('vfxprep', 'restore', 'Restore a Resolve project from the backup of an apply job', (), VfxPrepRecoveryInput, VfxPrepWriteOutput, 'staff',
             'Owner only (owner_only); a grant does not reach it.', vfxprep_restore),
    )
