"""Google Sheets for the vfxprep export (#789): make a Spreadsheet, replace a tab, read a tab, share it. No Google client library.

t6 makes the Spreadsheet itself, so it is the service account's file; `share` gives named people access. The adapter writes any Spreadsheet
it is told to, so the caller (`t6.deliverables.vfxprep.export`) only passes the id of a Spreadsheet t6 made: a show's own tracker is never written.
A transport is injected so tests send nothing (`t6.integrations.google.testing.FakeSheets` is the fake of this protocol).
"""
from __future__ import annotations

import json
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Protocol
from urllib.parse import quote, urlencode

if TYPE_CHECKING:
    from t6.integrations.google.http import Http, ServiceAccount

SCOPE = 'https://www.googleapis.com/auth/spreadsheets https://www.googleapis.com/auth/drive.file'
API = 'https://sheets.googleapis.com/v4/spreadsheets'
DRIVE = 'https://www.googleapis.com/drive/v3/files'
REFRESH_MARGIN = 300


class SheetsError(Exception):
    """Google Sheets could not do it now."""


class Sheets(Protocol):
    def create(self, title: str, tabs: Sequence[str]) -> tuple[str, str]:
        """A new Spreadsheet with these tabs -> (spreadsheet id, URL)."""
        ...

    def replace_tab(self, spreadsheet: str, tab: str, rows: Sequence[Sequence[str]]) -> None:
        """Clear the tab, then write `rows` from A1 as text."""
        ...

    def read_tab(self, spreadsheet: str, tab: str) -> list[list[str]]:
        """The tab's cells as text, row by row; trailing empty cells are left out."""
        ...

    def share(self, spreadsheet: str, email: str, role: str = 'writer') -> None: ...


def _quoted(tab: str) -> str:
    return "'" + tab.replace("'", "''") + "'"


class GoogleSheets:
    def __init__(self, account: ServiceAccount, http: Http, *, clock: Callable[[], float] = time.time) -> None:
        self._account, self._http, self._clock = account, http, clock
        self._token: str | None = None
        self._expires = 0.0

    def _bearer(self) -> str:
        from t6.integrations.google.http import GRANT, TOKEN_LIFETIME
        now = self._clock()
        if self._token is None or now >= self._expires - REFRESH_MARGIN:
            form = urlencode({'grant_type': GRANT, 'assertion': self._account.assertion(now, SCOPE)}).encode()
            status, raw = self._send('POST', self._account.token_uri, {'Content-Type': 'application/x-www-form-urlencoded'}, form)
            try:
                answer = json.loads(raw)
                token, lifetime = str(answer['access_token']), float(answer.get('expires_in', TOKEN_LIFETIME))
            except (ValueError, KeyError, TypeError, AttributeError):
                token, lifetime = '', 0.0
            if status != 200 or not token:
                raise SheetsError(f'Google sign-in failed ({status})')
            self._token, self._expires = token, now + lifetime
        return self._token

    def _send(self, method: str, url: str, headers: Mapping[str, str], body: bytes) -> tuple[int, bytes]:
        try:
            return self._http.send(method, url, headers, body)
        except OSError as error:
            raise SheetsError(f'Google Sheets unreachable: {error.__class__.__name__}') from error

    def _call(self, method: str, url: str, what: str, body: object = None) -> object:
        headers = {'Authorization': f'Bearer {self._bearer()}'}
        data = b''
        if body is not None:
            headers['Content-Type'] = 'application/json'
            data = json.dumps(body, separators=(',', ':')).encode()
        status, raw = self._send(method, url, headers, data)
        if status != 200:
            raise SheetsError(f'Google Sheets {what} failed ({status})')
        try:
            return json.loads(raw) if raw else {}
        except ValueError:
            return {}

    def create(self, title: str, tabs: Sequence[str]) -> tuple[str, str]:
        answer = self._call('POST', API, 'create', {'properties': {'title': title}, 'sheets': [{'properties': {'title': tab}} for tab in tabs]})
        try:
            assert isinstance(answer, dict)
            return str(answer['spreadsheetId']), str(answer['spreadsheetUrl'])
        except (KeyError, AssertionError) as error:
            raise SheetsError('Google Sheets create answer is incomplete') from error

    def replace_tab(self, spreadsheet: str, tab: str, rows: Sequence[Sequence[str]]) -> None:
        base = f'{API}/{quote(spreadsheet, safe="")}/values/'
        self._call('POST', base + quote(_quoted(tab), safe="") + ':clear', 'clear', {})
        if rows:
            self._call('PUT', base + quote(_quoted(tab) + '!A1', safe="!'") + '?valueInputOption=RAW', 'write',
                       {'majorDimension': 'ROWS', 'values': [list(row) for row in rows]})

    def read_tab(self, spreadsheet: str, tab: str) -> list[list[str]]:
        answer = self._call('GET', f'{API}/{quote(spreadsheet, safe="")}/values/{quote(_quoted(tab), safe="")}?majorDimension=ROWS&valueRenderOption=FORMATTED_VALUE', 'read')
        values = answer.get('values', []) if isinstance(answer, dict) else []
        return [[str(cell) for cell in row] for row in values if isinstance(row, list)]

    def share(self, spreadsheet: str, email: str, role: str = 'writer') -> None:
        self._call('POST', f'{DRIVE}/{quote(spreadsheet, safe="")}/permissions?sendNotificationEmail=false', 'share',
                   {'type': 'user', 'role': role, 'emailAddress': email})


def configured_sheets(environ: Mapping[str, str]) -> Sheets | None:
    """None (the Google Sheet export is off) unless the service account key file is set."""
    from t6.integrations.google.config import credential_path
    from t6.integrations.google.http import ServiceAccount, UrllibHttp
    key = credential_path(environ)
    if key is None:
        return None
    return GoogleSheets(ServiceAccount.from_json(Path(key).read_text(encoding='utf-8')), UrllibHttp())
