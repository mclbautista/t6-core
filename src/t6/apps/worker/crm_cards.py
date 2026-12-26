"""`crm.deliver`: put a CRM card's current text and buttons in Telegram (#980), as `operator.deliver` does for operator cards."""
from __future__ import annotations

from t6.domain.events import JobKind, JsonValue
from t6.projects.registry.sqlite import SqliteProjectRegistry
from t6.studios.cards import CrmCards
from t6.apps.worker.client import WorkerJob
from t6.apps.worker.gateway import GatewayClient
from t6.apps.worker.runner import Handler


class CrmCardDelivery:
    """The first delivery sends the card; later ones edit it. Keys carry the version, so a job run twice sends nothing twice."""

    def __init__(self, registry: SqliteProjectRegistry, gateway: GatewayClient, *, on: bool) -> None:
        self._cards = CrmCards(registry)
        self._gateway = gateway
        self._on = on

    def handlers(self) -> dict[str, Handler]:
        return {JobKind.CRM_DELIVER.value: self.deliver}

    def deliver(self, job: WorkerJob) -> JsonValue:
        if not self._on:
            return {'skipped': 'CRM cards are off'}
        return self.send(str(job.payload['token']))

    def send(self, token: str) -> JsonValue:
        card = self._cards.get(token)
        if card is None:
            return {'skipped': 'no such card'}
        first = card.message_id is None
        asks = 'ask' in card.state
        if first or card.message_ref is None:
            ref = self._gateway.notify(card.chat_id, card.text, card.buttons, f'crm-card:{token}', expects_answer=asks)
            self._cards.queued(token, ref)
        else:
            ref = self._gateway.edit(card.message_ref, card.text, card.buttons, f'crm-edit:{token}:{card.version}', expects_answer=asks)
        state, message_id = self._gateway.state(ref)
        if state != 'sent' or message_id is None:
            raise RuntimeError(f'gateway message {ref} is {state}')
        if first:
            self._cards.delivered(token, ref, message_id)
            if card.version > 1:  # the card changed before it was sent: the sent message may show an older version
                edited = self._gateway.edit(ref, card.text, card.buttons, f'crm-edit:{token}:{card.version}', expects_answer=asks)
                state, _ = self._gateway.state(edited)
                if state != 'sent':
                    raise RuntimeError(f'gateway message {edited} is {state}')
        return {'delivered': card.version, 'message_ref': ref}
