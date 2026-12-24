"""The Person's tap for an AI agent's change of the group `tap` (#957, spec #873): the operator card and what the tap does.

A confirm saves nothing: the change waits and the Person gets a card in their own Telegram chat. At the tap the API makes a new
Preview from the kept inputs and confirms it, so the Person's role checks apply again and the age of the first token does not matter.
"""
from __future__ import annotations

import html
import json
import logging
import re
from typing import TYPE_CHECKING, Any

from t6.apps.server.agent_changes import TAP_SECONDS, AgentChanges, Change
from t6.verbs import NeedsPerson, Outcome, PersonGetInput, ProjectGetInput, Refused, Verb

if TYPE_CHECKING:
    from t6.apps.ops.operator.store import Action
    from t6.apps.server.verbs import VerbAPI
    from t6.domain.events import JsonValue

LOG = logging.getLogger(__name__)
# These send an Approval card of their own, which is to be the tap (#958).
_APPROVAL_CARD = {('project', 'start'), ('project', 'link-chat'), ('project', 'unlink-chat')}
_MAX_PLAN = 3000  # Telegram takes 4096 characters in a message
_ID = re.compile(r't6[pn]_[0-9a-f]+')


def waits_for_tap(entry: Verb) -> bool:
    """Whether an AI agent may ask for the tap: a `tap` verb with a Preview. The others come with #958."""
    return entry.ai_group == 'tap' and 'confirm' in entry.input_model.model_fields and (entry.noun, entry.verb) not in _APPROVAL_CARD


class AgentTaps:
    def __init__(self, api: 'VerbAPI') -> None:
        self.api = api

    @staticmethod
    def waiting() -> NeedsPerson:
        return NeedsPerson(reason="This change waits for the Person's tap on the Telegram card, and nothing is saved yet. Tell them, "
                                  "and read how it ended with change get.")

    def ask(self, change: Change) -> Outcome:
        """Send the card of a previewed change to the Person's own chat and keep the change until the tap."""
        app = self.api.tap_app
        if app is None or app._operator is None:
            return Refused(rule='config', reason='Operator cards are not configured')
        person = self.api.people.get(change.person)
        if person is None or person['telegram_id'] is None:
            return Refused(rule='telegram', reason='The Person has no Telegram ID, so there is no chat to send the card to')
        action = app._operator.offer_agent_change(change.id, agent=change.agent, verb=change.verb, person=change.person,
                                                  chat=person['telegram_id'], ttl=TAP_SECONDS)
        AgentChanges(self.api.people.registry).wait_for_tap(change.id, action.expires_at)
        app._deliver(action.token, action.version)
        return self.waiting()

    def decide(self, change_id: str, confirmed: bool) -> dict[str, JsonValue]:
        """Carry out the Person's tap; the answer is the card's result. The operator card has checked who tapped."""
        store = AgentChanges(self.api.people.registry)
        with self.api.change_lock(change_id):
            change = store.get(change_id)
            if change is None or change.state == 'expired':
                return {'outcome': 'expired'}
            if change.result is None:
                result = self._run(change) if confirmed else Refused(rule='change_declined', reason='The Person declined the change').model_dump(mode='json')
                store.finish(change, result, ai_group='tap', declined=not confirmed)
            else:
                result = change.result  # a tap that was carried out, then delivered again
        if result.get('rule') == 'change_declined':
            return {'outcome': 'declined'}
        if result.get('outcome') == 'done':
            return {'outcome': 'saved'}
        return {'outcome': 'refused', 'reason': result.get('reason') or 'The command did not finish'}

    def _run(self, change: Change) -> dict[str, Any]:
        """A new Preview of the kept inputs, then its confirm, as the Person and naming the agent."""
        api = self.api
        agent = next((a for a in api.ai_agents.values() if (a.person, a.agent) == (change.person, change.agent)), None)
        if agent is None or not (agent.real_names and api._reads_unmasked(change.person)):
            return Refused(rule='ai_agent_off', reason='This AI agent may no longer make changes').model_dump(mode='json')
        entry, seen = api.entry_of(change.verb), {'agent': change.agent}
        assert change.inputs is not None
        body = self._body(api._run(entry, change.inputs, change.person, seen))
        if body.get('outcome') == 'preview':
            body = self._body(api._run(entry, {**change.inputs, 'confirm': body['token']}, change.person, seen))
        return body

    @staticmethod
    def _body(response: Any) -> dict[str, Any]:
        if response.status == 200:
            return dict(response.body)
        return Refused(rule='input', reason='The kept inputs are no longer valid').model_dump(mode='json')

    def card(self, action: 'Action') -> tuple[str, list[list[tuple[str, str]]]]:
        """The card's HTML and buttons. The plan is read from the change, so it is gone once the change is finished."""
        params = action.params
        head = f"<b>AI agent change</b>\nAgent: {html.escape(str(params['agent']))}\nCommand: {html.escape(str(params['verb']))}"
        if action.state == 'done':
            result = action.result or {}
            line = {'saved': 'Saved.', 'declined': 'Declined. Nothing was saved.', 'expired': 'This card expired. Nothing was saved.',
                    'refused': f"Not saved: {result.get('reason')}"}.get(str(result.get('outcome')), str(result.get('outcome')))
            return f'{head}\n<b>{html.escape(line)}</b>', []
        change = AgentChanges(self.api.people.registry).get(str(params['change']))
        if change is None or change.plan is None:
            return head + '\nThis change is no longer waiting.', []
        labels: dict[str, str] = {}
        lines = [f'{name}: {self._shown(value, labels)}' for name, value in change.plan.items() if name != 'idempotency_key' and value is not None]
        plan = '\n'.join(lines)
        if len(plan) > _MAX_PLAN:
            plan = plan[:_MAX_PLAN] + '\n(cut: too long to show in full)'
        return f'{head}\n\n{html.escape(plan)}\n\nSave this change?', [[('Confirm', 'yes'), ('Decline', 'no')]]

    def _shown(self, value: Any, labels: dict[str, str]) -> str:
        """A plan value as text, with each Project and Person ID named."""
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)

        def named(found: re.Match[str]) -> str:
            identifier = found.group()
            if identifier not in labels:
                labels[identifier] = self._label(identifier)
            return labels[identifier]
        return _ID.sub(named, text)

    def _label(self, identifier: str) -> str:
        """`Name [CODE]` of a Project or the name of a Person; the ID when there is no name to show."""
        noun = 'project' if identifier.startswith('t6p_') else 'person'
        inputs = ProjectGetInput(project=identifier) if noun == 'project' else PersonGetInput(person_id=identifier)
        found: dict[str, Any] = {}
        try:
            read = self.api._typed_read(noun, 'get', inputs)
            found = read.model_dump(mode='json')['result'][noun] if read.outcome == 'done' else {}
        except Exception:  # the name is a courtesy: the card must still go out when Notion does not answer
            LOG.warning('No name for a %s on an AI agent card', noun, exc_info=True)
        name, code = str(found.get('name') or '').strip(), found.get('code')
        if noun == 'project' and not code:
            project = self.api.people.registry.get(identifier)
            code = project.code if project else None
        return ' '.join(part for part in (name, f'[{code}]' if code else '') if part) or identifier
