"""The `vfxprep_write` grant: one Person, one Package, until a time (#781).

A grant is live while it is not revoked and its expiry is in the future. Nothing ends it but the clock, so no job is needed;
the expiry entry is written to the Package's activity the first time anyone reads or checks the Package after the expiry,
stamped with the expiry time itself.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

PERMISSION = 'vfxprep_write'
"""Not a row of `person_permissions`: it has a scope and an expiry, so it lives in `vfxprep_grants`."""
EXPIRY_ACTOR = 'system'


def parse_until(text: Any, now: float) -> float:
    """An ISO-8601 time with an offset, in the future."""
    try:
        parsed = datetime.fromisoformat(text.replace('Z', '+00:00')) if isinstance(text, str) else None
    except ValueError:
        parsed = None
    if parsed is None or parsed.tzinfo is None:
        raise ValueError('Use an ISO time with an offset, such as 2026-12-05T18:00:00+08:00')
    if parsed.timestamp() <= now:
        raise ValueError('The grant must end in the future')
    return parsed.timestamp()


def is_live(db: Any, person: str, package: str, now: float) -> bool:
    return db.execute('SELECT 1 FROM vfxprep_grants WHERE person_id = ? AND package_id = ? AND revoked_at IS NULL AND expires_at > ?',
                      (person, package, now)).fetchone() is not None


def expire_due(db: Any, now: float, package: str | None = None) -> None:
    """Write the expiry of every ended-by-time grant not yet logged, at its own expiry time."""
    from t6.registry.sqlite import _audit
    rows = db.execute('SELECT person_id, package_id, expires_at FROM vfxprep_grants '
                      'WHERE revoked_at IS NULL AND expiry_logged = 0 AND expires_at <= ? AND (? IS NULL OR package_id = ?) ORDER BY expires_at',
                      (now, package, package)).fetchall()
    for person, package_id, expires_at in rows:
        _audit(db, package_id, 'vfxprep_grant_expired', EXPIRY_ACTOR, expires_at, {'person_id': person, 'package': package_id},
               {'person_id': person, 'package': package_id, 'expired': True}, summary=f'vfxprep_write grant to {person} expired')
        db.execute('UPDATE vfxprep_grants SET expiry_logged = 1 WHERE person_id = ? AND package_id = ?', (person, package_id))


def grant(db: Any, person: str, package: str, until: float, actor: str, now: float) -> dict[str, Any]:
    from t6.registry.sqlite import _audit
    expire_due(db, now, package)
    before = db.execute('SELECT expires_at FROM vfxprep_grants WHERE person_id = ? AND package_id = ? AND revoked_at IS NULL AND expires_at > ?',
                        (person, package, now)).fetchone()
    db.execute('INSERT INTO vfxprep_grants (person_id, package_id, granted_by, granted_at, expires_at, revoked_at, expiry_logged) VALUES (?, ?, ?, ?, ?, NULL, 0) '
               'ON CONFLICT(person_id, package_id) DO UPDATE SET granted_by = excluded.granted_by, granted_at = excluded.granted_at, '
               'expires_at = excluded.expires_at, revoked_at = NULL, expiry_logged = 0', (person, package, actor, now, until))
    after = {'person_id': person, 'package': package, 'expires_at': until}
    _audit(db, package, 'vfxprep_grant', actor, now, {'expires_at': before[0]} if before else None, after,
           summary=f'vfxprep_write granted to {person} until {datetime.fromtimestamp(until).astimezone().isoformat(timespec="minutes")}')
    return after


def revoke(db: Any, person: str, package: str, actor: str, now: float) -> bool:
    """End a live grant now. False when there is none."""
    from t6.registry.sqlite import _audit
    expire_due(db, now, package)
    if not is_live(db, person, package, now):
        return False
    db.execute('UPDATE vfxprep_grants SET revoked_at = ? WHERE person_id = ? AND package_id = ?', (now, person, package))
    _audit(db, package, 'vfxprep_revoke', actor, now, {'person_id': person, 'package': package}, {'person_id': person, 'package': package, 'revoked': True},
           summary=f'vfxprep_write revoked from {person}')
    return True
