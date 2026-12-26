"""CRM Sheet settings. Only the API and the main worker read them (ADR 0003)."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from t6.drives.sheets import GoogleSheetsSource, SheetSource
from t6.integrations.google.config import CREDENTIAL_VARIABLE

SHEET_VARIABLE = 'T6_CRM_SHEET_ID'


def crm_source(environ: Mapping[str, str]) -> SheetSource | None:
    """The CRM Sheet, or None when `T6_CRM_SHEET_ID` or the service account key file is unset (every CRM feature is then off)."""
    from t6.integrations.google.http import ServiceAccount, UrllibHttp
    sheet = (environ.get(SHEET_VARIABLE) or '').strip()
    if not sheet:
        return None
    if not environ.get(CREDENTIAL_VARIABLE):
        return None
    account = ServiceAccount.from_json(Path(environ[CREDENTIAL_VARIABLE]).read_text(encoding='utf-8'))
    return GoogleSheetsSource(sheet, account, UrllibHttp())


def missing_key_warning(environ: Mapping[str, str]) -> str | None:
    """The startup warning for a CRM Sheet that is set but cannot be opened because the service account key is not."""
    if (environ.get(SHEET_VARIABLE) or '').strip() and not environ.get(CREDENTIAL_VARIABLE):
        return f'{SHEET_VARIABLE} is set but {CREDENTIAL_VARIABLE} is not, so the CRM features are off'
    return None


@dataclass(frozen=True)
class CrmRoles:
    """Telegram user IDs of the people who get quote and billing reminders (not Persons)."""
    post_producer: frozenset[int] = frozenset()
    accountant: frozenset[int] = frozenset()
    finance_head: frozenset[int] = frozenset()

    @property
    def quote(self) -> frozenset[int]:
        return self.post_producer

    @property
    def billing(self) -> frozenset[int]:
        return self.post_producer | self.accountant | self.finance_head


def _telegram_ids(environ: Mapping[str, str], name: str) -> frozenset[int]:
    """A comma list of Telegram user IDs, like `T6_CLOSER_TELEGRAM_IDS`; junk raises ValueError."""
    return frozenset(int(part) for part in (environ.get(name) or '').split(',') if part.strip())


def crm_roles(environ: Mapping[str, str]) -> CrmRoles:
    return CrmRoles(_telegram_ids(environ, 'T6_CRM_POST_PRODUCER_TELEGRAM_IDS'), _telegram_ids(environ, 'T6_CRM_ACCOUNTANT_TELEGRAM_IDS'),
                    _telegram_ids(environ, 'T6_CRM_FINANCE_HEAD_TELEGRAM_IDS'))


LIVE_ROLES = ('post_producer', 'lead_owner', 'accountant')
BILL_DAYS_VARIABLE = 'T6_CRM_BILL_PAYMENT_DAYS'


@dataclass(frozen=True)
class CardSettings:
    """Who gets the CRM cards and commands (#980). Read by the API and the main worker."""
    on: bool = False
    roles: CrmRoles = CrmRoles()
    trial_person: str | None = None  # while set, only this Person, and people in a live role, get commands and cards
    live_roles: frozenset[str] = frozenset()  # the roles that have left the trial
    bill_days: int | None = None  # the payment period of a bill; bills are off without it (#990)

    @property
    def bills_on(self) -> bool:
        return self.on and self.bill_days is not None


def card_settings(environ: Mapping[str, str]) -> CardSettings:
    """A ValueError names a bad Telegram ID, an unknown name in `T6_CRM_LIVE_ROLES` or a bad `T6_CRM_BILL_PAYMENT_DAYS`."""
    live = [name.strip() for name in (environ.get('T6_CRM_LIVE_ROLES') or '').split(',') if name.strip()]
    for name in live:
        if name not in LIVE_ROLES:
            raise ValueError(f'T6_CRM_LIVE_ROLES: unknown role "{name}"; the roles are {", ".join(LIVE_ROLES)}')
    on = (environ.get('T6_CRM_CARDS') or '').strip() == '1'
    days = (environ.get(BILL_DAYS_VARIABLE) or '').strip() if on else ''
    if days and not days.isdecimal():
        raise ValueError(f'{BILL_DAYS_VARIABLE} must be a whole number of days')
    return CardSettings(on, crm_roles(environ) if on else CrmRoles(),
                        (environ.get('T6_CRM_DM_TRIAL_PERSON_ID') or '').strip() or None, frozenset(live), int(days) if days else None)
