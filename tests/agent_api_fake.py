"""An in-memory stand-in for the t6 agent API (moved from resolve-automation, #860): the same `agent_*` methods as `t6.client.Client`."""
from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from t6.client import APIError
from t6.integrations.resolve.agent_jobs import fingerprint


class FakeAPI:
    def __init__(self) -> None:
        self.jobs: list[dict[str, Any]] = []
        self.calls: list[tuple[str, Any]] = []
        self.ended: dict[int, str] = {}      # job id -> "reported" | "failed" | "refused"
        self.reports: dict[int, dict[str, Any]] = {}
        self.failures: dict[int, tuple[str, Any]] = {}
        self.checked: set[int] = set()
        self.heartbeats: list[dict[str, Any]] = []
        self.claim_lost = False
        self.heartbeat_down = False

    def queue(self, kind: str, payload: dict[str, Any]) -> int:
        job_id = len(self.jobs) + 1
        self.jobs.append({"job_id": job_id, "kind": kind, "payload": payload, "dedupe_key": f"k{job_id}", "token": f"t{job_id}", "attempt": 1})
        return job_id

    def agent_claim(self, kinds: Sequence[str] | None = None) -> dict[str, Any] | None:
        self.calls.append(("claim", None if kinds is None else list(kinds)))
        for job in self.jobs:
            if job["job_id"] not in self.ended and not job.get("claimed") and (kinds is None or job["kind"] in kinds):
                job["claimed"] = True
                return {k: v for k, v in job.items() if k != "claimed"}
        return None

    def agent_heartbeat(self, report: dict[str, Any]) -> None:
        if self.heartbeat_down:
            raise APIError("API unreachable")
        self.heartbeats.append(report)

    def agent_extend(self, job_id: int, token: str) -> None:
        self.calls.append(("extend", job_id))
        if self.claim_lost:
            raise APIError("claim lost", 409)

    def agent_check(self, job_id: int, token: str, state: dict[str, Any]) -> None:
        self.calls.append(("check", job_id))
        job = self.jobs[job_id - 1]
        if fingerprint(state) != job["payload"]["fingerprint"]:
            self.ended[job_id] = "refused"
            raise APIError('API returned HTTP 409: {"error": "fingerprint_mismatch"}', 409)
        self.checked.add(job_id)

    def agent_report(self, job_id: int, token: str, data: dict[str, Any]) -> None:
        self.calls.append(("report", job_id))
        job = self.jobs[job_id - 1]
        if job["kind"] == "resolve.apply" and job_id not in self.checked:
            raise APIError("not checked", 400)
        self.reports[job_id] = data
        self.ended[job_id] = "reported"

    def agent_fail(self, job_id: int, token: str, reason: str, data: dict[str, Any] | None = None) -> None:
        self.calls.append(("fail", job_id))
        self.failures[job_id] = (reason, data)
        self.ended[job_id] = "failed"
