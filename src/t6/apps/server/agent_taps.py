"""The Person's tap for an AI agent's change of the group `tap` (#957, #958, spec #873): the card and what the tap does.

A confirm saves nothing: the change waits and the Person gets a card in their own Telegram chat. At the tap the API makes a new
Preview from the kept inputs and confirms it, so the Person's role checks apply again and the age of the first token does not matter.
A Preview that differs from the card's plan is shown on the card, which asks again. A verb without a Preview is run at the tap,
and its card shows the inputs. `project start`, `project link-chat` and `project unlink-chat` have an Approval: its card is the tap.
"""
from __future__ import annotations

import html
import json
import logging
import re
from typing import TYPE_CHECKING, Any

from t6.apps.server.agent_changes import TAP_SECONDS, AgentChanges, Change
from t6.projects.registry.sqlite import AUDIT_AGENT
from t6.verbs import Done, NeedsPerson, Outcome, PersonGetInput, ProjectGetInput, Refused, Verb

if TYPE_CHECKING:
    from t6.apps.ops.operator.store import Action
    from t6.approval import Approvals
    from t6.apps.server.verbs import VerbAPI
    from t6.domain.events import JsonValue

LOG = logging.getLogger(__name__)
# These send an Approval card of their own, which is the tap. Its Approval's rule decides who may tap.
APPROVAL_CARD = {('project', 'start'), ('project', 'link-chat'), ('project', 'unlink-chat')}
# Plan values that differ in every Preview of the same inputs, so they are left out of the comparison. A new Media location gets
# its ID at each Preview; a Timeline's generated stamp is kept under the change's idempotency key, so it stays.
_NEW_IN_EVERY_PLAN = {('media', 'link'): ('media_id',), ('frameio', 'project link'): ('media_id',)}
_MAX_PLAN = 3000  # Telegram takes 4096 characters in a message
_ID = re.compile(r't6[pn]_[0-9a-f]+')


def previews(entry: Verb) -> bool:
    """Whether the verb answers a Preview that a later confirm saves."""
    return 'confirm' in entry.input_model.model_fields


def _same_plan(entry: Verb, shown: Any, fresh: Any) -> bool:
    ignored = _NEW_IN_EVERY_PLAN.get((entry.noun, entry.verb), ())

    def compared(plan: Any) -> Any:
        return {k: v for k, v in plan.items() if k not in ignored} if isinstance(plan, dict) else plan
    return bool(compared(shown) == compared(fresh))


