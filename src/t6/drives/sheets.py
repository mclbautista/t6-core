"""Sheet rows per tab, independent of the service that supplies them."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from functools import cached_property
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from t6.integrations.google.http import Http, ServiceAccount


class SheetSource(Protocol):
    """One consistent snapshot of a workbook's rows, identified for source evidence."""

    @property
    def workbook(self) -> str: ...

    def tabs(self) -> Mapping[str, Sequence[tuple[Any, ...]]]: ...


class WorkbookSheetSource:
    """Read workbook rows; tests build their workbooks in temporary folders."""

    def __init__(self, path: str | Path) -> None:
        self.workbook = str(Path(path).resolve())

    def tabs(self) -> dict[str, tuple[tuple[Any, ...], ...]]:
        return self._rows

    @cached_property
    def _rows(self) -> dict[str, tuple[tuple[Any, ...], ...]]:
        from openpyxl import load_workbook
        workbook = load_workbook(self.workbook, read_only=True, data_only=True)
        try:
            return {sheet.title: tuple(sheet.iter_rows(values_only=True)) for sheet in workbook.worksheets}
        finally:
            workbook.close()


class GoogleSheetsSource:
    """A cached Sheets snapshot read with `values.batchGet`, never the full grid.

    The per-project sheet has hundreds of tabs and millions of empty grid cells, so a
    grid read (`includeGridData`) returns a response too large for the host. The values
    API returns only the cells that hold data. Dates arrive as serial numbers
    (`dateTimeRenderOption=SERIAL_NUMBER`); the importer reads a serial in a date column.
    """

    TABS_PER_REQUEST = 15
    MAX_CELLS = 3_000_000  # a guard: a bigger sheet fails the read instead of stalling the host
    TIME_BUDGET_SECONDS = 180.0

    def __init__(self, spreadsheet: str, account: ServiceAccount, http: Http) -> None:
        self.workbook = spreadsheet
        self._account, self._http = account, http

    def tabs(self) -> dict[str, tuple[tuple[Any, ...], ...]]:
        return self._rows

    @cached_property
    def _rows(self) -> dict[str, tuple[tuple[Any, ...], ...]]:
        import json
        import time
        from urllib.parse import quote, urlencode
        from t6.integrations.google.http import GRANT
        form = urlencode({'grant_type': GRANT, 'assertion': self._account.assertion(
            time.time(), 'https://www.googleapis.com/auth/spreadsheets.readonly')}).encode()
        status, raw = self._http.send('POST', self._account.token_uri,
                                      {'Content-Type': 'application/x-www-form-urlencoded'}, form)
        answer = json.loads(raw)
        if status != 200 or not answer.get('access_token'):
            raise ValueError(f'Google Sheets sign-in failed ({status})')
        headers = {'Authorization': 'Bearer ' + answer['access_token']}
        base = 'https://sheets.googleapis.com/v4/spreadsheets/' + quote(self.workbook, safe='')

        def get(url: str) -> dict[str, Any]:
            status, raw = self._http.send('GET', url, headers, b'')
            try:
                body = json.loads(raw)
            except ValueError:
                body = {}
            if status != 200 or not isinstance(body, dict):
                raise ValueError(f'Google Sheets read failed ({status})')
            return body

        listing = get(base + '?fields=sheets.properties.title')
        if not isinstance(listing.get('sheets'), list):
            raise ValueError('Google Sheets read failed (no tabs)')
        titles = [sheet['properties']['title'] for sheet in listing['sheets']]
        tabs: dict[str, tuple[tuple[Any, ...], ...]] = {}
        deadline = time.monotonic() + self.TIME_BUDGET_SECONDS
        cells = 0
        for start in range(0, len(titles), self.TABS_PER_REQUEST):
            if time.monotonic() > deadline:
                raise ValueError('Google Sheets read failed (time budget used)')
            chunk = titles[start:start + self.TABS_PER_REQUEST]
            ranges = '&'.join('ranges=' + quote("'" + title.replace("'", "''") + "'", safe='') for title in chunk)
            batch = get(base + '/values:batchGet?majorDimension=ROWS&valueRenderOption=UNFORMATTED_VALUE'
                        '&dateTimeRenderOption=SERIAL_NUMBER&' + ranges)
            found = batch.get('valueRanges')
            if not isinstance(found, list) or len(found) != len(chunk):
                raise ValueError('Google Sheets read failed (unexpected answer)')
            for title, block in zip(chunk, found):
                rows = [tuple(None if value == '' else value for value in row) for row in block.get('values', [])]
                width = max((len(row) for row in rows), default=0)
                cells += sum(len(row) for row in rows)
                if cells > self.MAX_CELLS:
                    raise ValueError('Google Sheets read failed (too many cells)')
                tabs[title] = tuple(row + (None,) * (width - len(row)) for row in rows)
        return tabs


def configured_sources(environ: Mapping[str, str]) -> tuple[SheetSource, SheetSource]:
    """Both spreadsheet IDs and the service account file come from configuration."""
    from t6.integrations.google.http import ServiceAccount, UrllibHttp
    from t6.integrations.google.config import CREDENTIAL_VARIABLE
    keys = ('T6_DRIVE_PROJECT_SPREADSHEET_ID', 'T6_DRIVE_TRACKER_SPREADSHEET_ID', CREDENTIAL_VARIABLE)
    if any(not environ.get(key) for key in keys):
        raise ValueError('Set ' + ', '.join(keys))
    account = ServiceAccount.from_json(Path(environ[keys[2]]).read_text(encoding='utf-8'))
    http = UrllibHttp()
    return (GoogleSheetsSource(environ[keys[0]], account, http),
            GoogleSheetsSource(environ[keys[1]], account, http))
