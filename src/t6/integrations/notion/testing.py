"""An in-memory fake Notion for tests.

FakeNotion serves the endpoints the client uses through an httpx MockTransport,
so tests run the real client code with no network:

    fake = FakeNotion()
    fake.add_data_source("ds-projects")
    page = fake.add_page("ds-projects", project_properties(name="Example Show"))
    with fake.client() as client:
        client.retrieve_page(page["id"])

`fail_next` and `time_out_next` inject errors for the next requests, and
`requests` records every request the fake received.

A data source added with properties works like Notion's: a write that names a
property the data source does not have fails with 400, and a select or
multi-select value that is not yet an option is added as an option. A status
value that is not an option fails with 400, because Notion never creates a
status option on a write. Write
bodies need no `type` keys; the fake adds them so pages read back like
Notion's. `add_snapshot_data_source` builds such a data source from the
committed schema snapshot.

Properties and options have stable IDs, as in Notion. A write may key a
property by name or by ID and set an option by `{"id": ...}` or by name, and
pages read back with each property's `id`. `rename_property` and
`rename_option` change names and keep IDs, as a rename in Notion does.
"""

from __future__ import annotations

import copy
from datetime import datetime, timezone
import json
import re
import time
import uuid
from collections.abc import Callable
from email import message_from_bytes
from email.message import Message
from dataclasses import dataclass
from typing import Any
from urllib.parse import unquote

import httpx

from t6.integrations.notion.client import NOTION_VERSION, AsyncNotionClient, RequestPacer, RetryPolicy
from t6.integrations.notion import named
from t6.integrations.notion.models import ExternalLinksProperties as xl
from t6.integrations.notion.models import ProjectsProperties as p
from t6.integrations.notion.schema import load_snapshot
from t6.integrations.notion.sync import NotionClient

JSON = dict[str, Any]

_PAGE = re.compile(r"^/v1/pages/(?P<id>[^/]+)$")
_PAGE_PROPERTY = re.compile(r"^/v1/pages/(?P<id>[^/]+)/properties/(?P<prop_id>.+)$")
_DATA_SOURCE = re.compile(r"^/v1/data_sources/(?P<id>[^/]+)$")
_CHILDREN = re.compile(r"^/v1/blocks/(?P<id>[^/]+)/children$")
_QUERY = re.compile(r"^/v1/data_sources/(?P<id>[^/]+)/query$")
_FILE_UPLOAD_SEND = re.compile(r"^/v1/file_uploads/(?P<id>[^/]+)/send$")


@dataclass
class _Failure:
    status: int | None
    code: str
    retry_after: float | None
    after: int = 0


