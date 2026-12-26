"""Client for the Sixto gateway's `/notify`, `/edit`, `/react`, `/send-document` and `GET /notify/{ref}`, over a `Transport`."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import hashlib
import json
from typing import Any

from t6.apps.worker.client import Transport


class GatewayRejected(Exception):
    """The gateway refused a call."""

    def __init__(self, status: int, detail: str) -> None:
        super().__init__(f"gateway answered {status}: {detail}")
        self.status = status


class GatewayClient:
    def __init__(self, transport: Transport, secret: str) -> None:
        self._transport = transport
        self._headers = {"Authorization": f"Bearer {secret}", "Content-Type": "application/json"}

    def _call(self, method: str, path: str, body: Mapping[str, Any] | None = None, *, upload: tuple[bytes, str] | None = None) -> dict[str, Any]:
        if upload is not None:
            status, answer = self._transport.send(method, path, {**self._headers, "Content-Type": upload[1]}, upload[0])
        else:
            status, answer = self._transport.send(method, path, self._headers, json.dumps(body).encode() if body is not None else b"")
        if status not in {200, 202}:
            raise GatewayRejected(status, str(answer.get("detail", answer)))
        return answer

    def notify(
        self,
        chat: int,
        text: str,
        buttons: Sequence[Sequence[Mapping[str, str]]],
        key: str,
        topic: int | None = None,
        *, photo: str | None = None, expects_answer: bool | None = None,
    ) -> int:
        """Queue a message with inline buttons. Returns the gateway's reference for it.

        `topic` is a forum topic's ID. Leave it out for a chat with no topics or for General.
        `photo` is optional base64 file bytes; the text becomes its caption.
        `expects_answer` marks a private-chat message as waiting for a typed answer.
        """
        body: dict[str, Any] = {"to": chat, "text": text, "format": "html", "buttons": buttons, "idempotency_key": key}
        if topic is not None:
            body["topic"] = topic
        if photo is not None:
            body["photo"] = photo
        if expects_answer is not None:
            body["expects_answer"] = expects_answer
        return int(self._call("POST", "/notify", body)["message_ref"])

    def edit(self, message_ref: int, text: str, buttons: Sequence[Sequence[Mapping[str, str]]], key: str, *,
             expects_answer: bool | None = None) -> int:
        """Replace the text and buttons of a message sent earlier. No buttons removes them."""
        body = {"message_ref": message_ref, "text": text, "format": "html", "buttons": buttons, "idempotency_key": key}
        if expects_answer is not None:  # left out, the message stays waiting or not, as it was
            body["expects_answer"] = expects_answer
        return int(self._call("POST", "/edit", body)["message_ref"])

    def status(self, message_ref: int) -> dict[str, Any]:
        return self._call("GET", f"/notify/{message_ref}")

    def state(self, message_ref: int) -> tuple[str, int | None]:
        """`(queued|sent|failed, Telegram message id)` of a send or edit."""
        answer = self.status(message_ref)
        mid = answer.get("telegram_message_id")
        return str(answer["state"]), mid if isinstance(mid, int) else None

    def replace_subscriptions(self, subscriptions: list[dict[str, int | None]]) -> None:
        status, answer = self._transport.send("PUT", "/subscriptions", self._headers, json.dumps(subscriptions).encode())
        if status != 200:
            raise GatewayRejected(status, str(answer))

    def updates(self, after: int) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = self._call("GET", f"/updates?after={after}")["items"]
        return items

    def forward(self, from_chat: int, message_id: int, to: int, topic: int | None, key: str) -> int:
        body: dict[str, Any] = {'from_chat': from_chat, 'message_id': message_id, 'to': to, 'idempotency_key': key}
        if topic is not None:
            body['topic'] = topic
        return int(self._call('POST', '/forward', body)['message_ref'])

    def send_document(self, chat: int, filename: str, content: bytes, caption: str, key: str) -> int:
        """Queue one small file for a DM or chat, with a caption. `POST /send-document` of the gateway (t6-sixto-gateway #152).

        The gateway answers 202 at once; whether Telegram took it shows later in `state` and `status`. A person who never
        started Sixto makes the send fail there with `BlockedByUserError` in the error text, not here.
        """
        boundary = 't6-' + hashlib.sha256(key.encode()).hexdigest()[:24]
        payload = json.dumps({'to': chat, 'caption': caption, 'format': 'html', 'idempotency_key': key})
        head = f'--{boundary}\r\nContent-Disposition: form-data; name="payload"\r\nContent-Type: application/json\r\n\r\n{payload}\r\n'
        file_head = f'--{boundary}\r\nContent-Disposition: form-data; name="document"; filename="{filename}"\r\nContent-Type: text/csv\r\n\r\n'
        body = head.encode() + file_head.encode() + content + f'\r\n--{boundary}--\r\n'.encode()
        return int(self._call('POST', '/send-document', upload=(body, f'multipart/form-data; boundary={boundary}'))['message_ref'])

    def react(self, chat: int, message_id: int, emoji: str, key: str) -> int:
        """Put one emoji reaction on a message (Telegram's id), for example 👍 on a command. `POST /react` of the gateway."""
        body = {'chat': chat, 'message_id': message_id, 'emoji': emoji, 'idempotency_key': key}
        return int(self._call('POST', '/react', body)['message_ref'])

    def pin(self, message_ref: int, key: str) -> int:
        """Pin a message the gateway sent (its `/notify` reference) in its chat. `POST /pin`; the gateway reports a Telegram refusal as 4xx with the reason."""
        return int(self._call('POST', '/pin', {'message_ref': message_ref, 'idempotency_key': key}).get('message_ref', message_ref))

    def unpin(self, message_ref: int, key: str) -> int:
        """Unpin a message the gateway sent. `POST /unpin`, same shape as `pin`."""
        return int(self._call('POST', '/unpin', {'message_ref': message_ref, 'idempotency_key': key}).get('message_ref', message_ref))

    def delete(self, message_ref: int, after_seconds: int, key: str) -> int:
        """Delete a message the gateway sent after a delay (0 is at once); the gateway keeps the schedule over a restart. `POST /delete`."""
        body = {'message_ref': message_ref, 'after_seconds': after_seconds, 'idempotency_key': key}
        return int(self._call('POST', '/delete', body).get('message_ref', message_ref))
