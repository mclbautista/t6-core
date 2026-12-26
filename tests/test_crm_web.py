"""The CRM web app's sign-in (#1018, spec #978), over HTTP, with a stand-in for Google on 127.0.0.1."""
import base64
import hashlib
import http.client
import io
import json
import logging
import os
import sqlite3
import unittest
from contextlib import redirect_stderr, redirect_stdout
from typing import Any
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlsplit

from crm_helper import ADA, BEN, CrmCase
from google_signin_fake import CLIENT_ID, CLIENT_SECRET, OTHER_KEY, FakeGoogle
from http_helper import start_test_server
from t6.apps.crm_web.app import CrmWeb, CrmWebConfig
from t6.apps.server import ServerConfig, WebhookApp
from t6.apps.server.__main__ import main as server_main
from t6.apps.server.http import PUBLIC_BODY_LIMITS, make_server
from t6.apps.server.routes import load_routes
from t6.integrations.notion.testing import FakeNotion, title
from t6.persons.crm_sessions import CrmSessions
from t6.persons.person import signin_client

PAGE = 'https://crm.example.com/crm'
ORIGIN = 'https://crm.example.com'
ADDRESS = 'ada.lead@example.com'
SUB = 'account-1'


class Answer:
    def __init__(self, status: int, headers: Any, body: str) -> None:
        self.status, self.headers, self.text = status, headers, body

    @property
    def json(self) -> dict[str, Any]:
        return dict(json.loads(self.text))


class Browser:
    """Keeps the cookies the app sets, and follows no redirect by itself."""

    def __init__(self, port: int) -> None:
        self.port, self.cookies = port, dict[str, str]()

    def request(self, method: str, path: str, body: bytes | None = None, headers: dict[str, str] | None = None) -> Answer:
        connection = http.client.HTTPConnection('127.0.0.1', self.port, timeout=30)
        sent = dict(headers or {})
        if self.cookies:
            sent.setdefault('Cookie', '; '.join(f'{k}={v}' for k, v in self.cookies.items()))
        connection.request(method, path, body, sent)
        response = connection.getresponse()
        answer = Answer(response.status, response.headers, response.read().decode())
        connection.close()
        for header in response.headers.get_all('Set-Cookie') or []:
            name, _, value = header.split(';')[0].partition('=')
            if 'Max-Age=0' in header:
                self.cookies.pop(name, None)
            else:
                self.cookies[name] = value
        return answer

    def post(self, path: str, **headers: str) -> Answer:
        return self.request('POST', path, b'', {'Origin': ORIGIN, 'Sec-Fetch-Site': 'same-origin', **headers})


class CrmWebCase(CrmCase):
    """Ada holds `pipeline`; Ben is the owner (`admin`) who sets Google addresses."""

    def setUp(self) -> None:
        super().setUp()
        env = patch.dict(os.environ, {'T6_NOTION_TOKEN': 'fake', 'T6_PREVIEW_SIGNING_KEY': 'test'})
        env.start()
        self.addCleanup(env.stop)
        self.notion = FakeNotion()
        self.notion.add_snapshot_data_source('contacts', 'contacts')
        page = self.notion.add_page('contacts', {'Name': title('Ada Lead')})['id']
        self.api.data_sources = {'contacts': 'contacts'}
        self.api.open_notion = lambda _: self.notion.client()
        with self.registry._transaction() as db:
            db.execute("INSERT INTO bindings (system, page_id, project_id, bound_at, active) VALUES ('notion', ?, ?, 'now', 1)",
                       (page.replace('-', ''), ADA))
            db.execute("INSERT INTO person_permissions VALUES (?, 'pipeline')", (ADA,))
            db.execute("INSERT INTO person_permissions VALUES (?, 'admin')", (BEN,))
        self.set_google(ADA, email=ADDRESS)
        self.google = FakeGoogle(lambda: self.now)
        self.addCleanup(self.google.close)
        self.port = self.serve(CrmWebConfig(PAGE, CLIENT_ID, CLIENT_SECRET, self.google.url + '/.well-known/openid-configuration'))
        self.browser = Browser(self.port)

    def serve(self, config: CrmWebConfig | None) -> int:
        app = WebhookApp(self.api.queue, ServerConfig(), registry=self.registry)
        app.mount_crm_web(CrmWeb(config, CrmSessions(self.api.people), self.api.person_name, lambda: self.now))
        server = make_server(('127.0.0.1', 0), app.public, body_limits=PUBLIC_BODY_LIMITS)
        thread = start_test_server(server)
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server.server_port

    def execute(self, sql: str, *values: Any) -> list[tuple[Any, ...]]:
        with self.registry._transaction() as db:
            return db.execute(sql, values).fetchall()

    def set_google(self, person: str, **body: Any) -> None:
        preview = self.call('/v1/person/set-google', {'person_id': person, **body}, 'ben-secret')
        assert preview['outcome'] == 'preview', preview
        done = self.call('/v1/person/set-google', {'person_id': person, **body, 'confirm': preview['token'],
                                                   'idempotency_key': preview['plan']['idempotency_key']}, 'ben-secret')
        assert done['outcome'] == 'done', done

    def start(self, browser: Browser | None = None) -> str:
        answer = (browser or self.browser).request('GET', '/crm/sign-in')
        self.assertEqual(answer.status, 303, answer.text)
        return str(answer.headers['Location'])

    def back(self, code: str, state: str, browser: Browser | None = None) -> Answer:
        return (browser or self.browser).request('GET', '/crm/callback?' + urlencode({'code': code, 'state': state}))

    def sign_in(self, sub: str = SUB, email: str = ADDRESS, browser: Browser | None = None, **claims: Any) -> Answer:
        return self.back(*self.google.authorize(self.start(browser), sub, email, **claims), browser=browser)


