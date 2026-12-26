"""A stand-in for Google sign-in on 127.0.0.1: discovery, keys and the token endpoint, with its own RSA key."""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from http_helper import start_test_server

CLIENT_ID = 'client-id.apps.example.com'
CLIENT_SECRET = 'client-secret-value'
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b'=').decode()


class FakeGoogle:
    def __init__(self, clock: Any) -> None:
        self.clock = clock
        self.codes: dict[str, dict[str, Any]] = {}
        self.issued: list[str] = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                if self.path == '/.well-known/openid-configuration':
                    self.answer(200, {'issuer': fake.url, 'authorization_endpoint': fake.url + '/auth',
                                      'token_endpoint': fake.url + '/token', 'jwks_uri': fake.url + '/certs'})
                elif self.path == '/certs':
                    numbers = KEY.public_key().public_numbers()
                    self.answer(200, {'keys': [{'kty': 'RSA', 'alg': 'RS256', 'kid': 'key-1',
                                                'n': b64(numbers.n.to_bytes(256, 'big')), 'e': b64(numbers.e.to_bytes(3, 'big'))}]})
                else:
                    self.answer(404, {})

            def do_POST(self) -> None:  # noqa: N802
                form = {k: v[0] for k, v in parse_qs(self.rfile.read(int(self.headers['Content-Length'])).decode()).items()}
                grant = fake.codes.pop(form.get('code', ''), None)
                challenge = b64(hashlib.sha256(form.get('code_verifier', '').encode()).digest())
                if (grant is None or form.get('client_id') != CLIENT_ID or form.get('client_secret') != CLIENT_SECRET
                        or form.get('grant_type') != 'authorization_code' or form.get('redirect_uri') != grant['redirect_uri']
                        or challenge != grant['challenge']):
                    self.answer(400, {'error': 'invalid_grant'})
                    return
                self.answer(200, {'id_token': grant['id_token'], 'access_token': 'unused'})

            def answer(self, status: int, body: dict[str, Any]) -> None:
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.url = f'http://127.0.0.1:{self.server.server_port}'
        self.thread = start_test_server(self.server)

    def close(self) -> None:
        """Stop answering. Safe to call again."""
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def authorize(self, location: str, sub: str, email: str, *, key: Any = KEY, header: dict[str, Any] | None = None,
                  **claims: Any) -> tuple[str, str]:
        """The person picks an account on the page `location` names: the `code` and `state` Google sends back."""
        query = {k: v[0] for k, v in parse_qs(urlsplit(location).query).items()}
        now = int(self.clock())
        payload = {'iss': self.url, 'aud': query['client_id'], 'sub': sub, 'email': email, 'email_verified': True,
                   'iat': now, 'exp': now + 3600, 'nonce': query['nonce'], **claims}
        signed = '.'.join(b64(json.dumps(part).encode()) for part in (header or {'alg': 'RS256', 'kid': 'key-1'}, payload))
        token = signed + '.' + b64(key.sign(signed.encode(), padding.PKCS1v15(), hashes.SHA256()))
        code = 'code-' + secrets.token_hex(8)
        self.codes[code] = {'id_token': token, 'challenge': query['code_challenge'], 'redirect_uri': query['redirect_uri']}
        self.issued += [code, token]
        return code, query['state']
