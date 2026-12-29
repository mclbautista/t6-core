"""The requests of the CRM web app (#1018, spec #978), all on the public listener under `/crm`.

- `GET /crm` the page. It holds no data: without a session it is the sign-in screen.
- `GET /crm/sign-in` sends the browser to Google; `GET /crm/callback` is where Google sends it back.
- `POST /crm/data` what the page shows: the signed-in Person's name. 401 without a session.
- `POST /crm/sign-out` ends the session.

Both POSTs refuse a request from another site. A sign-in that is under way is kept in memory, tied to a cookie of the
browser that started it, and is used once. A restart drops it, and the person presses the button again.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import parse_qs, urlsplit

from t6.apps.crm_web import pages
from t6.apps.crm_web.google import DISCOVERY_URL, GoogleSignIn, SignInFailed
from t6.apps.server.app import CRM_PATH, Request, Response

LOG = logging.getLogger(__name__)

SESSION_COOKIE = '__Host-t6_crm'
SIGN_IN_COOKIE = '__Host-t6_crm_sign_in'
SIGN_IN_SECONDS = 600
MAX_PARAM_CHARS = 4096


class Sessions(Protocol):
    """What the app asks of t6 about people (`t6.persons.crm_sessions.CrmSessions`)."""

    lifetime_seconds: int

    def sign_in(self, account_id: str, email: str) -> str | None: ...
    def person(self, token: str) -> str | None: ...
    def sign_out(self, token: str) -> None: ...


@dataclass(frozen=True, slots=True)
class CrmWebConfig:
    page_url: str
    client_id: str
    client_secret: str
    discovery_url: str = DISCOVERY_URL

    @classmethod
    def from_env(cls, environ: Mapping[str, str], client: Mapping[str, str]) -> CrmWebConfig | None:
        """The page address and the sign-in client (`t6.persons.person.signin_client`: id, then secret). The three
        settings go together; none of them turns sign-in off. An error names a setting, never its value."""
        settings = {'T6_CRM_PAGE_URL': (environ.get('T6_CRM_PAGE_URL') or '').strip(), **client}
        values = list(settings.values())
        if not any(values):
            return None
        missing = [name for name, value in settings.items() if not value]
        if missing:
            raise ValueError(f"{' and '.join(missing)} must be set, or all of {', '.join(settings)} left unset")
        try:
            parts = urlsplit(values[0])
            usable = (parts.scheme == 'https' and bool(parts.hostname) and parts.path == CRM_PATH
                      and not parts.query and not parts.fragment and parts.username is None and parts.port != 0)
        except ValueError:
            usable = False
        if not usable:
            raise ValueError(f'T6_CRM_PAGE_URL must be an https address whose path is {CRM_PATH}')
        return cls(*values)

    @property
    def origin(self) -> str:
        """The page's origin, spelled as a browser sends it in `Origin`."""
        parts = urlsplit(self.page_url)
        host = f'[{parts.hostname}]' if ':' in (parts.hostname or '') else parts.hostname
        return f'https://{host}' + ('' if parts.port in (None, 443) else f':{parts.port}')


@dataclass(frozen=True, slots=True)
class _Pending:
    state: str
    nonce: str
    verifier: str
    until: float


def _cookie(request: Request, name: str) -> str:
    for part in request.header('cookie').split(';'):
        key, _, value = part.strip().partition('=')
        if key == name:
            return value
    return ''


def _set_cookie(name: str, value: str, max_age: int) -> tuple[str, str]:
    return 'Set-Cookie', f'{name}={value}; Max-Age={max_age}; Path=/; Secure; HttpOnly; SameSite=Lax'


def _html(page: str, status: int = 200, headers: tuple[tuple[str, str], ...] = ()) -> Response:
    return Response(status, raw=page.encode(), content_type='text/html; charset=utf-8', headers=headers)


def _to(location: str, *cookies: tuple[str, str]) -> Response:
    return Response(303, headers=(('Location', location), *cookies))