class SignInTests(CrmWebCase):
    def test_a_person_on_the_access_list_signs_in_and_is_named(self) -> None:
        self.assertIn('Sign in with Google', self.browser.request('GET', '/crm').text)
        location = self.start()
        query = {k: v[0] for k, v in parse_qs(urlsplit(location).query).items()}
        self.assertEqual((location.split('?')[0], query['scope'], query['response_type'], query['code_challenge_method'], query['redirect_uri']),
                         (self.google.url + '/auth', 'openid email', 'code', 'S256', PAGE + '/callback'))
        done = self.back(*self.google.authorize(location, SUB, 'Ada.Lead@Example.com'))
        self.assertEqual((done.status, done.headers['Location']), (303, '/crm'))
        page = self.browser.request('GET', '/crm').text
        self.assertIn('Sign out', page)
        self.assertIn('You are signed in.', page)
        self.assertNotIn('Ada Lead', page)
        data = self.browser.post('/crm/data')
        self.assertEqual((data.status, data.json), (200, {'name': 'Ada Lead'}))

    def test_after_the_first_sign_in_only_the_google_account_id_decides(self) -> None:
        self.assertEqual(self.sign_in().status, 303)
        self.assertEqual(self.sign_in(email='ada.renamed@example.com').status, 303)
        self.assertEqual(self.sign_in(sub='account-2').status, 403)  # another account that now has Ada's address

    def test_these_accounts_are_not_on_the_access_list(self) -> None:
        def refused(answer: Answer) -> None:
            self.assertEqual(answer.status, 403, answer.text)
            self.assertIn('This Google account isn’t on the access list.', answer.text)
            self.assertIn('Use another account', answer.text)
            self.assertNotIn('__Host-t6_crm', self.browser.cookies)
            self.assertEqual(self.browser.post('/crm/data').status, 401)

        refused(self.sign_in(sub='stranger', email='stranger@example.com'))
        refused(self.sign_in(email_verified=False))
        refused(self.sign_in(email_verified='true'))
        self.set_google(BEN, email='ben@example.com')
        refused(self.sign_in(sub='account-ben', email='ben@example.com'))  # `admin` alone is not enough
        self.execute('UPDATE persons SET active = 0 WHERE id = ?', ADA)
        refused(self.sign_in())
        self.assertEqual(self.execute('SELECT account_id FROM person_google'), [(None,), (None,)])  # a refused sign-in stores no ID

    def test_a_token_that_cannot_be_trusted_is_refused(self) -> None:
        for name, options in (('forged', {'key': OTHER_KEY}), ('unsigned', {'header': {'alg': 'none', 'kid': 'key-1'}}),
                              ('unknown key', {'header': {'alg': 'RS256', 'kid': 'key-9'}}), ('expired', {'exp': int(self.now) - 3600}),
                              ('another app', {'aud': 'other.apps.example.com'}), ('another party', {'azp': 'other.apps.example.com'}),
                              ('another issuer', {'iss': 'https://issuer.example.com'}), ('another nonce', {'nonce': 'x' * 43})):
            with self.subTest(name):
                self.assert_failed(self.sign_in(**options))

    def test_a_callback_works_once_and_only_in_the_browser_that_started_it(self) -> None:
        code, state = self.google.authorize(self.start(), SUB, ADDRESS)
        other = Browser(self.port)
        self.assert_failed(self.back(code, state, other), other)
        self.start(other)  # a browser with its own sign-in under way does not do either
        self.assert_failed(self.back(code, state, other), other)
        cookies = dict(self.browser.cookies)
        self.assertEqual(self.back(code, state).status, 303)
        self.browser.cookies = cookies
        self.assert_failed(self.back(code, state))

    def test_a_sign_in_that_took_longer_than_ten_minutes_is_refused(self) -> None:
        code, state = self.google.authorize(self.start(), SUB, ADDRESS)
        self.now += 601
        self.assert_failed(self.back(code, state))

    def assert_failed(self, answer: Answer, browser: Browser | None = None, status: int = 400) -> None:
        self.assertEqual(answer.status, status, answer.text)
        self.assertIn('Sign-in didn’t finish.', answer.text)
        self.assertIn('href="/crm/sign-in">', answer.text)
        self.assertIn('Try again', answer.text)
        self.assertNotIn('__Host-t6_crm', (browser or self.browser).cookies)

    def test_a_cancelled_sign_in_offers_to_try_again(self) -> None:
        state = parse_qs(urlsplit(self.start()).query)['state'][0]
        self.assert_failed(self.browser.request('GET', '/crm/callback?' + urlencode({'error': 'access_denied', 'state': state})))

    def test_google_not_answering_offers_to_try_again(self) -> None:
        code, state = self.google.authorize(self.start(), SUB, ADDRESS)
        self.google.close()
        self.assert_failed(self.back(code, state))
        self.assert_failed(self.browser.request('GET', '/crm/sign-in'), status=502)


