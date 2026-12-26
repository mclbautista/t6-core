"""Google's OpenID Connect server flow with `state`, `nonce` and PKCE. The addresses and keys come from the discovery document."""
from __future__ import annotations

import base64
import hashlib
import http.client
import json
import urllib.request
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

DISCOVERY_URL = 'https://accounts.google.com/.well-known/openid-configuration'
TIMEOUT_SECONDS = 10.0
CLOCK_SKEW_SECONDS = 60.0


class SignInFailed(Exception):
    """Google did not answer, or what came back is not to be trusted. The message holds no address, token or code."""


@dataclass(frozen=True, slots=True)
class Account:
    account_id: str
    email: str
    email_verified: bool


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + '=' * (-len(text) % 4))


def _fetch(url: str, form: dict[str, str] | None = None) -> dict[str, Any]:
    data = None if form is None else urlencode(form).encode()
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data=data), timeout=TIMEOUT_SECONDS) as response:
            answer = json.loads(response.read())
    except (OSError, http.client.HTTPException, ValueError):
        raise SignInFailed('Google did not answer') from None
    if not isinstance(answer, dict):
        raise SignInFailed('Google answered with something else')
    return answer


class GoogleSignIn:
    def __init__(self, client_id: str, client_secret: str, redirect_uri: str, discovery_url: str) -> None:
        self.client_id, self.client_secret = client_id, client_secret
        self.redirect_uri, self.discovery_url = redirect_uri, discovery_url

    def authorization_url(self, state: str, nonce: str, verifier: str) -> str:
        endpoint = _fetch(self.discovery_url).get('authorization_endpoint')
        if not isinstance(endpoint, str):
            raise SignInFailed('the discovery document has no sign-in address')
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b'=').decode()
        return endpoint + '?' + urlencode({
            'client_id': self.client_id, 'redirect_uri': self.redirect_uri, 'response_type': 'code', 'scope': 'openid email',
            'state': state, 'nonce': nonce, 'code_challenge': challenge, 'code_challenge_method': 'S256', 'prompt': 'select_account'})

    def account(self, code: str, verifier: str, nonce: str, now: float) -> Account:
        """Exchange the code for the ID token and check it: signature, issuer, audience, expiry and nonce."""
        found = _fetch(self.discovery_url)
        try:
            token = _fetch(found['token_endpoint'], {
                'grant_type': 'authorization_code', 'code': code, 'code_verifier': verifier, 'redirect_uri': self.redirect_uri,
                'client_id': self.client_id, 'client_secret': self.client_secret})['id_token']
            claims = self._verified(token, _fetch(found['jwks_uri'])['keys'])
            issuer = found['issuer']
            # Google documents that its tokens may name the issuer without the scheme.
            if claims['iss'] not in (issuer, issuer.removeprefix('https://')):
                raise SignInFailed('the token is from another issuer')
            if claims['aud'] != self.client_id or claims.get('azp', self.client_id) != self.client_id:
                raise SignInFailed('the token was made for another app')
            if not now < float(claims['exp']) + CLOCK_SKEW_SECONDS:
                raise SignInFailed('the token has expired')
            if claims['nonce'] != nonce:
                raise SignInFailed('the token answers another sign-in')
            account_id, email = claims['sub'], claims.get('email', '')
            if not isinstance(account_id, str) or not account_id or not isinstance(email, str):
                raise SignInFailed('the token names no account')
            return Account(account_id, email, claims.get('email_verified') is True)
        except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
            raise SignInFailed('Google answered with something else') from None

    @staticmethod
    def _verified(token: str, keys: list[dict[str, Any]]) -> dict[str, Any]:
        head, body, signature = token.split('.')
        header = json.loads(_unb64(head))
        if header['alg'] != 'RS256':
            raise SignInFailed('the token is not signed the way Google signs')
        key = next((k for k in keys if k['kid'] == header['kid']), None)
        if key is None:
            raise SignInFailed('the token is signed with an unknown key')
        public = rsa.RSAPublicNumbers(int.from_bytes(_unb64(key['e']), 'big'), int.from_bytes(_unb64(key['n']), 'big')).public_key()
        try:
            public.verify(_unb64(signature), f'{head}.{body}'.encode(), padding.PKCS1v15(), hashes.SHA256())
        except InvalidSignature:
            raise SignInFailed('the signature of the token is wrong') from None
        claims = json.loads(_unb64(body))
        if not isinstance(claims, dict):
            raise SignInFailed('the token has no claims')
        return claims
