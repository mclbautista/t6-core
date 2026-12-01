"""Check a Telegram Mini App's `initData` with Telegram's Ed25519 public key (spec #739, #749; ADR 0003).

No bot token is used or needed: Telegram signs the data for third parties with its own key, and the check needs the bot id and
that public key. The check is the one tried on 2026-11-25:

    data_check_string = f"{bot_id}:WebAppData\\n" + "\\n".join(f"{k}={v}" for k, v in sorted(fields) if k not in ("hash", "signature"))
    Ed25519.verify(public_key, b64url_decode(signature), data_check_string)

`cryptography` (extra `server`) is imported when a check runs, as `t6.google.http` does.
"""
from __future__ import annotations

import base64
import binascii
import json
from dataclasses import dataclass
from urllib.parse import parse_qsl

__all__ = ["InitData", "InitDataError", "parse_public_key", "verify_init_data"]

MAX_AGE_SECONDS = 3600.0
"""An `auth_date` older than this is refused (spec #739: 1 hour)."""
MAX_FUTURE_SECONDS = 300.0
MAX_CHARS = 4096


class InitDataError(Exception):
    """The `initData` is not acceptable. `reason` is `malformed`, `signature` or `stale`."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class InitData:
    user_id: int
    auth_date: int
    start_param: str | None


def parse_public_key(text: str) -> bytes:
    """A 32-byte Ed25519 public key written as 64 hex characters or as base64url (Telegram publishes hex)."""
    value = text.strip()
    try:
        raw = bytes.fromhex(value) if len(value) == 64 else base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    except (ValueError, binascii.Error):
        raw = b""
    if len(raw) != 32:
        raise ValueError("the Telegram public key must be 32 bytes, as 64 hex characters or base64url")
    return raw


def data_check_string(bot_id: int, fields: dict[str, str]) -> bytes:
    lines = [f"{key}={value}" for key, value in sorted(fields.items()) if key not in ("hash", "signature")]
    return (f"{bot_id}:WebAppData\n" + "\n".join(lines)).encode()


def verify_init_data(raw: object, *, public_key: bytes, bot_id: int, now: float, max_age: float = MAX_AGE_SECONDS) -> InitData:
    if not isinstance(raw, str) or not raw or len(raw) > MAX_CHARS:
        raise InitDataError("malformed")
    pairs = parse_qsl(raw, keep_blank_values=True)
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise InitDataError("malformed")  # a repeated key could hide a value from the check
    signature = fields.get("signature", "")
    try:
        signed = base64.urlsafe_b64decode(signature + "=" * (-len(signature) % 4)) if signature else b""
    except (ValueError, binascii.Error):
        signed = b""
    if len(signed) != 64:
        raise InitDataError("signature")
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    try:
        Ed25519PublicKey.from_public_bytes(public_key).verify(signed, data_check_string(bot_id, fields))
    except InvalidSignature:
        raise InitDataError("signature") from None
    try:
        auth_date = int(fields["auth_date"])
        user = json.loads(fields["user"])
        user_id = user["id"]
    except (KeyError, ValueError, TypeError):
        raise InitDataError("malformed") from None
    if type(user_id) is not int:
        raise InitDataError("malformed")
    if now - auth_date > max_age or auth_date - now > MAX_FUTURE_SECONDS:
        raise InitDataError("stale")
    return InitData(user_id, auth_date, fields.get("start_param"))
