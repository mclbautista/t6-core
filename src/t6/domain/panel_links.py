"""The links a list copy shows, and what a token may look like (spec #739, #749). Pure: no database, no network.

A link is the bot's main Mini App form `https://t.me/<bot>?startapp=<token>`. The short-name form (`/<bot>/<app>`) fell
back to the bot's DM in the 2026-11-25 live test. Telegram allows at most 64 characters of `A-Z a-z 0-9 _ -` in `startapp`.
"""
from __future__ import annotations

import re

__all__ = ["TOKEN_MAX_CHARS", "is_token", "panel_url"]

TOKEN_MAX_CHARS = 64

_TOKEN = re.compile(r"[A-Za-z0-9_-]{1,64}")
_BOT = re.compile(r"[A-Za-z][A-Za-z0-9_]{2,31}")


def is_token(value: object) -> bool:
    return isinstance(value, str) and _TOKEN.fullmatch(value) is not None


def panel_url(bot_username: str, token: str) -> str:
    """`https://t.me/<bot>?startapp=<token>`. `bot_username` may carry a leading `@`."""
    bot = bot_username.removeprefix("@")
    if _BOT.fullmatch(bot) is None:
        raise ValueError(f"not a Telegram bot username: {bot_username!r}")
    if not is_token(token):
        raise ValueError("a panel token is 1 to 64 base64url characters")
    return f"https://t.me/{bot}?startapp={token}"
