"""Who may be signed in to the CRM web app (#1018, spec #978): Google accounts, sessions and the access list.

A session ends 14 days after the sign-in, at sign-out, when the Person's Google address is changed or removed
(`person set-google`), and once the Person is seen to be inactive. The `pipeline` permission is checked on every use.
"""
from __future__ import annotations

import hashlib
import secrets
from typing import Any

from t6.persons.person import People
from t6.projects.registry.sqlite import _audit

SESSION_SECONDS = 14 * 24 * 3600


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class CrmSessions:
    lifetime_seconds = SESSION_SECONDS

    def __init__(self, people: People) -> None:
        self.people = people

    def _may_see(self, db: Any, person_id: str) -> bool:
        return self.people._authorize(db, person_id, 'pipeline') is None

    def sign_in(self, account_id: str, email: str) -> str | None:
        """A new session token for the Person this verified Google account belongs to, or None when it is not on the access list.

        The stored account ID decides. Only while a Person has none is the address compared, and the first sign-in stores the ID.
        """
        registry = self.people.registry
        with registry._transaction() as db:
            row = db.execute('SELECT person_id FROM person_google WHERE account_id = ?', (account_id,)).fetchone()
            row = row or db.execute('SELECT person_id FROM person_google WHERE email = ? AND account_id IS NULL', (email.lower(),)).fetchone()
            if row is None or not self._may_see(db, row[0]):
                return None
            person_id, now, token = str(row[0]), registry._clock(), secrets.token_urlsafe(32)
            db.execute('UPDATE person_google SET account_id = ? WHERE person_id = ?', (account_id, person_id))
            db.execute('DELETE FROM crm_sessions WHERE expires_at <= ?', (now,))
            db.execute('INSERT INTO crm_sessions (token_hash, person_id, expires_at) VALUES (?, ?, ?)',
                       (_hash(token), person_id, now + SESSION_SECONDS))
            _audit(db, person_id, 'crm_sign_in', person_id, now, None, {})
        return token

    def person(self, token: str) -> str | None:
        """The Person of this session, if it is still running and they are still on the access list."""
        registry = self.people.registry
        with registry._transaction() as db:
            row = db.execute('SELECT s.person_id, p.active FROM crm_sessions s JOIN persons p ON p.id = s.person_id '
                             'WHERE s.token_hash = ? AND s.expires_at > ?', (_hash(token), registry._clock())).fetchone()
            if row is None:
                return None
            if not row[1]:
                db.execute('DELETE FROM crm_sessions WHERE person_id = ?', (row[0],))
                return None
            return str(row[0]) if self._may_see(db, row[0]) else None

    def sign_out(self, token: str) -> None:
        with self.people.registry._transaction() as db:
            db.execute('DELETE FROM crm_sessions WHERE token_hash = ?', (_hash(token),))
