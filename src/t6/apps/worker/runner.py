"""Run one job at a time from one named queue."""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping
from typing import Protocol
from threading import Event, Thread
from urllib.error import URLError

from t6.domain.events import JsonValue
from t6.apps.worker.client import WorkerJob

Handler = Callable[[WorkerJob], JsonValue]
"""Does the work for one job and returns its result. Raising fails the attempt."""

RETRY_SECONDS = 30.0


class Refused(Exception):
    """Raised by a handler to fail the job for good, with no retry. Its text is the reason."""


class WorkerQueue(Protocol):
    def claim(self, queue: str, lease_seconds: float = 60.0, kinds: Collection[str] | None = None) -> WorkerJob | None: ...
    def ack(self, job: WorkerJob, result: JsonValue = None) -> None: ...
    def fail(self, job: WorkerJob, reason: str, retry_in: float | None = None) -> None: ...
    def extend(self, job: WorkerJob, lease_seconds: float = 60.0) -> None: ...


class Worker:
    """Claims jobs from `queue` and runs the handler registered for each kind.

    Handlers must be safe to run twice: delivery is at-least-once. It claims only
    the kinds it has handlers for, so a job it cannot run stays queued, untouched
    and with no try used, for a worker that can (#360). If a server that does not
    filter by kind still hands one over, that job is failed without retry.
    """

    def __init__(
        self,
        client: WorkerQueue,
        queue: str,
        handlers: Mapping[str, Handler],
        lease_seconds: float = 60.0,
        internal_client: WorkerQueue | None = None,
    ) -> None:
        self._clients = [client] if internal_client is None else [client, internal_client]
        self._next_client = 0
        self._queue = queue
        self._handlers = dict(handlers)
        self._lease_seconds = lease_seconds

    def run_once(self) -> bool:
        """Pull and finish one job. False when the queue had nothing due."""
        job = None
        for offset in range(len(self._clients)):
            index = (self._next_client + offset) % len(self._clients)
            client = self._clients[index]
            try:
                job = client.claim(self._queue, self._lease_seconds, self._handlers.keys())
            except (OSError, URLError):
                if len(self._clients) == 1:
                    raise
                continue
            if job is not None:
                self._next_client = (index + 1) % len(self._clients)
                break
        if job is None:
            return False
        self._finish(client, job)
        return True

    @property
    def has_internal_client(self) -> bool:
        return len(self._clients) > 1

    def run_internal_once(self) -> bool:
        """Pull and finish one job from the internal client only. False when it has nothing due or there is none."""
        if not self.has_internal_client:
            return False
        client = self._clients[1]
        job = client.claim(self._queue, self._lease_seconds, self._handlers.keys())
        if job is None:
            return False
        self._finish(client, job)
        return True

    def _finish(self, client: WorkerQueue, job: WorkerJob) -> None:
        handler = self._handlers.get(job.kind)
        if handler is None:
            client.fail(job, f"no handler for {job.kind}")
            return
        stop = Event()
        def renew() -> None:
            while not stop.wait(self._lease_seconds / 3):
                try:
                    client.extend(job, self._lease_seconds)
                except Exception:  # noqa: BLE001 - a lost lease is rejected when finishing
                    return
        thread = Thread(target=renew, daemon=True)
        thread.start()
        try:
            result = handler(job)
        except Refused as refusal:
            stop.set()
            thread.join()
            client.fail(job, str(refusal)[:300])
        except Exception as error:  # noqa: BLE001 - any handler failure is a failed attempt
            stop.set()
            thread.join()
            client.fail(job, f"{type(error).__name__}: {error}"[:300], retry_in=RETRY_SECONDS)
        else:
            stop.set()
            thread.join()
            client.ack(job, result)