class SessionTests(CrmWebCase):
    def setUp(self) -> None:
        super().setUp()
        self.assertEqual(self.sign_in().status, 303)
        self.cookie = dict(self.browser.cookies)

    def assert_ended(self) -> None:
        self.browser.cookies = dict(self.cookie)
        data = self.browser.post('/crm/data')
        self.assertEqual((data.status, 'name' in data.json), (401, False))
        self.assertIn('Sign in with Google', self.browser.request('GET', '/crm').text)

    def test_the_cookie_is_locked_down_and_only_its_hash_is_stored(self) -> None:
        browser = Browser(self.port)
        cookie = next(h for h in self.sign_in(browser=browser).headers.get_all('Set-Cookie') if h.startswith('__Host-t6_crm='))
        parts = [part.strip() for part in cookie.split(';')]
        self.assertEqual(sorted(parts[1:]), ['HttpOnly', 'Max-Age=1209600', 'Path=/', 'SameSite=Lax', 'Secure'])
        token = parts[0].partition('=')[2]
        stored = [row[0] for row in self.execute('SELECT token_hash FROM crm_sessions')]
        self.assertIn(hashlib.sha256(token.encode()).hexdigest(), stored)
        with sqlite3.connect(self.tmp / 't6.db') as db:
            self.assertNotIn(token, '\n'.join(db.iterdump()))

    def test_sign_out_ends_the_session(self) -> None:
        out = self.browser.post('/crm/sign-out')
        self.assertEqual((out.status, out.headers['Location']), (303, '/crm'))
        self.assertEqual(self.browser.cookies, {})
        self.assert_ended()

    def test_it_ends_14_days_after_the_sign_in_however_much_it_is_used(self) -> None:
        self.now += 14 * 24 * 3600 - 1
        self.assertEqual(self.browser.post('/crm/data').status, 200)
        self.now += 1
        self.assert_ended()

    def test_removing_the_permission_works_at_once(self) -> None:
        self.execute('DELETE FROM person_permissions WHERE person_id = ?', ADA)
        self.assert_ended()

    def test_an_inactive_person_loses_the_session_for_good(self) -> None:
        self.execute('UPDATE persons SET active = 0 WHERE id = ?', ADA)
        self.assert_ended()
        self.execute('UPDATE persons SET active = 1 WHERE id = ?', ADA)
        self.assert_ended()

    def test_changing_the_google_address_ends_the_session_for_good(self) -> None:
        self.set_google(ADA, email='ada.desk@example.com')
        self.assert_ended()
        self.assertEqual(self.sign_in(email='ada.desk@example.com').status, 303)
        self.assert_ended()  # the old cookie does not come back to life

    def test_removing_the_google_address_ends_the_session(self) -> None:
        self.set_google(ADA, remove=True)
        self.assert_ended()

    def test_a_request_from_another_site_is_refused(self) -> None:
        for headers in ({'Origin': 'https://other.example.com'}, {'Origin': 'null'}, {'Sec-Fetch-Site': 'cross-site'},
                        {'Sec-Fetch-Site': 'same-site'}):
            for path in ('/crm/data', '/crm/sign-out'):
                with self.subTest(path=path, headers=headers):
                    self.assertEqual(self.browser.post(path, **headers).status, 403)
        for path in ('/crm/data', '/crm/sign-out'):
            self.assertEqual(self.browser.request('POST', path, b'').status, 403, 'no Origin')
        self.assertEqual(self.browser.post('/crm/data').status, 200)

    def test_every_answer_says_not_to_store_frame_or_run_foreign_script(self) -> None:
        answers = [self.browser.request(method, path, body) for method, path, body in (
            ('GET', '/crm', None), ('GET', '/crm/sign-in', None), ('GET', '/crm/callback', None), ('POST', '/crm/data', b''),
            ('POST', '/crm/sign-out', b''), ('GET', '/crm/nothing', None), ('GET', '/crm/data', None), ('PUT', '/crm', b''),
            ('HEAD', '/crm', None), ('PATCH', '/crm/data', b''), ('POST', '/crm/data', b'x' * 8_001))]
        answers.append(self.browser.post('/crm/data'))
        for answer in answers:
            with self.subTest(status=answer.status):
                self.assertEqual(answer.headers.get_all('Cache-Control'), ['no-store'])
                self.assertEqual(answer.headers['X-Frame-Options'], 'DENY')
                policy = dict(part.strip().split(' ', 1) for part in answer.headers['Content-Security-Policy'].split(';'))
                self.assertEqual((policy['default-src'], policy['frame-ancestors']), ("'none'", "'none'"))
                self.assertRegex(policy['script-src'], r"^'sha256-[A-Za-z0-9+/=]+'$")

    def test_an_unusual_spelling_of_the_address_keeps_the_headers(self) -> None:
        for target in ('/crm#part', 'http://crm.example.com/crm'):
            answer = self.browser.request('GET', target)
            with self.subTest(target=target):
                self.assertEqual((answer.status, answer.headers['Cache-Control']), (200, 'no-store'))

    def test_the_page_runs_the_one_script_the_policy_allows(self) -> None:
        page = self.browser.request('GET', '/crm')
        for tag, directive in (('script', 'script-src'), ('style', 'style-src')):
            text = page.text.split(f'<{tag}>')[1].split(f'</{tag}>')[0]
            digest = base64.b64encode(hashlib.sha256(text.encode()).digest()).decode()
            self.assertIn(f"{directive} 'sha256-{digest}'", page.headers['Content-Security-Policy'])

    def test_each_sign_in_is_recorded_with_the_person_and_the_time(self) -> None:
        self.now += 60
        self.sign_in(browser=Browser(self.port))
        self.assertEqual(self.execute("SELECT project_id, actor, at FROM audit WHERE action = 'crm_sign_in' ORDER BY id"),
                         [(ADA, ADA, self.now - 60), (ADA, ADA, self.now)])


