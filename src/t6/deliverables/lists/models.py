"""Typed inputs and outputs of the `list` verbs (spec #739). Only pydantic models, so `t6.verbs` can import them at load time.

`chat` and `message` on a write name the Telegram command message Sixto reacts 👍 to once the verb is done. A caller that
is not a chat (the CLI, the panel) leaves them out.
"""
from __future__ import annotations

from pydantic import BaseModel

__all__ = [
    "ListAddInput", "ListCloseInput", "ListCopyInput", "ListHistoryInput", "ListHistoryOutput", "ListHistoryRow", "ListImportInput", "ListIndexRow", "ListListsInput", "ListListsOutput",
    "ListMakeInput", "ListOutput", "ListOwnerInput", "ListTickInput", "ListTimelineInput", "ListSyncInput", "ListUpInput",
]


class ListMakeInput(BaseModel):
    text: str
    """The command body: the first line is `CODE name` (or just a name), the lines under it are the items."""
    project: str | None = None
    deliverable: str | None = None
    chat: int | None = None
    topic: int | None = None
    message: int | None = None
    idempotency_key: str | None = None


class ListAddInput(BaseModel):
    list_id: str
    text: str
    chat: int | None = None
    message: int | None = None
    idempotency_key: str | None = None


class ListTickInput(BaseModel):
    list_id: str
    numbers: list[int]
    chat: int | None = None
    message: int | None = None
    idempotency_key: str | None = None


class ListOwnerInput(BaseModel):
    list_id: str
    owner: str
    """The Person (t6n_ ID) who becomes the owner."""
    chat: int | None = None
    message: int | None = None
    idempotency_key: str | None = None


class ListCloseInput(BaseModel):
    list_id: str
    chat: int | None = None
    message: int | None = None
    idempotency_key: str | None = None


class ListCopyInput(BaseModel):
    list_id: str
    """A closed list. The new list gets its unticked items."""
    chat: int | None = None
    topic: int | None = None
    message: int | None = None
    idempotency_key: str | None = None


class ListUpInput(BaseModel):
    list_id: str
    chat: int
    """The chat that gets the fresh copy."""
    topic: int | None = None
    message: int | None = None
    idempotency_key: str | None = None


class ListImportInput(BaseModel):
    list_id: str
    read: str
    """The `/tl` read: the timeline and its markers as the T6 agent returned them."""
    color: str
    """The marker color to import (`Cyan`), as the color button showed it."""
    idempotency_key: str | None = None


class ListTimelineInput(BaseModel):
    """`list detach`: the list whose attached Timelines are let go."""

    list_id: str
    chat: int | None = None
    message: int | None = None
    idempotency_key: str | None = None


class ListSyncInput(ListTimelineInput):
    """`list sync` and `list resync`: the list whose attached Timelines are re-read."""

    host: str | None = None
    """The Mac to read on, one of the `choices` of a `NeedsPerson`; unset picks the one Mac with the Project open."""


class ListOutput(BaseModel):
    list_id: str
    revision: int
    changed: list[int]
    deliverable_id: str | None = None
    code: str | None = None
    copy_id: int | None = None
    """`list up`: the new copy's row id."""
    moved: list[int] = []
    """`list up`: the copies in that chat and topic that now say "Moved ↓"."""


class ListHistoryInput(BaseModel):
    list_id: str


class ListHistoryRow(BaseModel):
    id: int
    action: str
    actor: str
    """The Person (t6n_ ID) who did it."""
    at: float
    """Unix seconds."""
    item_number: int | None = None
    detail: str | None = None
    item_text: str | None = None
    source: str | None = None
    """`typed` or `timeline`, for a row about an item."""


class ListHistoryOutput(BaseModel):
    list_id: str
    rows: list[ListHistoryRow]
    """Every action on the list, oldest first."""


class ListListsInput(BaseModel):
    project: str
    """The Project's T6 ID or code."""
    word: str = ''
    """Part of the list name, or of the Deliverable code or episode, case ignored."""
    limit: int | None = None


class ListIndexRow(BaseModel):
    list_id: str
    code: str
    episode: str | None = None
    name: str
    ticked: int
    total: int
    touched_at: float
    ticks_today: int
    last_tick_at: float | None = None


class ListListsOutput(BaseModel):
    project: str
    lists: list[ListIndexRow]
    """The open lists, most recently touched first."""