class CrmWeb:
    def __init__(self, config: CrmWebConfig | None, sessions: Sessions, name_of: Callable[[str], str | None],
                 clock: Callable[[], float]) -> None:
        self.config, self.sessions, self.name_of, self.clock = config, sessions, name_of, clock
        self.google = None if config is None else GoogleSignIn(
            config.client_id, config.client_secret, config.page_url + '/callback', config.discovery_url)
        self._pending: dict[str, _Pending] = {}  # keyed by the hash of the starting browser's cookie
        self._lock = threading.Lock()

    def __call__(self, request: Request) -> Response:
        path = urlsplit(request.path).path
        routes = {CRM_PATH: ('GET', self._page), CRM_PATH + '/sign-in': ('GET', self._sign_in),
                  CRM_PATH + '/callback': ('GET', self._callback), CRM_PATH + '/data': ('POST', self._data),
                  CRM_PATH + '/sign-out': ('POST', self._sign_out)}
        if path not in routes:
            return Response(404)
        method, handle = routes[path]
        if request.method != method:
            return Response(405)
        if self.config is None or self.google is None:
            return _html(pages.NOT_SET_UP, 200 if path == CRM_PATH else 503)
        if method == 'POST' and not self._from_this_site(request, self.config):
            return Response(403, {'error': 'another site'})
        return handle(request)

    @staticmethod
    def _from_this_site(request: Request, config: CrmWebConfig) -> bool:
        return request.header('origin') == config.origin and request.header('sec-fetch-site') in ('', 'same-origin')

    def _person(self, request: Request) -> str | None:
        token = _cookie(request, SESSION_COOKIE)
        return self.sessions.person(token) if token else None

    def _page(self, request: Request) -> Response:
        return _html(pages.SIGN_IN if self._person(request) is None else pages.SIGNED_IN)

    def _sign_in(self, request: Request) -> Response:
        assert self.google is not None
        browser, state, nonce, verifier = (secrets.token_urlsafe(32) for _ in range(4))
        try:
            location = self.google.authorization_url(state, nonce, verifier)
        except SignInFailed as failed:
            return self._failed(failed, 502)
        now = self.clock()
        with self._lock:
            self._pending = {key: pending for key, pending in self._pending.items() if pending.until > now}
            self._pending[hashlib.sha256(browser.encode()).hexdigest()] = _Pending(state, nonce, verifier, now + SIGN_IN_SECONDS)
        return _to(location, _set_cookie(SIGN_IN_COOKIE, browser, SIGN_IN_SECONDS))

    def _callback(self, request: Request) -> Response:
        assert self.google is not None
        query = parse_qs(urlsplit(request.path).query)
        code, state = (query.get('code') or [''])[0], (query.get('state') or [''])[0]
        key = hashlib.sha256(_cookie(request, SIGN_IN_COOKIE).encode()).hexdigest()
        with self._lock:
            pending = self._pending.pop(key, None)
        if pending is None or pending.until <= self.clock() or not hmac.compare_digest(pending.state.encode(), state.encode()):
            return self._failed(SignInFailed('no sign-in of this browser is under way'), 400)
        if not code or len(code) > MAX_PARAM_CHARS:  # a cancelled sign-in comes back with `error` and no code
            return self._failed(SignInFailed('Google sent no code'), 400)
        try:
            account = self.google.account(code, pending.verifier, pending.nonce, self.clock())
        except SignInFailed as failed:
            return self._failed(failed, 400)
        token = self.sessions.sign_in(account.account_id, account.email) if account.email_verified else None
        spent = _set_cookie(SIGN_IN_COOKIE, '', 0)
        if token is None:
            LOG.warning('crm sign-in refused: not on the access list')
            return _html(pages.NOT_ON_LIST, 403, (spent,))
        return _to(CRM_PATH, spent, _set_cookie(SESSION_COOKIE, token, self.sessions.lifetime_seconds))

    @staticmethod
    def _failed(failed: SignInFailed, status: int) -> Response:
        LOG.warning('crm sign-in failed: %s', failed)
        return _html(pages.FAILED, status, (_set_cookie(SIGN_IN_COOKIE, '', 0),))

    def _data(self, request: Request) -> Response:
        person = self._person(request)
        if person is None:
            return Response(401, {'error': 'not signed in'})
        return Response(200, {'name': self.name_of(person)})

    def _sign_out(self, request: Request) -> Response:
        token = _cookie(request, SESSION_COOKIE)
        if token:
            self.sessions.sign_out(token)
        return _to(CRM_PATH, _set_cookie(SESSION_COOKIE, '', 0))