class LogTests(CrmWebCase):
    def test_no_address_token_code_or_cookie_is_in_a_log_line(self) -> None:
        output = io.StringIO()
        handler = logging.StreamHandler(output)
        root = logging.getLogger()
        level = root.level
        root.addHandler(handler)
        root.setLevel(logging.DEBUG)
        self.addCleanup(root.setLevel, level)
        self.addCleanup(root.removeHandler, handler)
        secret = []
        with redirect_stdout(output), redirect_stderr(output):
            for claims in ({}, {'email_verified': False}, {'exp': 0}):
                location = self.start()
                secret += [v[0] for k, v in parse_qs(urlsplit(location).query).items() if k in ('state', 'nonce', 'code_challenge')]
                code, state = self.google.authorize(location, SUB, ADDRESS, **claims)
                secret += self.browser.cookies.values()
                self.back(code, state)
                secret += self.browser.cookies.values()
            self.browser.post('/crm/data')
            self.browser.post('/crm/sign-out')
        logged = output.getvalue()
        self.assertIn('crm sign-in failed', logged)  # the log was on
        for text in (ADDRESS, CLIENT_SECRET, *self.google.issued, *secret):
            self.assertNotIn(text, logged)


class SettingsTests(CrmWebCase):
    def test_without_the_settings_the_page_says_sign_in_is_not_set_up(self) -> None:
        self.assertIsNone(CrmWebConfig.from_env({}, signin_client({})))
        browser = Browser(self.serve(None))
        page = browser.request('GET', '/crm')
        self.assertEqual(page.status, 200)
        self.assertIn('Sign-in is not set up.', page.text)
        self.assertEqual(page.headers['Cache-Control'], 'no-store')
        self.assertEqual((browser.request('GET', '/crm/sign-in').status, browser.post('/crm/data').status), (503, 503))

    def test_part_of_the_settings_or_an_address_that_is_not_https_names_the_setting_only(self) -> None:
        full = {'T6_CRM_PAGE_URL': PAGE, 'T6_GOOGLE_SIGNIN_CLIENT_ID': CLIENT_ID, 'T6_GOOGLE_SIGNIN_CLIENT_SECRET': CLIENT_SECRET}
        config = CrmWebConfig.from_env(full, signin_client(full))
        assert config is not None
        self.assertEqual((config.page_url, config.origin), (PAGE, ORIGIN))
        for name in full:
            for environ in ({name: full[name]}, {**full, name: ''}):
                with self.subTest(environ=sorted(environ)), self.assertRaises(ValueError) as error:
                    CrmWebConfig.from_env(environ, signin_client(environ))
                self.assertIn('T6_', str(error.exception))
                for value in full.values():
                    self.assertNotIn(value, str(error.exception))
        for address in ('http://crm.example.com/crm', 'https://crm.example.com/', 'https://crm.example.com/other/crm',
                        'https://crm.example.com/crm?x=1', 'https:///crm', 'https://crm.example.com:x/crm'):
            with self.subTest(address=address), self.assertRaises(ValueError) as error:
                CrmWebConfig.from_env({**full, 'T6_CRM_PAGE_URL': address}, signin_client(full))
            self.assertIn('T6_CRM_PAGE_URL', str(error.exception))
            self.assertNotIn('example', str(error.exception))

    def test_the_server_does_not_start_with_part_of_the_settings(self) -> None:
        env = {'T6_SERVER_MODE': 'full', 'T6_QUEUE_DB': str(self.tmp / 'server-queue'), 'T6_REGISTRY_DB': ':memory:',
               'T6_GOOGLE_SIGNIN_CLIENT_ID': CLIENT_ID}
        with patch.dict(os.environ, env, clear=True), patch('t6.apps.server.__main__.make_server'), \
                patch('t6.apps.server.__main__.threading.Thread'), self.assertRaisesRegex(ValueError, 'T6_CRM_PAGE_URL'):
            server_main()

    def test_the_edge_route_file_cannot_claim_the_web_app_paths(self) -> None:
        routes = self.tmp / 'routes.yaml'
        for path in ('/crm', '/crm/data', '/crm/anything'):
            routes.write_text('- {path: %s, verifier: sheets_hmac, secret_env: S, job_kind: k, queue: main}\n' % path)
            with self.subTest(path=path), self.assertRaises(ValueError):
                load_routes(str(routes), {'S': 'x'})


if __name__ == '__main__':
    unittest.main()
