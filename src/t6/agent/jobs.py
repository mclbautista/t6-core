"""One claimed job, and the Resolve plan, apply and markers handlers (plan and apply moved from resolve-automation's executor, #860;
markers is the read behind `/tl` and `/tlsync`, #870).

A handler takes a `Job` and a `connect` (one fresh `scriptapp` connection per job) and returns an outcome word: `done`, `refused`,
`invalid`, `failed` or `lost`. `run_job` is the guard every runner uses: a handler bug fails the job instead of leaving it claimed.
"""
from __future__ import annotations

import datetime as dt
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol

from t6.client import APIError
from t6.integrations.resolve.markers import timeline_markers

from . import backtrack, operations
from .session import Refused, ResolveBlocked, Session
from .state import read_state

PLAN, APPLY, MARKERS, OBSERVE = "resolve.plan", "resolve.apply", "resolve.markers", "resolve.observe"
NO_STAMPED = "No timeline of the Resolve project carries that stamp"
DUPLICATE = "More than one timeline carries that stamp (a duplicate)"


class ClaimEnded(Exception):
    """The claim is gone, or the API already ended the job (a refused check): stop, write nothing more."""


class JobClient(Protocol):
    """The four agent calls a running job makes (`t6.client.Client`, or the child process's line to the agent)."""

    def agent_extend(self, job_id: int, token: str) -> None: ...
    def agent_check(self, job_id: int, token: str, state: dict[str, Any]) -> None: ...
    def agent_report(self, job_id: int, token: str, data: dict[str, Any]) -> None: ...
    def agent_fail(self, job_id: int, token: str, reason: str, data: dict[str, Any] | None = None) -> None: ...


def ended_by_refusal(error: APIError) -> bool:
    """A 409 from `agent_check` that names a fingerprint mismatch (the job has ended refused); any other 409 is a lost claim."""
    return error.status == 409 and "fingerprint_mismatch" in str(error)


def utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


@dataclass
class Job:
    data: Mapping[str, Any]
    client: JobClient
    now: Callable[[], dt.datetime] = utc_now
    note: Callable[[dict[str, Any]], None] = field(default=lambda recorded: None)
    """Tells the agent what is recorded so far (the restore point), so a kill can fail the job with it."""
    restore_root: str | None = None
    """Where the restore point goes when the apply carries no `turnover` (a Timeline stamp has no Package, #863)."""

    @property
    def id(self) -> int:
        return int(self.data["job_id"])

    @property
    def kind(self) -> str:
        return str(self.data["kind"])

    @property
    def token(self) -> str:
        return str(self.data["token"])

    @property
    def payload(self) -> Mapping[str, Any]:
        payload: Mapping[str, Any] = self.data["payload"]
        return payload

    def extend(self) -> None:
        try:
            self.client.agent_extend(self.id, self.token)
        except APIError as error:
            if error.status == 409:
                raise ClaimEnded("claim lost") from error
            raise

    def report(self, data: dict[str, Any]) -> None:
        self.client.agent_report(self.id, self.token, data)

    def fail(self, reason: str, data: dict[str, Any] | None = None) -> None:
        try:
            self.client.agent_fail(self.id, self.token, reason[:300], data)
        except APIError as error:
            if error.status != 409:
                raise


def run_job(handler: Callable[[Job], str], job: Job) -> str:
    """Run a handler; a lost claim is `lost`, any other error fails the job (`failed`)."""
    try:
        return handler(job)
    except ClaimEnded:
        return "lost"
    except Exception as error:  # a handler bug must not leave the job claimed
        job.fail(f"Agent error: {error}")
        return "failed"


def _require_project(session: Session, job: Job) -> None:
    """The job's project must be the one open in this session (a name, or a `<database>/<folder>/<project>` ref ending in it); the agent
    never loads a project (#579 rule 1: a project open on another Mac blocks the call behind a modal prompt there)."""
    wanted = str(job.payload.get("resolve_project"))
    if session.project.GetName() != wanted.rsplit("/", 1)[-1]:
        raise Refused(f"The open Resolve project is {session.project.GetName()!r}, not {wanted!r}")


def handle_plan(job: Job, connect: Callable[[], Any]) -> str:
    try:
        with Session(connect()) as session:
            _require_project(session, job)
            state = read_state(session)
            session.restore_main()
            job.report({"resolve_version": session.version(), "state": state})
    except (Refused, ResolveBlocked) as error:
        job.fail(str(error))
        return "failed"
    return "done"


def handle_markers(job: Job, connect: Callable[[], Any]) -> str:
    """Read the markers of the timeline carrying the job's stamp, in the project already open in Resolve; the report is the timeline and its
    markers, without the stamp marker. Another project open fails the job with `project_not_open`: the agent never loads a project, switches
    database or saves (#579 rules 1 to 5), and writes nothing. The timeline is found by its stamp, read both ways (`first_frame_stamp`)."""
    try:
        with Session(connect()) as session:
            wanted, open_now = str(job.payload.get("resolve_project")), str(session.project.GetName())
            if open_now != wanted.rsplit("/", 1)[-1]:
                raise Refused(f"project_not_open: The Resolve project open on this Mac is {open_now!r}, not {wanted!r}; the agent never loads a project")
            stamp = str(job.payload.get("stamp"))
            found = [t for t in session.timelines() if operations.first_frame_stamp(t)[1] == stamp]
            if len(found) != 1:
                raise Refused(DUPLICATE if found else NO_STAMPED)
            read = timeline_markers(found[0], stamp)
    except (Refused, ResolveBlocked) as error:
        job.fail(str(error))
        return "failed"
    job.report({"uuid": read.uuid, "name": read.name, "stamp": read.stamp, "markers": [
        {"frame": m.frame, "color": m.color, "name": m.name, "note": m.note, "duration": m.duration, "timecode": m.timecode} for m in read.markers]})
    return "done"


def handle_apply(job: Job, connect: Callable[[], Any]) -> str:
    """Re-read, check the fingerprint with the API, write the backtrack point, apply, validate, report. The main timeline is current on every path."""
    recorded: dict[str, Any] = {}
    try:
        with Session(connect()) as session:
            recorded["resolve_version"] = session.version()
            _require_project(session, job)
            ops = operations.validate(job.payload.get("operations"))
            job.extend()
            try:
                job.client.agent_check(job.id, job.token, read_state(session))
            except APIError as error:
                if error.status == 409:  # the API ended the job refused (fingerprint) or the claim is gone; nothing was written
                    return "refused" if ended_by_refusal(error) else "lost"
                raise
            finally:
                session.restore_main()
            turnover = job.payload.get("turnover") or job.restore_root
            recorded["restore_point"] = backtrack.write_restore_point(session, str(turnover), str(job.payload.get("verb", "apply")), job.now())
            job.note(dict(recorded))
            for op in ops:
                job.extend()
                operations.apply_one(session, op)
            validation = operations.verify(read_state(session), ops, session.restore_main())
            job.report({**recorded, "validation": validation})
            return "done" if validation["ok"] else "invalid"
    except ClaimEnded:
        return "lost"
    except Exception as error:
        job.fail(str(error) or type(error).__name__, recorded or None)
        return "failed"
