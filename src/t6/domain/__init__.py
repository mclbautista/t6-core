"""T6 domain entities. Pure data: nothing here does I/O.

Entities stored as Notion rows are identified by their Notion page ID, except
a Project, which is identified by its T6 Project ID once registered. Two
instances with the same identity are the same entity, whatever their other
fields say, so a row read again compares equal to the row read earlier.
Relations to other rows are held as page IDs (for example
`Deliverable.project_id`). Links to objects in other tools are ExternalRefs.
Tool events and the jobs they trigger are in `t6.domain.events`, re-exported here.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from datetime import date
from enum import StrEnum

from t6.domain.events import (
    Event,
    EventSource,
    FrameioCommentCreated,
    Job,
    JobKind,
    JsonValue,
    ProjectStatusChanged,
)

__all__ = [
    "FULL_POST",
    "SERIES_PROJECT_TYPES",
    "Camera",
    "Contact",
    "CrmStage",
    "ProductionStage",
    "Deliverable",
    "Department",
    "Episode",
    "Event",
    "EventSource",
    "ExternalRef",
    "FrameioCommentCreated",
    "Job",
    "JobKind",
    "JobOrder",
    "JobOrderStatus",
    "JsonValue",
    "LeadType",
    "LostReason",
    "Machine",
    "MeetingNote",
    "Ring",
    "NotionEntity",
    "Project",
    "ProjectStatusChanged",
    "Service",
    "Studio",
]

SERIES_PROJECT_TYPES: frozenset[str] = frozenset(
    {
        "Serial TV",
        "Serial TV - Color",
        "Streamer Originals Series",
        "Limited Series",
        "Limited Documentary Series",
    }
)
"""Project Types that have Episodes. Every other type, Film included, has none."""


def _require(value: str, name: str) -> None:
    if not value.strip():
        raise ValueError(f"{name} must not be blank")


def _blank_to_none(value: str | None) -> str | None:
    if value is None or not value.strip():
        return None
    return value


@dataclass(frozen=True, slots=True, kw_only=True)
class ExternalRef:
    """A pointer from a T6 entity to an object in another tool.

    Mirrors one External Links row. The object is identified by system, kind
    and external ID. The URL and the internal ID are carried, but neither is
    part of the identity: a URL can change, and the internal ID is the tool's
    own key for the object (for example the project server's project ID).
    """

    system: str
    kind: str
    external_id: str
    url: str | None = field(default=None, compare=False)
    internal_id: str | None = field(default=None, compare=False)

    def __post_init__(self) -> None:
        _require(self.system, "system")
        _require(self.kind, "kind")
        _require(self.external_id, "external_id")
        object.__setattr__(self, "internal_id", _blank_to_none(self.internal_id))


@dataclass(frozen=True, slots=True, kw_only=True)
class NotionEntity:
    """Shared shape of every entity stored as a Notion row."""

    page_id: str
    name: str = field(compare=False)
    external_refs: tuple[ExternalRef, ...] = field(default=(), compare=False)

    def __post_init__(self) -> None:
        _require(self.page_id, "page_id")


@dataclass(frozen=True, slots=True, kw_only=True)
class Episode:
    """One episode of a series Project, numbered from 1."""

    project_id: str
    number: int


@dataclass(frozen=True, slots=True, kw_only=True, eq=False)
class Project(NotionEntity):
    """A client show. Identity: T6 Project ID. Human key: Project Code.

    `t6_id` is the T6 Project ID from the Project registry (`t6.projects.registry`).
    Two Projects with a T6 ID are the same Project when the IDs match, whatever
    their page IDs say: a replacement Notion page keeps the Project. A Project
    not yet registered has no T6 ID and is identified by its page ID. `key` is
    that identity in either form, and equality is on `key`. A Project read
    before registration is therefore a different value from the same Project
    read after it: compare through `t6.projects.registry.ProjectRefs.same`.
    """

    t6_id: str | None = field(default=None, compare=False)
    rotation: str | None = field(default=None, compare=False)
    """`in`, `out` or `unclassified`, from the registry. `None` when it is not known."""
    project_roles: tuple[dict[str, str], ...] = field(default=(), compare=False)
    project_code: str | None = field(default=None, compare=False)
    notion_project_code: str | None = field(default=None, compare=False)
    """The Project Code as the Notion property shows it; `project_code` is the registry's once the Project is registered."""
    project_type: str | None = field(default=None, compare=False)
    eps: int | None = field(default=None, compare=False)
    status: str | None = field(default=None, compare=False)
    studio_id: str | None = field(default=None, compare=False)
    stage: str | None = field(default=None, compare=False)
    health: str | None = field(default=None, compare=False)
    project_health: str | None = field(default=None, compare=False)
    playdate: dt.date | dt.datetime | None = field(default=None, compare=False)
    submission_deadline: dt.date | dt.datetime | None = field(default=None, compare=False)
    archival_deadline: dt.date | dt.datetime | None = field(default=None, compare=False)
    playdate_end: dt.date | dt.datetime | None = field(default=None, compare=False)
    submission_deadline_end: dt.date | dt.datetime | None = field(default=None, compare=False)
    archival_deadline_end: dt.date | dt.datetime | None = field(default=None, compare=False)
    pm_notes: str | None = field(default=None, compare=False)
    tech_notes: str | None = field(default=None, compare=False)
    has_post_supe: str | None = field(default=None, compare=False)
    editor_ids: tuple[str, ...] = field(default=(), compare=False)
    assistant_editor_ids: tuple[str, ...] = field(default=(), compare=False)
    online_editor_ids: tuple[str, ...] = field(default=(), compare=False)
    colorist_ids: tuple[str, ...] = field(default=(), compare=False)
    sound_tech_ids: tuple[str, ...] = field(default=(), compare=False)
    post_coordinator_ids: tuple[str, ...] = field(default=(), compare=False)
    director_ids: tuple[str, ...] = field(default=(), compare=False)
    cinematographer_ids: tuple[str, ...] = field(default=(), compare=False)
    prod_coor_supe_ids: tuple[str, ...] = field(default=(), compare=False)
    lead_owner_ids: tuple[str, ...] = field(default=(), compare=False)
    delegate_producer_ids: tuple[str, ...] = field(default=(), compare=False)
    line_producer_ids: tuple[str, ...] = field(default=(), compare=False)
    last_edited: dt.datetime | None = field(default=None, compare=False)
    """When Notion last saved the page, as Notion reports it."""

    def __post_init__(self) -> None:
        NotionEntity.__post_init__(self)
        object.__setattr__(self, "t6_id", _blank_to_none(self.t6_id))
        object.__setattr__(self, "rotation", _blank_to_none(self.rotation))
        object.__setattr__(self, "project_code", _blank_to_none(self.project_code))
        if self.eps is not None and self.eps < 0:
            raise ValueError(f"eps must be zero or more, got {self.eps}")

    @property
    def key(self) -> str:
        """The T6 Project ID once the Project is registered, otherwise its page ID."""
        return self.t6_id or self.page_id

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Project):
            return NotImplemented
        return self.key == other.key

    def __hash__(self) -> int:
        return hash(self.key)

    @property
    def is_series(self) -> bool:
        return self.project_type in SERIES_PROJECT_TYPES

    @property
    def episodes(self) -> tuple[Episode, ...]:
        """Episodes derived from `Eps`. Empty for non-series Project Types."""
        if not self.is_series:
            return ()
        return tuple(
            Episode(project_id=self.key, number=n) for n in range(1, (self.eps or 0) + 1)
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class Deliverable(NotionEntity):
    """Something a Project owes its client."""

    project_id: str | None = field(default=None, compare=False)
    due: date | None = field(default=None, compare=False)
    status: str | None = field(default=None, compare=False)
    deliverable_class: str | None = field(default=None, compare=False)
    playdate: dt.date | dt.datetime | None = field(default=None, compare=False)


class CrmStage(StrEnum):
    """The CRM stages of a Lead. Each value is the stage's label in the Notion Project Status.

    `t6.integrations.notion.named` keys them by Notion option ID, so a renamed option is still found.
    """

    LEADS = "Leads"
    NEGOTIATIONS = "Negotiations"
    PROPOSAL_MADE = "Proposal Made"
    ONBOARDING = "Onboarding"
    LOST = "Lost"


class ProductionStage(StrEnum):
    """The values of the Notion `Stage` of a production that t6 acts on (#991). Not a CRM stage.

    Each makes the picture lock bill due: Locked, and every later one in case Locked was skipped.
    """

    LOCKED = "Locked"
    ONLINE = "Online"
    QUALITY_CONTROL = "Quality Control"
    MASTERING = "Mastering"
    FESTIVAL_ROUNDS = "Festival Rounds"
    ARCHIVING = "Archiving"
    WAITING_FOR_PAYMENT = "Waiting for Payment"
    FOR_DRIVES_TURNOVER = "For Drives Turnover"


class LeadType(StrEnum):
    """Where a Lead came from. Each value is the option's label in the Notion Lead Type."""

    REFERRAL = "Referral"
    REPEAT_CLIENT = "Repeat client"
    BID_INVITE = "Bid invite"
    INBOUND = "Inbound"
    FESTIVAL_OR_MARKET = "Festival or market"
    OTHER = "Other"


class LostReason(StrEnum):
    """Why a Lead was lost. Each value is the option's label in the Notion Lost Reason."""

    WENT_QUIET = "Went quiet"
    WENT_TO_ANOTHER_POST_HOUSE = "Went to another post house"
    PRICE = "Price"
    TIMING = "Timing"
    PROJECT_CANCELLED = "Project cancelled"
    OTHER = "Other"


class Service(StrEnum):
    """A service T6 sells, in the studio's order. Each value is the option's label in the Notion `Main T6 Services `."""

    PROXIES = "Proxies"
    OFFLINE_PREP = "Offline Prep"
    OFFLINE_EDIT = "Offline Edit"
    ONLINE = "Online"
    GRADING = "Grading"
    SOUND_POST = "Sound Post"
    TITLES = "Titles"
    MASTERING = "Mastering"
    VFX = "VFX"
    DCP = "DCP"
    KDM = "KDM"
    OFFLINE_ROOM_ONLY = "Offline room only"
    ONLINE_ROOM_ONLY = "Online room only"
    GRADING_ROOM_ONLY = "Grading room only"
    SOUND_ROOM_ONLY = "Sound room only"
    TRAILER = "Trailer"
    TEASER = "Teaser"
    IMF = "IMF"
    SUBTITLE_ENCODING = "Subtitle Encoding"
    LIVE_SOUND_RECORDING = "Live Sound Recording"
    MUSIC = "Music"
    DIT = "DIT"
    POST_SUPERVISION = "Post Supervision"
    PROMO_EDITOR = "Promo Editor"


FULL_POST: tuple[Service, ...] = tuple(Service)[:8]
"""What "Full post" stands for, Proxies to Mastering. It is never a stored value."""


class JobOrderStatus(StrEnum):
    """The Job Order statuses T6 knows. Each value is the status's label in Notion.

    `t6.integrations.notion.named` keys them by Notion option ID, so a status renamed in
    Notion is still found. A status that is not listed here reads as its plain
    name, a `str`.
    """

    ON_HOLD = "On Hold"
    NEEDS_INTAKE_REVIEW = "Needs Intake Review"
    PENDING = "Pending"
    IN_PROGRESS = "In progress"
    NEEDS_COMPLETION_REVIEW = "Needs Completion Review"
    DONE = "Done"
    CANCELLED = "Cancelled"


class Department(StrEnum):
    """The departments T6 knows, by their Notion option label. `MISC` is not a department.

    Notion's own options are the truth (a department added there reads as its plain
    name, a `str`). Display order and aliases are not part of this class.
    """

    TOC = "TOC"
    AE = "AE"
    OE = "OE"
    COOR = "COOR"
    COLOR = "COLOR"
    VFX = "VFX"
    SOUND = "SOUND"
    ADMIN = "ADMIN"


@dataclass(frozen=True, slots=True, kw_only=True)
class JobOrder(NotionEntity):
    """A unit of work on a Project, raised for a department.

    Carries every Job Orders field the apps use, named in studio terms; the
    mapping to Notion is in `t6.integrations.notion.job_orders`. `name` is the JO's name.
    Relations are page IDs. `health` is computed by Notion and is read only.
    `source_text` is the page body, kept as blocks in Notion. `status` and
    `department` are a `JobOrderStatus` or `Department` when the value is a
    known one, otherwise the plain option name.
    """

    number: str | None = field(default=None, compare=False)
    department: str | None = field(default=None, compare=False)
    date: dt.date | dt.datetime | None = field(default=None, compare=False)
    deadline: dt.date | dt.datetime | None = field(default=None, compare=False)
    title: str | None = field(default=None, compare=False)
    subtitle: str | None = field(default=None, compare=False)
    task: str | None = field(default=None, compare=False)
    purpose: str | None = field(default=None, compare=False)
    source: str | None = field(default=None, compare=False)
    platform: str | None = field(default=None, compare=False)
    link_settings: str | None = field(default=None, compare=False)
    watermark: str | None = field(default=None, compare=False)
    mode_of_transfer: str | None = field(default=None, compare=False)
    blocker: str | None = field(default=None, compare=False)
    pending: str | None = field(default=None, compare=False)
    notes: str | None = field(default=None, compare=False)
    watchdog_notes: str | None = field(default=None, compare=False)
    telegram_key: str | None = field(default=None, compare=False)
    status: str | None = field(default=None, compare=False)
    health: str | None = field(default=None, compare=False)
    project_id: str | None = field(default=None, compare=False)
    project_ids: tuple[str, ...] = field(default=(), compare=False)
    assigned_ids: tuple[str, ...] = field(default=(), compare=False)
    cc_ids: tuple[str, ...] = field(default=(), compare=False)
    coordinator_ids: tuple[str, ...] = field(default=(), compare=False)
    deliverable_ids: tuple[str, ...] = field(default=(), compare=False)
    source_text: str | None = field(default=None, compare=False)
    last_edited: dt.datetime | None = field(default=None, compare=False)
    """When Notion last saved the page, as Notion reports it."""


@dataclass(frozen=True, slots=True, kw_only=True)
class Studio(NotionEntity):
    """A client company. `aliases` mirrors the Notion `Aliases` property."""

    aliases: tuple[str, ...] = field(default=(), compare=False)


@dataclass(frozen=True, slots=True, kw_only=True)
class Contact(NotionEntity):
    """A person T6 works with."""

    studio_id: str | None = field(default=None, compare=False)
    email: str | None = field(default=None, compare=False)
    telegram_handle: str | None = field(default=None, compare=False)
    telegram_user_id: int | None = field(default=None, compare=False)
    aliases: tuple[str, ...] = field(default=(), compare=False)
    end_of_shift: dt.time | None = field(default=None, compare=False)
    """When the person's shift ends, a time of day. `None` means flexible: no fixed end."""
    last_edited: dt.datetime | None = field(default=None, compare=False)
    """When Notion last saved the page, as Notion reports it."""


@dataclass(frozen=True, slots=True, kw_only=True)
class MeetingNote(NotionEntity):
    """A Meeting Notes page. `name` is the title. The body is read with `t6.integrations.notion.meeting_notes`."""

    meeting_date: dt.date | dt.datetime | None = field(default=None, compare=False)
    project_ids: tuple[str, ...] = field(default=(), compare=False)
    attendee_ids: tuple[str, ...] = field(default=(), compare=False)
    """Notion user IDs of the Team Attendees, in Notion's order."""
    attendee_names: tuple[str, ...] = field(default=(), compare=False)
    """Names of the Team Attendees, in the same order as `attendee_ids`. Blank where Notion gives none."""
    ready_to_send: bool = field(default=False, compare=False)
    sent_at: dt.date | dt.datetime | None = field(default=None, compare=False)
    last_edited: dt.datetime | None = field(default=None, compare=False)


class Ring(StrEnum):
    """The fleet rings, by their Notion option label. A Mac in a ring gets software promoted to it."""

    TESTING = "testing"
    PILOT = "pilot"
    PRODUCTION = "production"


@dataclass(frozen=True, slots=True, kw_only=True)
class Machine(NotionEntity):
    """A computer in the fleet. Edit and color suites are called Bays.

    `ring` is a `Ring` when the value is a known one, else the plain option name.
    `last_check_in` is when Munki last checked in on the machine.
    """

    hostname: str | None = field(default=None, compare=False)
    serial_number: str | None = field(default=None, compare=False)
    lan_ip: str | None = field(default=None, compare=False)
    os_version: str | None = field(default=None, compare=False)
    munki_manifest: str | None = field(default=None, compare=False)
    ring: Ring | str | None = field(default=None, compare=False)
    munki_client_version: str | None = field(default=None, compare=False)
    last_check_in: dt.date | dt.datetime | None = field(default=None, compare=False)


@dataclass(frozen=True, slots=True, kw_only=True)
class Camera(NotionEntity):
    """A camera model, used by the OCF Drive Planner."""

    tags: tuple[str, ...] = field(default=(), compare=False)
