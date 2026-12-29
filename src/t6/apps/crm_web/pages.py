"""The CRM web app's screens. They hold no data; the words and colours are those of the approved mockup (#978).

The one script and the one style sheet are allowed by their hashes, so no script from anywhere else can run.
"""
from __future__ import annotations

import base64
import hashlib

_STYLE = """
body{margin:0;background:#F9F9F9;color:#1A1A1A;font:16px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,Arial,sans-serif}
a{color:#1A1A1A}a:hover{color:#B80F0A}
:focus-visible{outline:2px solid #B80F0A;outline-offset:2px}
.screen{border-top:4px solid #B80F0A;min-height:100vh;box-sizing:border-box;display:flex;align-items:center;justify-content:center;padding:32px 20px}
.card{width:100%;max-width:400px;box-sizing:border-box;background:#FFF;border:1px solid #D1D1D1;border-radius:6px;padding:36px 32px;display:flex;flex-direction:column;gap:20px}
.brand{font-weight:700;font-size:18px;letter-spacing:.18em}
.mark{display:inline-block;padding:2px 8px;margin-right:12px;background:#000;color:#FFF;border-radius:6px;letter-spacing:normal}
h1{margin:0;font-size:24px;line-height:1.25}
.google{display:flex;align-items:center;justify-content:center;gap:12px;min-height:48px;padding:0 16px;color:#1F1F1F;border:1px solid #747775;border-radius:6px;font-weight:600;text-decoration:none}
.hint{margin:0;color:#5C5C5C;font-size:15px}
header{background:#000;color:#D0D0D0;border-bottom:4px solid #B80F0A;min-height:60px;padding:0 20px;display:flex;align-items:center;justify-content:space-between;gap:16px;font-size:14px}
header form{display:flex;align-items:center;gap:16px;margin:0}
header button{min-height:44px;padding:0;border:0;background:none;color:#FFF;font:inherit;text-decoration:underline;text-underline-offset:3px;cursor:pointer}
main.data{max-width:1216px;margin:0 auto;padding:24px 20px}
"""

_SCRIPT = """
fetch("/crm/data", {method: "POST"}).then(async answer => {
  if (answer.status === 401) { location.replace("/crm"); return; }
  if (!answer.ok) throw new Error();
  const data = await answer.json();
  document.getElementById("name").textContent = data.name || "";
  document.getElementById("note").textContent = "You are signed in.";
}).catch(() => { document.getElementById("note").textContent = "Could not load. Reload the page to try again."; });
"""

_GOOGLE_MARK = (
    '<svg aria-hidden="true" width="20" height="20" viewBox="0 0 48 48">'
    '<path fill="#EA4335" d="M24 9.5c3.54 0 6.71 1.22 9.21 3.6l6.85-6.85C35.9 2.38 30.47 0 24 0 14.62 0 6.51 5.38 2.56 13.22l7.98 6.19C12.43 13.72 17.74 9.5 24 9.5z"/>'
    '<path fill="#4285F4" d="M46.98 24.55c0-1.57-.15-3.09-.38-4.55H24v9.02h12.94c-.58 2.96-2.26 5.48-4.78 7.18l7.73 6c4.51-4.18 7.09-10.36 7.09-17.65z"/>'
    '<path fill="#FBBC05" d="M10.53 28.59c-.48-1.45-.76-2.99-.76-4.59s.27-3.14.76-4.59l-7.98-6.19C.92 16.46 0 20.12 0 24c0 3.88.92 7.54 2.56 10.78l7.97-6.19z"/>'
    '<path fill="#34A853" d="M24 48c6.48 0 11.93-2.13 15.89-5.81l-7.73-6c-2.15 1.45-4.92 2.3-8.16 2.3-6.26 0-11.57-4.22-13.47-9.91l-7.98 6.19C6.51 42.62 14.62 48 24 48z"/>'
    '</svg>')


def _hash(text: str) -> str:
    return "'sha256-" + base64.b64encode(hashlib.sha256(text.encode()).digest()).decode() + "'"


SECURITY_HEADERS = (
    ('Cache-Control', 'no-store'),
    ('X-Frame-Options', 'DENY'),
    ('X-Content-Type-Options', 'nosniff'),
    ('Referrer-Policy', 'same-origin'),
    ('Content-Security-Policy', f"default-src 'none'; script-src {_hash(_SCRIPT)}; style-src {_hash(_STYLE)}; "
                                "connect-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"),
)
"""Sent with every answer under `/crm` (by `t6.apps.server.http`): not stored, not shown inside another site, no script from elsewhere."""


def _document(title: str, body: str) -> str:
    return ('<!doctype html>\n<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">\n'
            f'<title>{title}</title><style>{_STYLE}</style></head>\n<body>{body}</body></html>\n')


def _card(title: str, heading: str, rest: str = '') -> str:
    return _document(title, '<div class="screen"><main class="card"><div class="brand"><span class="mark">T6</span>CRM</div>'
                            f'<h1>{heading}</h1>{rest}</main></div>')


def _google_button(words: str) -> str:
    return f'<a class="google" href="/crm/sign-in">{_GOOGLE_MARK}{words}</a>'


SIGN_IN = _card('Sign in', 'Sign in to see the pipeline',
                _google_button('Sign in with Google') + '<p class="hint">You stay signed in on this browser for 2&nbsp;weeks.</p>')
NOT_ON_LIST = _card('Not on the access list', 'This Google account isn’t on the access list.', _google_button('Use another account'))
FAILED = _card('Sign in', 'Sign-in didn’t finish.', _google_button('Try again'))
NOT_SET_UP = _card('Sign in', 'Sign-in is not set up.')
SIGNED_IN = _document('CRM', '<header><span class="brand">CRM</span><form method="post" action="/crm/sign-out">'
                             '<span id="name"></span><button type="submit">Sign out</button></form></header>'
                             f'<main class="data"><p id="note">Loading...</p></main><script>{_SCRIPT}</script>')