class AgentTaps:
    def __init__(self, api: 'VerbAPI') -> None:
        self.api = api

    @staticmethod
    def waiting() -> NeedsPerson:
        return NeedsPerson(reason="This change waits for the Person's tap on the Telegram card, and nothing is saved yet. Tell them, "
                                  "and read how it ended with change get. For an Approval card, the Approval's rule decides who taps.")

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

    def ask_approval(self, change: Change) -> Outcome:
        """Send the Approval card of a previewed `project start` or chat link and keep the change until the Approval is decided."""
        app = self.api.tap_app
        if app is None or app._operator is None:
            return Refused(rule='config', reason='Operator cards are not configured')
        store = AgentChanges(self.api.people.registry)
        entry = self.api.entry_of(change.verb)
        if (entry.noun, entry.verb) == ('project', 'start'):
            started = self._request_start(change, entry)
            if isinstance(started, Refused):
                if started.rule != 'change_pending':
                    store.finish(change, started.model_dump(mode='json'), ai_group='tap')
                return started
            approval_id = started
        else:
            approval_id = change.plan['approval_id']
        approval = self._approvals().get(approval_id)
        assert approval is not None
        expires_at = self.api.people.registry._clock() + TAP_SECONDS
        if approval['state'] == 'requested':
            action, _ = app._operator.offer_approval(approval)
            expires_at = action.expires_at
            app._deliver(action.token, action.version)
        store.wait_for_tap(change.id, expires_at, {'approval_id': approval_id})
        return self.settle(change.id) or self.waiting()

    def _request_start(self, change: Change, entry: Verb) -> str | Refused:
        """Confirm the planned Start, which only requests its Approval; the Approval ID, or why there is none."""
        assert change.inputs is not None and change.job_id is not None
        seen = {'agent': change.agent}
        found = self._body(self.api._run(entry, {**change.inputs, 'job': change.job_id}, change.person, seen))
        if found.get('outcome') == 'preview':
            found = self._body(self.api._run(entry, {**change.inputs, 'confirm': found['token']}, change.person, seen))
        if found.get('outcome') != 'done':
            return Refused(rule=str(found.get('rule') or 'step'), reason=str(found.get('reason') or 'The Start was not requested'))
        approval_id = found['result'].get('approval_id')
        if not approval_id:
            return Refused(rule='change_pending', reason=f'The plan is not ready; read it with project start and job {change.job_id}, then confirm')
        return str(approval_id)

    def settle(self, change_id: str) -> Outcome | None:
        """End a change that waits for an Approval once that is decided, and carry it out; None while it still waits.

        The caller holds no result yet: `change get`, `change confirm` and the Approval card's tap all come here.
        """
        store = AgentChanges(self.api.people.registry)
        change = store.get(change_id)
        if change is None or change.state != 'waiting_for_tap':
            return None
        entry = self.api.entry_of(change.verb)
        if (entry.noun, entry.verb) not in APPROVAL_CARD:
            return None
        approval = self._approvals().get(change.plan['approval_id'])
        assert approval is not None
        if approval['state'] == 'requested':
            return None
        declined = approval['state'] == 'denied'
        result: Outcome
        if declined:
            result = Refused(rule='change_declined', reason=f"The Approval was denied: {approval['reason']}")
        elif (entry.noun, entry.verb) == ('project', 'start'):
            from t6.projects.start import ProjectStartStore
            assert change.job_id is not None
            found = ProjectStartStore(self.api.people.registry, self.api.people.tokens).job_result(change.job_id, actor=change.person)
            assert isinstance(found, Done)
            if found.result['state'] == 'failed':
                result = Refused(rule='start', reason=found.result['reason'])
            elif found.result['state'] == 'applied':
                result = found
            else:  # the worker has not applied it yet
                store.wait_for_tap(change.id, self.api.people.registry._clock() + TAP_SECONDS)
                return None
        else:
            result = self._link_chat(change, entry)
        store.finish(change, result.model_dump(mode='json'), ai_group='tap', declined=declined)
        return result

    def approval_decided(self, approval_id: str) -> None:
        for change in AgentChanges(self.api.people.registry).waiting_on(approval_id):
            with self.api.change_lock(change):
                self.settle(change)

    def _link_chat(self, change: Change, entry: Verb) -> Outcome:
        """Write the chat link of a granted Approval, from the request its Preview kept; the age of that token does not matter."""
        from t6.chat_link import ChatLinks
        if refusal := self._switched_off(change) or self.api.people.authorize(change.person, entry.role):
            return refusal
        with self.api.people.registry._transaction() as db:
            row = db.execute("SELECT request FROM chat_link_previews WHERE approval_id = ? AND json_extract(request, '$.idempotency_key') = ?",
                             (change.plan['approval_id'], change.idempotency_key)).fetchone()
        if row is None:
            return Refused(rule='preview', reason='Preview not found')
        token = AUDIT_AGENT.set(change.agent)
        try:
            return ChatLinks(self.api.people.registry, self.api.people.tokens).write(**json.loads(row[0]), allow_expired=True)
        finally:
            AUDIT_AGENT.reset(token)

    def _approvals(self) -> 'Approvals':
        from t6.approval import Approvals
        return Approvals(self.api.people.registry, self.api.people.tokens)

    def _switched_off(self, change: Change) -> Refused | None:
        agent = next((a for a in self.api.ai_agents.values() if (a.person, a.agent) == (change.person, change.agent)), None)
        if agent is None or not (agent.real_names and self.api._reads_unmasked(change.person)):
            return Refused(rule='ai_agent_off', reason='This AI agent may no longer make changes')
        return None

    def decide(self, change_id: str, confirmed: bool) -> dict[str, JsonValue]:
        """Carry out the Person's tap; the answer is the card's result. The operator card has checked who tapped."""
        store = AgentChanges(self.api.people.registry)
        with self.api.change_lock(change_id):
            change = store.get(change_id)
            if change is None or change.state == 'expired':
                return {'outcome': 'expired'}
            if change.result is None:
                result = self._run(change) if confirmed else Refused(rule='change_declined', reason='The Person declined the change').model_dump(mode='json')
                if result.get('outcome') == 'preview':  # the data changed: nothing is saved, and the card asks about the new plan
                    store.replan(change.id, result['plan'])
                    return {'outcome': 'changed'}
                store.finish(change, result, ai_group='tap', declined=not confirmed)
            else:
                result = change.result  # a tap that was carried out, then delivered again
        if result.get('rule') == 'change_declined':
            return {'outcome': 'declined'}
        if result.get('outcome') == 'done':
            return {'outcome': 'saved'}
        return {'outcome': 'refused', 'reason': result.get('reason') or 'The command did not finish'}

    def _run(self, change: Change) -> dict[str, Any]:
        """Carry out the kept inputs as the Person, naming the agent: a new Preview, then its confirm when the plan is the one shown.

        A different plan is returned unconfirmed. A verb without a Preview is run as it is.
        """
        api = self.api
        if refusal := self._switched_off(change):
            return refusal.model_dump(mode='json')
        entry, seen = api.entry_of(change.verb), {'agent': change.agent}
        assert change.inputs is not None
        body = self._body(api._run(entry, change.inputs, change.person, seen))
        if body.get('outcome') == 'preview' and _same_plan(entry, change.plan, body['plan']):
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
        asked = int(str(params.get('asked') or 0))
        if asked:
            head += '\n<b>The data changed since the last card. Nothing was saved.</b>'
        if change is None or change.plan is None:
            return head + '\nThis change is no longer waiting.', []
        labels: dict[str, str] = {}
        lines = [f'{name}: {self._shown(value, labels)}' for name, value in change.plan.items() if name != 'idempotency_key' and value is not None]
        plan = '\n'.join(lines)
        if len(plan) > _MAX_PLAN:
            plan = plan[:_MAX_PLAN] + '\n(cut: too long to show in full)'
        return f'{head}\n\n{html.escape(plan)}\n\nSave this change?', [[('Confirm', f'yes{asked or ""}'), ('Decline', 'no')]]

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