class FakeNotion:
    """In-memory pages and data sources behind a mock HTTP transport."""

    def __init__(self, *, clock: Callable[[], float] | None = None) -> None:
        self._users: dict[str, JSON] = {}
        self._pages: dict[str, JSON] = {}
        self._data_sources: dict[str, JSON] = {}
        self._children: dict[str, list[JSON]] = {}
        self._file_uploads: dict[str, JSON] = {}
        self._failures: list[_Failure] = []
        self._clock: Callable[[], float] = time.time if clock is None else clock
        self.requests: list[httpx.Request] = []
        self.transport = httpx.MockTransport(self._handle)

    def _now_iso(self) -> str:
        moment = datetime.fromtimestamp(self._clock(), tz=timezone.utc)
        return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")

    # Seeding and inspection

    def add_user(self, user_id: str, name: str) -> None:
        self._users[user_id] = {"object": "user", "id": user_id, "name": name, "type": "person"}

    def add_data_source(self, data_source_id: str, properties: JSON | None = None) -> JSON:
        source = {"object": "data_source", "id": data_source_id, "properties": properties or {}}
        self._data_sources[data_source_id] = source
        return copy.deepcopy(source)

    def add_snapshot_data_source(self, data_source_id: str, database: str) -> JSON:
        """Add a data source whose schema is a snapshot database.

        Its only options are the snapshot's named values, under their recorded
        option IDs and labelled with their domain values.
        """
        return self.add_data_source(data_source_id, snapshot_properties(database))

    def add_property(self, data_source_id: str, name: str, notion_type: str) -> None:
        """Add a property to a data source, as if someone edited it in Notion."""
        self._data_sources[data_source_id]["properties"][name] = _property(name, notion_type)

    def rename_property(self, data_source_id: str, name: str, new_name: str) -> None:
        """Rename a property in the schema and on every page. Its ID stays."""
        schema = self._data_sources[data_source_id]["properties"]
        schema[new_name] = {**schema.pop(name), "name": new_name}
        for page in self._pages.values():
            if page["parent"]["data_source_id"] == data_source_id and name in page["properties"]:
                page["properties"][new_name] = page["properties"].pop(name)

    def add_option(self, data_source_id: str, name: str, option: str) -> str:
        """Add an option to a select, multi-select or status property and return its ID."""
        prop = self._data_sources[data_source_id]["properties"][name]
        options = prop[prop["type"]]["options"]
        existing = next((o for o in options if o["name"] == option), None)
        if existing is not None:
            return str(existing["id"])
        option_id = uuid.uuid4().hex[:8]
        options.append({"id": option_id, "name": option})
        return option_id

    def rename_option(self, data_source_id: str, name: str, option: str, new_option: str) -> None:
        """Rename a select, multi-select or status option, on every page too. Its ID stays."""
        prop = self._data_sources[data_source_id]["properties"][name]
        options = prop[prop["type"]]["options"]
        by_name = {existing["name"]: existing for existing in options}
        by_name[option]["name"] = new_option
        for page in self._pages.values():
            if page["parent"]["data_source_id"] != data_source_id:
                continue
            chosen = (page["properties"].get(name) or {}).get(prop["type"])
            for value in chosen if isinstance(chosen, list) else [chosen]:
                if value and value.get("name") == option:
                    value["name"] = new_option

    def remove_property(self, data_source_id: str, name: str) -> None:
        del self._data_sources[data_source_id]["properties"][name]

    def change_property_type(self, data_source_id: str, name: str, notion_type: str) -> None:
        """Change a property's type, as Notion does: its ID stays."""
        properties = self._data_sources[data_source_id]["properties"]
        properties[name] = _property(name, notion_type, properties[name]["id"])

    def select_options(self, data_source_id: str, name: str) -> list[str]:
        """The option names of a select or multi-select property."""
        prop = self._data_sources[data_source_id]["properties"][name]
        return [str(option["name"]) for option in prop[prop["type"]]["options"]]

    def add_page(
        self,
        data_source_id: str,
        properties: JSON,
        page_id: str | None = None,
        *,
        last_edited_time: str | None = None,
        archived: bool = False,
        in_trash: bool = False,
    ) -> JSON:
        if data_source_id not in self._data_sources:
            raise KeyError(f"unknown data source {data_source_id!r}; call add_data_source first")
        page_id = page_id or str(uuid.uuid4())
        page = {
            "object": "page",
            "id": page_id,
            "parent": {"type": "data_source_id", "data_source_id": data_source_id},
            "url": f"https://www.notion.so/{page_id.replace('-', '')}",
            "archived": archived,
            "in_trash": in_trash,
            "last_edited_time": last_edited_time or self._now_iso(),
            "properties": self._with_ids(data_source_id, copy.deepcopy(properties)),
        }
        self._pages[page_id] = page
        return copy.deepcopy(page)

    def update_page(
        self,
        page_id: str,
        properties: JSON | None = None,
        *,
        archived: bool | None = None,
        in_trash: bool | None = None,
        last_edited_time: str | None = None,
    ) -> JSON:
        """Update a stored page in-place for tests, advancing `last_edited_time`."""
        key = self._page_key(page_id)
        if key not in self._pages:
            raise KeyError(f"unknown page {page_id!r}")
        page = self._pages[key]
        if properties:
            prepared = self._prepare(page["parent"]["data_source_id"], properties)
            if isinstance(prepared, httpx.Response):
                raise ValueError(f"invalid properties for fake update: {prepared.text}")
            page["properties"].update(prepared)
        if archived is not None:
            page["archived"] = bool(archived)
        if in_trash is not None:
            page["in_trash"] = bool(in_trash)
        page["last_edited_time"] = last_edited_time or self._now_iso()
        return copy.deepcopy(page)

    def delete_page(self, page_id: str) -> JSON:
        """Hard-delete a page from the in-memory store (simulating omission from Notion)."""
        key = self._page_key(page_id)
        if key not in self._pages:
            raise KeyError(f"unknown page {page_id!r}")
        return copy.deepcopy(self._pages.pop(key))

    def _with_ids(self, data_source_id: str, properties: JSON) -> JSON:
        schema: JSON = self._data_sources[data_source_id]["properties"]
        for name, prop in properties.items():
            if name in schema and "id" not in prop:
                prop["id"] = schema[name]["id"]
        return properties

    def page(self, page_id: str) -> JSON:
        return copy.deepcopy(self._pages[self._page_key(page_id)])

    def _page_key(self, page_id: str) -> str:
        if page_id in self._pages:
            return page_id
        plain = _plain_id(page_id)
        if not re.fullmatch(r"[0-9a-f]{32}", plain):
            return page_id
        return next((key for key in self._pages if _plain_id(key) == plain), page_id)

    def page_count(self) -> int:
        return len(self._pages)

    # Error injection

    def fail_next(
        self,
        status: int,
        *,
        code: str = "error",
        times: int = 1,
        retry_after: float | None = None,
        after: int = 0,
    ) -> None:
        """Answer the next `times` requests with this HTTP error.

        `after` lets that many requests through first, so a test can fail the
        second call of a flow (for example the create after a lookup).
        """
        failures = [_Failure(status, code, retry_after) for _ in range(times)]
        if failures:
            failures[0].after = after
        self._failures.extend(failures)

    def lose_response_next(self, *, times: int = 1, after: int = 0) -> None:
        """Let the next `times` requests succeed in Notion, then time out on the way back, so the caller cannot know it worked.

        `after` lets that many requests through first, as in `fail_next`.
        """
        failures = [_Failure(None, "lost_response", None) for _ in range(times)]
        if failures:
            failures[0].after = after
        self._failures.extend(failures)

    def time_out_next(self, *, times: int = 1) -> None:
        """Make the next `times` requests time out before Notion answers."""
        self._failures.extend(_Failure(None, "timeout", None) for _ in range(times))

    # Clients wired to this fake

    def async_client(
        self,
        *,
        notion_version: str = NOTION_VERSION,
        retry: RetryPolicy | None = None,
        pacer: RequestPacer | None = None,
    ) -> AsyncNotionClient:
        return AsyncNotionClient(
            "fake-token", notion_version=notion_version, retry=retry, transport=self.transport, pacer=pacer
        )

    def client(
        self,
        *,
        notion_version: str = NOTION_VERSION,
        retry: RetryPolicy | None = None,
        pacer: RequestPacer | None = None,
    ) -> NotionClient:
        return NotionClient(
            "fake-token", notion_version=notion_version, retry=retry, transport=self.transport, pacer=pacer
        )

    # HTTP

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self._failures and self._failures[0].after > 0:
            self._failures[0].after -= 1
        elif self._failures:
            failure = self._failures.pop(0)
            if failure.code == "lost_response":  # Notion did the work, but the answer never arrived
                self._route(request)
                raise httpx.ReadTimeout("fake timeout after the write", request=request)
            if failure.status is None:
                raise httpx.ReadTimeout("fake timeout", request=request)
            headers = {}
            if failure.retry_after is not None:
                headers["Retry-After"] = f"{failure.retry_after:g}"
            return _error(failure.status, failure.code, "injected failure", headers)
        return self._route(request)

    def _route(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body: JSON = json.loads(request.content) if request.content and request.headers.get("content-type", "").startswith("application/json") else {}
        if request.method == "GET" and path.startswith("/v1/users/"):
            return self._get(self._users, path.removeprefix("/v1/users/"))
        if request.method == "GET" and (match := _PAGE_PROPERTY.match(path)):
            return self._get_page_property(
                self._page_key(unquote(match["id"])),
                unquote(match["prop_id"]),
                request.url.params,
            )
        if request.method == "GET" and (match := _PAGE.match(path)):
            return self._get_page(self._page_key(match["id"]))
        if request.method == "PATCH" and (match := _PAGE.match(path)):
            return self._update_page(self._page_key(match["id"]), body)
        if request.method == "POST" and path == "/v1/pages":
            return self._create_page(body)
        if request.method == "POST" and path == "/v1/file_uploads":
            return self._create_file_upload(body)
        if request.method == "POST" and (match := _FILE_UPLOAD_SEND.match(path)):
            return self._send_file_upload(match["id"], request)
        if request.method == "GET" and (match := _CHILDREN.match(path)):
            return self._list_children(self._page_key(match["id"]), request.url.params)
        if request.method == "PATCH" and (match := _CHILDREN.match(path)):
            return self._append_children(self._page_key(match["id"]), body)
        if request.method == "GET" and (match := _DATA_SOURCE.match(path)):
            return self._get(self._data_sources, match["id"])
        if request.method == "POST" and (match := _QUERY.match(path)):
            return self._query(match["id"], body)
        return _error(400, "invalid_request_url", f"fake has no route for {request.method} {path}")

    @staticmethod
    def _get(store: dict[str, JSON], object_id: str) -> httpx.Response:
        if object_id not in store:
            return _error(404, "object_not_found", f"Could not find object {object_id}.")
        return httpx.Response(200, json=store[object_id])

    @staticmethod
    def _serialize_page(page: JSON) -> JSON:
        serialized = copy.deepcopy(page)
        properties = serialized.get("properties")
        if isinstance(properties, dict):
            for prop in properties.values():
                if not isinstance(prop, dict):
                    continue
                kind = prop.get("type")
                if kind not in ("relation", "people"):
                    if isinstance(prop.get("relation"), list):
                        kind = "relation"
                    elif isinstance(prop.get("people"), list):
                        kind = "people"
                if kind in ("relation", "people"):
                    items = list(prop.get(kind) or [])
                    prop["has_more"] = len(items) > 25
                    prop[kind] = items[:25]
        return serialized

    def _get_page(self, page_id: str) -> httpx.Response:
        if page_id not in self._pages:
            return _error(404, "object_not_found", f"Could not find object {page_id}.")
        return httpx.Response(200, json=self._serialize_page(self._pages[page_id]))

    def _get_page_property(self, page_id: str, property_id: str, params: httpx.QueryParams) -> httpx.Response:
        if page_id not in self._pages:
            return _error(404, "object_not_found", f"Could not find page {page_id}.")
        page = self._pages[page_id]
        target = unquote(property_id)
        properties: JSON = page.get("properties") or {}
        found_name: str | None = None
        found_prop: JSON | None = None
        for name, prop in properties.items():
            if not isinstance(prop, dict):
                continue
            prop_id = prop.get("id")
            if (prop_id and unquote(str(prop_id)) == target) or name == target:
                found_name = name
                found_prop = prop
                break
        if found_prop is None:
            ds_id = (page.get("parent") or {}).get("data_source_id")
            schema = (self._data_sources.get(ds_id) or {}).get("properties", {}) if ds_id else {}
            for name, schema_prop in schema.items():
                if (schema_prop.get("id") and unquote(str(schema_prop["id"])) == target) or name == target:
                    kind = schema_prop.get("type")
                    if kind in ("relation", "people"):
                        return httpx.Response(
                            200,
                            json={"object": "list", "results": [], "next_cursor": None, "has_more": False},
                        )
                    return httpx.Response(
                        200,
                        json={"object": "property_item", "type": kind, "id": schema_prop.get("id", property_id), kind: None},
                    )
            return _error(404, "object_not_found", f"Could not find property {property_id}.")
        kind = found_prop.get("type")
        if kind not in ("relation", "people"):
            if isinstance(found_prop.get("relation"), list):
                kind = "relation"
            elif isinstance(found_prop.get("people"), list):
                kind = "people"
        prop_id_value = found_prop.get("id") or found_name or property_id
        if kind in ("relation", "people"):
            items = list(found_prop.get(kind) or [])
            size = max(1, min(25, int(params.get("page_size", 25))))
            start = int(params.get("start_cursor") or 0)
            more = start + size < len(items)
            results = [
                {
                    "object": "property_item",
                    "type": kind,
                    "id": prop_id_value,
                    kind: copy.deepcopy(item),
                }
                for item in items[start : start + size]
            ]
            return httpx.Response(
                200,
                json={
                    "object": "list",
                    "results": results,
                    "next_cursor": str(start + size) if more else None,
                    "has_more": more,
                },
            )
        return httpx.Response(
            200,
            json={
                "object": "property_item",
                "type": kind,
                "id": prop_id_value,
                kind: copy.deepcopy(found_prop.get(kind)),
            },
        )

    def _create_page(self, body: JSON) -> httpx.Response:
        parent = body.get("parent") or {}
        data_source_id = parent.get("data_source_id")
        if data_source_id not in self._data_sources:
            return _error(404, "object_not_found", f"Could not find data source {data_source_id}.")
        properties = self._prepare(data_source_id, body.get("properties") or {})
        if isinstance(properties, httpx.Response):
            return properties
        page = self.add_page(data_source_id, properties)
        return httpx.Response(200, json=self._serialize_page(page))

    def _update_page(self, page_id: str, body: JSON) -> httpx.Response:
        if page_id not in self._pages:
            return _error(404, "object_not_found", f"Could not find page {page_id}.")
        page = self._pages[page_id]
        properties = self._prepare(page["parent"]["data_source_id"], body.get("properties") or {})
        if isinstance(properties, httpx.Response):
            return properties
        page["properties"].update(properties)
        for flag in ("archived", "in_trash"):
            if flag in body:
                page[flag] = bool(body[flag])
        page["last_edited_time"] = self._now_iso()
        return httpx.Response(200, json=self._serialize_page(page))

    def block_children(self, block_id: str) -> list[JSON]:
        """The child blocks of a page or block, in order, as stored. A synced copy shows its original's children, as in Notion."""
        return self._children.get(self._content_id(block_id), [])

    def _find_block(self, block_id: str) -> JSON | None:
        return next((block for blocks in self._children.values() for block in blocks if block["id"] == block_id), None)

    def _content_id(self, block_id: str) -> str:
        """The block whose children `block_id` shows: itself, or the original of a synced copy."""
        block = self._find_block(block_id)
        if block is not None and block.get("type") == "synced_block":
            origin = (block["synced_block"].get("synced_from") or {}).get("block_id")
            if origin:
                return str(origin)
        return block_id

    def file_content(self, file_block: JSON) -> bytes:
        """The bytes behind a stored `file` block (the block as read back from the fake)."""
        return bytes(self._file_uploads[file_block["file"]["file_upload_id"]]["content"])

    def file_upload_count(self) -> int:
        return len(self._file_uploads)

    def _create_file_upload(self, body: JSON) -> httpx.Response:
        if body.get("mode", "single_part") != "single_part" or not isinstance(body.get("filename"), str) or not body["filename"]:
            return _error(400, "validation_error", "file upload needs a filename and the single_part mode.")
        upload_id = str(uuid.uuid4())
        upload = {"object": "file_upload", "id": upload_id, "status": "pending", "filename": body["filename"],
                  "content_type": body.get("content_type"), "upload_url": f"https://api.notion.com/v1/file_uploads/{upload_id}/send"}
        self._file_uploads[upload_id] = {**upload, "content": None}
        return httpx.Response(200, json=upload)

    def _send_file_upload(self, upload_id: str, request: httpx.Request) -> httpx.Response:
        stored = self._file_uploads.get(upload_id)
        if stored is None:
            return _error(404, "object_not_found", f"Could not find file upload {upload_id}.")
        if stored["status"] != "pending":
            return _error(400, "validation_error", "file upload is not pending.")
        content_type = request.headers.get("content-type", "")
        if not content_type.startswith("multipart/form-data; boundary="):
            return _error(400, "validation_error", "file upload must be multipart/form-data.")
        message = message_from_bytes(b"Content-Type: " + content_type.encode() + b"\r\n\r\n" + request.content)
        payload = message.get_payload()
        assert isinstance(payload, list)
        parts = {str(part.get_param("name", header="content-disposition")): part for part in payload if isinstance(part, Message)}
        if "file" not in parts:
            return _error(400, "validation_error", "file part is required.")
        stored["content"] = parts["file"].get_payload(decode=True)
        stored["status"] = "uploaded"
        return httpx.Response(200, json={key: value for key, value in stored.items() if key != "content"})

    def _is_block_parent(self, block_id: str) -> bool:
        return block_id in self._pages or self._find_block(block_id) is not None

    def _append_children(self, parent_id: str, body: JSON) -> httpx.Response:
        if not self._is_block_parent(parent_id):
            return _error(404, "object_not_found", f"Could not find block {parent_id}.")
        children = body.get("children")
        if not isinstance(children, list) or not 1 <= len(children) <= 100:
            return _error(400, "validation_error", "children must hold 1 to 100 blocks.")
        parent = self._find_block(parent_id)
        if parent is not None and self._content_id(parent_id) != parent_id:
            return _error(400, "validation_error", "a synced copy takes no children; append to its original.")
        if parent is not None and str(parent.get("type", "")).startswith("heading_") and not parent[parent["type"]].get("is_toggleable"):
            return _error(400, "validation_error", "only a toggle heading takes children.")
        invalid = next((error for child in children if (error := self._check_block(child)) is not None), None)
        if invalid is not None:
            return invalid
        created = [self._store_block(parent_id, child) for child in children]
        return httpx.Response(200, json={"object": "list", "results": created, "has_more": False, "next_cursor": None})

    def _check_block(self, block: JSON) -> httpx.Response | None:
        """Notion's checks on the blocks a ledger writes: file uploads must be uploaded, a synced copy must name an original."""
        kind = block.get("type", "")
        content = block.get(kind) or {}
        if kind == "file":
            reference = content.get("file_upload") or {}
            upload = self._file_uploads.get(reference.get("id", ""))
            if content.get("type") != "file_upload" or upload is None or upload["status"] != "uploaded":
                return _error(400, "validation_error", "a file block needs a file upload that has been sent.")
        if kind == "synced_block" and content.get("synced_from"):
            origin = self._find_block(str((content["synced_from"] or {}).get("block_id", "")))
            if origin is None or origin.get("type") != "synced_block" or origin["synced_block"].get("synced_from"):
                return _error(400, "validation_error", "synced_from must be an original synced block.")
            if content.get("children"):
                return _error(400, "validation_error", "a synced copy takes no children.")
        for child in content.get("children") or []:
            if (error := self._check_block(child)) is not None:
                return error
        return None

    def _store_block(self, parent_id: str, block: JSON) -> JSON:
        nested = (block.get(block.get("type", "")) or {}).get("children", [])
        stored = {
            **{key: copy.deepcopy(value) for key, value in block.items()},
            "object": "block",
            "id": str(uuid.uuid4()),
            "parent": {"type": "page_id" if parent_id in self._pages else "block_id", **{
                "page_id" if parent_id in self._pages else "block_id": parent_id}},
            "has_children": bool(nested),
        }
        for part in (stored.get(stored.get("type", "")) or {}).get("rich_text") or []:
            if "plain_text" not in part and "text" in part:
                part["plain_text"] = part["text"]["content"]  # as Notion returns it
        if nested:
            del stored[stored["type"]]["children"]
        if stored.get("type") == "synced_block":
            stored["synced_block"].setdefault("synced_from", None)
        if stored.get("type") == "file":  # read back as Notion shows an attached upload: a hosted file
            upload = self._file_uploads[stored["file"]["file_upload"]["id"]]
            stored["file"] = {"type": "file", "name": stored["file"].get("name") or upload["filename"], "file_upload_id": upload["id"],
                              "file": {"url": f"https://prod-files.notion.test/{upload['id']}/{upload['filename']}"}}
        self._children.setdefault(parent_id, []).append(stored)
        for child in nested:
            self._store_block(stored["id"], child)
        return copy.deepcopy(stored)

    def _list_children(self, parent_id: str, params: httpx.QueryParams) -> httpx.Response:
        if not self._is_block_parent(parent_id):
            return _error(404, "object_not_found", f"Could not find block {parent_id}.")
        blocks = self._children.get(self._content_id(parent_id), [])
        size = max(1, min(100, int(params.get("page_size", 100))))
        start = int(params.get("start_cursor") or 0)
        more = start + size < len(blocks)
        return httpx.Response(
            200,
            json={
                "object": "list",
                "results": [
                    {**copy.deepcopy(block), "has_children": bool(self._children.get(self._content_id(block["id"])))}
                    for block in blocks[start : start + size]
                ],
                "has_more": more,
                "next_cursor": str(start + size) if more else None,
            },
        )

    def _prepare(self, data_source_id: str, properties: JSON) -> JSON | httpx.Response:
        """Validate and complete a write body; add select options it introduces."""
        schema: JSON = self._data_sources[data_source_id]["properties"]
        by_id = {str(prop["id"]): name for name, prop in schema.items()}
        prepared: JSON = {}
        for key, value in properties.items():
            name = key if key in schema else by_id.get(key, key)
            if schema and name not in schema:
                return _error(
                    400, "validation_error", f"{key} is not a property that exists."
                )
            value = _as_read({name: copy.deepcopy(value)})[name]
            kind = value.get("type")
            if kind is None:
                return _error(400, "validation_error", f"{name} has no value.")
            if schema and kind in ("select", "multi_select", "status"):
                options = schema[name][kind]["options"]
                chosen = value.get(kind)
                resolved = []
                for option in chosen if isinstance(chosen, list) else [chosen]:
                    if option:
                        known = next(
                            (o for o in options if o["id"] == option.get("id") or o["name"] == option.get("name")),
                            None,
                        )
                        if known is None and "id" in option:
                            return _error(400, "validation_error", f"{name} has no option {option['id']}.")
                        if known is None and kind == "status":
                            return _error(400, "validation_error", f"{name} has no status option {option['name']!r}; Notion never creates one on a write.")
                        if known is None:
                            known = {"id": uuid.uuid4().hex[:8], "name": option["name"]}
                            options.append(known)
                        resolved.append({"id": known["id"], "name": known["name"]})
                value[kind] = resolved if isinstance(chosen, list) else (resolved[0] if resolved else None)
            if schema:
                value["id"] = schema[name]["id"]
            prepared[name] = value
        return prepared

    def _query(self, data_source_id: str, body: JSON) -> httpx.Response:
        if data_source_id not in self._data_sources:
            return _error(404, "object_not_found", f"Could not find data source {data_source_id}.")
        rows = [
            page
            for page in self._pages.values()
            if page["parent"]["data_source_id"] == data_source_id
            and not page["in_trash"]
            and _matches(page, _by_name(self._data_sources[data_source_id], body.get("filter")))
        ]
        size = max(1, min(100, int(body.get("page_size", 100))))
        start = int(body.get("start_cursor") or 0)
        chunk = [self._serialize_page(page) for page in rows[start : start + size]]
        more = start + size < len(rows)
        return httpx.Response(
            200,
            json={
                "object": "list",
                "results": chunk,
                "has_more": more,
                "next_cursor": str(start + size) if more else None,
            },
        )


def _by_name(source: JSON, query_filter: JSON | None) -> JSON | None:
    """A copy of the filter with property IDs turned into names, as the fake stores pages by name."""
    if not query_filter:
        return query_filter
    if "and" in query_filter:
        return {**query_filter, "and": [_by_name(source, part) for part in query_filter["and"]]}
    ids = {str(prop["id"]): name for name, prop in source["properties"].items() if "id" in prop}
    prop_key = query_filter.get("property")
    return {**query_filter, "property": ids.get(str(prop_key), prop_key)} if prop_key else query_filter


def _parse_iso(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)


def _matches_timestamp(raw_value: object, condition: JSON) -> bool:
    edited = _parse_iso(raw_value)
    if edited is None:
        return False
    checks: tuple[tuple[str, Callable[[datetime, datetime], bool]], ...] = (
        ("on_or_after", lambda a, b: a >= b),
        ("after", lambda a, b: a > b),
        ("on_or_before", lambda a, b: a <= b),
        ("before", lambda a, b: a < b),
        ("equals", lambda a, b: a == b),
    )
    for op, compare in checks:
        if op in condition:
            bound = _parse_iso(condition[op])
            if bound is None or not compare(edited, bound):
                return False
    return True


def _matches(page: JSON, query_filter: JSON | None) -> bool:
    """Support `and` of single-property/timestamp filters: `last_edited_time`,
    `equals` on text, select, number and checkbox, and `contains` on relation.
    Anything else matches every row."""
    if not query_filter:
        return True
    if "and" in query_filter:
        return all(_matches(page, part) for part in query_filter["and"])
    if query_filter.get("timestamp") == "last_edited_time" and isinstance(query_filter.get("last_edited_time"), dict):
        return _matches_timestamp(page.get("last_edited_time"), query_filter["last_edited_time"])
    if "property" not in query_filter:
        return True
    prop = page["properties"].get(query_filter["property"]) or {}
    if "relation" in query_filter and "contains" in query_filter["relation"]:
        wanted_id = _plain_id(query_filter["relation"]["contains"])  # Notion takes an ID with or without dashes
        return any(_plain_id(item.get("id")) == wanted_id for item in prop.get("relation") or [])
    for kind in ("select", "status", "rich_text", "title", "number", "checkbox"):
        if kind in query_filter and "equals" in query_filter[kind]:
            wanted = query_filter[kind]["equals"]
            value = prop.get(kind)
            if kind in ("select", "status"):
                value = (value or {}).get("name")
            elif kind in ("rich_text", "title"):
                value = "".join(part.get("plain_text", "") for part in value or [])
            return bool(value == wanted)
    return True


def _plain_id(page_id: object) -> str:
    return str(page_id).replace("-", "").lower()


def _as_read(properties: JSON) -> JSON:
    """Turn write-shaped properties into the typed shape Notion returns when reading.

    A write sends `{"select": {...}}`; a read returns `{"type": "select", "select": {...}}`,
    and rich text parts carry `plain_text`.
    """
    result: JSON = {}
    for name, value in properties.items():
        prop = dict(value)
        if "type" not in prop and len(prop) == 1:
            prop["type"] = next(iter(prop))
        for kind in ("title", "rich_text"):
            if prop.get("type") == kind:
                prop[kind] = [
                    {**part, "plain_text": part.get("plain_text", part["text"]["content"])}
                    for part in prop[kind]
                ]
        result[name] = prop
    return result


def _error(status: int, code: str, message: str, headers: dict[str, str] | None = None) -> httpx.Response:
    return httpx.Response(
        status,
        json={"object": "error", "status": status, "code": code, "message": message},
        headers=headers,
    )


# Schema helpers


def _property(name: str, notion_type: str, property_id: str | None = None) -> JSON:
    prop: JSON = {"id": property_id or uuid.uuid4().hex[:4], "name": name, "type": notion_type}
    if notion_type in ("select", "multi_select", "status"):
        prop[notion_type] = {"options": []}
    else:
        prop[notion_type] = {}
    return prop


def snapshot_properties(database: str) -> JSON:
    """Live-shaped data source properties for one database of the schema snapshot.

    The snapshot holds no option names, so the only options are its named
    values, each under its recorded option ID and labelled with its domain value.
    """
    snapshot = load_snapshot()["databases"][database]
    properties = {
        prop["name"]: _property(prop["name"], prop["type"], prop.get("id"))
        for prop in snapshot["properties"]
    }
    for attribute, enum in named.NAMED_FIELDS.get(database, {}).items():
        block = (snapshot.get("named_options") or {}).get(attribute) or {}
        prop = named.find_live(properties, str(block.get("property", "")))
        if prop is None:
            continue
        options = properties[prop["name"]][prop["type"]]["options"]
        for member in enum:
            option_id = (block.get("values") or {}).get(member.name)
            if option_id:
                options.append({"id": option_id, "name": member.value})
    return properties


# Property builders for seeding the fake


def title(text: str) -> JSON:
    return {"type": "title", "title": [_text(text)]} if text else {"type": "title", "title": []}


def rich_text(text: str | None) -> JSON:
    return {"type": "rich_text", "rich_text": [_text(text)] if text else []}


def select(name: str | None) -> JSON:
    return {"type": "select", "select": {"name": name} if name else None}


def multi_select(*names: str) -> JSON:
    return {"type": "multi_select", "multi_select": [{"name": name} for name in names]}


def number(value: float | int | None) -> JSON:
    return {"type": "number", "number": value}


def relation(*page_ids: str) -> JSON:
    return {"type": "relation", "relation": [{"id": page_id} for page_id in page_ids], "has_more": False}


def checkbox(value: bool) -> JSON:
    return {"type": "checkbox", "checkbox": value}


def url_value(value: str | None) -> JSON:
    return {"type": "url", "url": value}


def date(start: str | None, end: str | None = None) -> JSON:
    return {"type": "date", "date": {"start": start, "end": end} if start else None}


def _text(text: str) -> JSON:
    return {"type": "text", "text": {"content": text}, "plain_text": text}


def project_properties(
    *,
    name: str,
    project_code: str | None = None,
    project_type: str | None = None,
    eps: int | None = None,
    status: str | None = None,
    studio_id: str | None = None,
) -> JSON:
    """Properties for a Projects page, with the exact Notion property names."""
    return {
        p.NAME: title(name),
        p.PROJECT_CODE: select(project_code),
        p.PROJECT_TYPE: select(project_type),
        p.EPS: number(eps),
        p.STATUS: select(status),
        p.STUDIO: relation(*([studio_id] if studio_id else [])),
    }


def external_link_properties(
    *,
    system: str | None = None,
    kind: str | None = None,
    external_id: str | None = None,
    internal_id: str | None = None,
    url: str | None = None,
    active: bool = False,
    last_activity: str | None = None,
    projects: list[str] | None = None,
    deliverables: list[str] | None = None,
    contacts: list[str] | None = None,
    bays: list[str] | None = None,
    storage: list[str] | None = None,
    cameras: list[str] | None = None,
) -> JSON:
    """Properties for an External Links page, with the exact Notion property names."""
    return {
        xl.NAME: title(" / ".join(part for part in (system, kind, external_id) if part)),
        xl.SYSTEM: select(system),
        xl.KIND: select(kind),
        xl.EXTERNAL_ID: rich_text(external_id),
        xl.INTERNAL_ID: rich_text(internal_id),
        xl.URL: url_value(url),
        xl.ACTIVE: checkbox(active),
        xl.LAST_ACTIVITY: date(last_activity),
        xl.PROJECTS: relation(*(projects or [])),
        xl.DELIVERABLES: relation(*(deliverables or [])),
        xl.CONTACTS: relation(*(contacts or [])),
        xl.BAYS: relation(*(bays or [])),
        xl.STORAGE: relation(*(storage or [])),
        xl.CAMERAS: relation(*(cameras or [])),
    }


def package_spec_properties(
    *,
    package_kind: str,
    version: str,
    client_spec: str | None = None,
    advisory_items: tuple[str, ...] = (),
    blocking_items: tuple[str, ...] = (),
) -> JSON:
    """Properties for a Package Specs row using the documented schema."""
    return {
        "Name": title(package_kind),
        "Package kind": rich_text(package_kind),
        "Client spec": rich_text(client_spec),
        "Version": rich_text(version),
        "Advisory items": rich_text("\n".join(advisory_items)),
        "Blocking items": rich_text("\n".join(blocking_items)),
    }


def show_profile_properties(
    *,
    show: str,
    version: str = "1",
    graphics_track: str | None = None,
    track_names: str | None = None,
    shot_code_pattern: str | None = None,
    frame_rate: float | int | None = None,
    naming_pattern: str | None = None,
    category_rules: str | None = None,
) -> JSON:
    """Properties for a Show Profiles row using the documented schema."""
    return {
        "Name": title(show),
        "Version": rich_text(version),
        "Graphics track": rich_text(graphics_track),
        "Track names": rich_text(track_names),
        "Shot-code pattern": rich_text(shot_code_pattern),
        "Frame rate": number(frame_rate),
        "Naming pattern": rich_text(naming_pattern),
        "Category rules": rich_text(category_rules),
    }
