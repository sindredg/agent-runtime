"""The API application: submit jobs, read them, follow their steps, cancel them,
and approve or deny a tool call that waits for a person. `GET /` is a status
page that lists the jobs and changes nothing (`runtime.api.page`).

There is no authentication. The service listens on localhost and answers
only requests addressed to it by an allowed name (package `allowed_hosts`).
"""

import asyncio
import json
import os
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any
from uuid import UUID

from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from sqlalchemy.ext.asyncio import AsyncEngine
from starlette.types import Receive, Scope, Send

from allowed_hosts import AllowedHosts
from runtime.api import page
from runtime.api.body import BodyLimit
from runtime.api.errors import DatabaseErrors
from runtime.api.models import (
    MAX_SEQ,
    Answer,
    JobList,
    JobSubmission,
    JobSummaryView,
    JobView,
    StepList,
    StepView,
    ValidationAnswer,
)
from runtime.config import API_POOL_OVERFLOW, API_POOL_SIZE, ApiConfig, allowed_hosts
from runtime.store.engine import create_engine
from runtime.store.jobs import (
    CancelRefused,
    InvalidTransition,
    JobNotFound,
    OtherQuestion,
    approve_job,
    cancel_job,
    create_job,
    deny_job,
    get_job,
)
from runtime.store.kinds import JobKind
from runtime.store.listing import list_jobs
from runtime.store.payload import InvalidPayload
from runtime.store.roles import check_app_role
from runtime.store.status import FINAL_STATUSES, JobStatus
from runtime.store.steps import StepKind, read_progress

# Most steps one request or one poll of the event stream reads.
MAX_PAGE = 1000
# A comment line is sent after this many silent seconds, so proxies and
# clients do not take a quiet stream for a dead one.
KEEP_ALIVE_SECONDS = 15.0
# Jobs in one page of the list: the most, and the number when none is asked for.
MAX_JOBS = 200
DEFAULT_JOBS = 50
# A 422 lists at most this many errors, and their total beside them.
MAX_ERRORS = 20
# Characters a 422 shows of a message, or of one part of an error's location.
# Every message the models write fits on its own. A longer one quotes text the
# client sent, such as a path.
MAX_ERROR_TEXT = 1000
CUT = " [cut] "


def _cut(text: str) -> str:
    """`text`, or its start and end around CUT.

    A message that quotes client text gives its reason first or last, so the
    reason is kept.
    """
    if len(text) <= MAX_ERROR_TEXT:
        return text
    head = (MAX_ERROR_TEXT - len(CUT)) // 2
    tail = MAX_ERROR_TEXT - len(CUT) - head
    return text[:head] + CUT + text[-tail:]


class EventStream(StreamingResponse):
    """A streaming response that calls `free` once it ends, however it ends."""

    def __init__(self, content: AsyncIterator[bytes], free: Callable[[], None]) -> None:
        super().__init__(
            content,
            media_type="text/event-stream",
            headers={"cache-control": "no-cache", "x-accel-buffering": "no"},
        )
        self.free = free

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self.free()


def _event(name: str, data: str, event_id: int | None = None) -> bytes:
    lines = [f"id: {event_id}"] if event_id is not None else []
    lines += [f"event: {name}", f"data: {data}", "", ""]
    return "\n".join(lines).encode()


def create_app(
    config: ApiConfig | None = None,
    *,
    poll_interval: float = 0.5,
    page_size: int = MAX_PAGE,
    keep_alive: float = KEEP_ALIVE_SECONDS,
) -> FastAPI:
    """Build the application.

    `config` defaults to the environment, read when the application starts.
    `poll_interval` is how often an event stream looks for new steps.
    """

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        app.state.config = config or ApiConfig.from_env()
        app.state.engine = create_engine(
            app.state.config.database_url,
            application_name="runtime-api",
            pool_pre_ping=True,
            pool_size=API_POOL_SIZE,
            max_overflow=API_POOL_OVERFLOW,
        )
        try:
            # Before the first request: an API connected as the owner
            # could change or delete steps (ADR 0013). `python -m
            # runtime.api` has waited for the database already.
            async with app.state.engine.connect() as conn:
                await check_app_role(conn)
            yield
        finally:
            await app.state.engine.dispose()

    # No Swagger UI or ReDoc page: each loads a script from a CDN, and a
    # script at the API's origin passes the Origin check. The status page is
    # the only HTML. `/openapi.json` stays.
    # Every route's 422 is described as `invalid_request` answers it, in
    # place of FastAPI's own, which has no `errors`.
    app = FastAPI(
        title="agent-runtime",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        responses={422: {"model": ValidationAnswer, "description": "A refused body or parameter"}},
    )
    # A middleware added later runs first: the host check, the body size, then
    # database errors.
    app.add_middleware(DatabaseErrors)
    app.add_middleware(BodyLimit)
    app.add_middleware(
        AllowedHosts,
        hosts=config.allowed_hosts if config is not None else allowed_hosts(os.environ),
    )

    def engine() -> AsyncEngine:
        found: AsyncEngine = app.state.engine
        return found

    # Event streams open now. One process serves the API.
    open_streams = 0

    def take_stream() -> Callable[[], None]:
        """Count one more open event stream, or refuse it with 429 at the limit.

        Returns the call that frees it; a second call does nothing.
        """
        nonlocal open_streams
        limit: int = app.state.config.max_event_streams
        if open_streams >= limit:
            raise HTTPException(
                status_code=429,
                detail=f"{limit} event streams are open, the most the API serves at once",
            )
        open_streams += 1
        freed = False

        def free() -> None:
            nonlocal open_streams, freed
            if not freed:
                freed = True
                open_streams -= 1

        return free

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, error: RequestValidationError) -> Response:
        """422 with what is wrong and where, without the rejected input as a field.

        The default handler includes the rejected input. Input that is not
        valid Unicode cannot be encoded into the response, and the request
        would end as a 500. A message may still quote a value, as `repr`
        does, which always encodes.

        At most MAX_ERRORS errors are listed, each text cut, with their total
        in `errors`. FastAPI 0.162 has made every error a dict before this
        runs (`ModelField.validate` in `fastapi/_compat/v2.py` calls
        `ValidationError.errors()`), so this cap cannot bound that list. The
        models bound it: a collection stops at its first bad element, and
        unknown keys are one error. The cap keeps the answer small whatever a
        model adds later.
        """
        errors = error.errors()
        detail = [
            {
                "loc": [_cut(part) if isinstance(part, str) else part for part in item["loc"]],
                "msg": _cut(item["msg"]),
                "type": item["type"],
            }
            for item in errors[:MAX_ERRORS]
        ]
        return Response(
            # json.dumps escapes everything outside ASCII, so this always encodes.
            content=json.dumps({"detail": detail, "errors": len(errors)}, default=str),
            status_code=422,
            media_type="application/json",
        )

    @app.exception_handler(InvalidPayload)
    async def invalid_payload(request: Request, error: InvalidPayload) -> JSONResponse:
        return JSONResponse(status_code=422, content={"detail": f"cannot be stored: {error}"})

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        """Liveness only: the process is up and serving. It does not check Postgres."""
        return {"status": "ok"}

    @app.post("/jobs", status_code=201)
    async def submit_job(submission: JobSubmission) -> JobView:
        settings: ApiConfig = app.state.config
        timeout = submission.timeout_seconds or settings.default_timeout_seconds
        async with engine().begin() as conn:
            job = await create_job(
                conn,
                spec=submission.spec(),
                token_budget=submission.token_budget or settings.default_token_budget,
                deadline=datetime.now(UTC) + timedelta(seconds=timeout),
                kind=JobKind(submission.kind),
            )
        return JobView.model_validate(job)

    @app.get("/jobs/{job_id}")
    async def read_job(job_id: UUID) -> JobView:
        async with engine().connect() as conn:
            job = await get_job(conn, job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="job not found")
        return JobView.model_validate(job)

    async def answer(job_id: UUID, question: int, *, approved: bool) -> JobView:
        """Record a person's answer to a job's question, and queue the job."""
        async with engine().begin() as conn:
            try:
                job = await (approve_job if approved else deny_job)(conn, job_id, question)
            except OtherQuestion as other:
                raise HTTPException(
                    status_code=409,
                    detail=f"job waits on question {other.waiting_on}, not on {question};"
                    f" read question {other.waiting_on} before you answer it",
                ) from None
            except InvalidTransition:
                found = await get_job(conn, job_id)
                if found is None:
                    raise HTTPException(status_code=404, detail="job not found") from None
                raise HTTPException(
                    status_code=409,
                    detail=f"job is {found.status.value}; only a job that needs approval"
                    f" can be {'approved' if approved else 'denied'}",
                ) from None
        return JobView.model_validate(job)

    @app.post("/jobs/{job_id}/approve")
    async def approve(job_id: UUID, body: Answer) -> JobView:
        """Approve the tool call that question `question` asks about.

        The question is the job's `approval_requested` step, by its `seq`
        (ADR 0012). It names the call and says why a person is asked. Either
        the tool needs approval before it runs (ADR 0011): nothing of the
        call has run. Or the call was interrupted and nobody can tell whether
        it happened (ADR 0005): approving means to run it again, knowing it
        may have run before. The approval covers one run. The job goes back
        to `queued`. A job that is not in `needs_approval`, or that waits on
        another question, is refused with 409 and nothing is written.
        """
        return await answer(job_id, body.question, approved=True)

    @app.post("/jobs/{job_id}/deny")
    async def deny(job_id: UUID, body: Answer) -> JobView:
        """Refuse the tool call that question `question` asks about (ADR 0011, 0012).

        The call does not run. The job goes back to `queued`; its next
        worker stores an error result for the call that says it was denied,
        and the job goes on. Refused with 409 as an approval is.
        """
        return await answer(job_id, body.question, approved=False)

    @app.post("/jobs/{job_id}/cancel")
    async def cancel(job_id: UUID, response: Response) -> JobView:
        """Cancel a job (ADR 0010).

        A job that no worker holds is `cancelled` at once: 200. A `running`
        job has its cancel requested: 202, and its worker stops it within a
        few seconds, killing a running sandboxed command. A job that is
        already cancelled answers 200. Other final jobs and permanently refused
        cancellation steps answer 409.
        """
        async with engine().begin() as conn:
            # Check even deferred triggers at the statement they guard. At
            # commit a refusal of the job update and of the step look alike.
            await conn.exec_driver_sql("SET CONSTRAINTS ALL IMMEDIATE")
            try:
                job, done = await cancel_job(conn, job_id)
            except JobNotFound:
                raise HTTPException(status_code=404, detail="job not found") from None
            except CancelRefused as error:
                raise HTTPException(
                    status_code=409, detail=f"database refused the cancel (SQLSTATE {error})"
                ) from None
            except InvalidTransition:
                found = await get_job(conn, job_id)
                status = found.status.value if found is not None else "gone"
                raise HTTPException(
                    status_code=409, detail=f"job is {status}; it cannot be cancelled"
                ) from None
        response.status_code = 200 if done else 202
        return JobView.model_validate(job)

    @app.get("/jobs/{job_id}/steps")
    async def read_job_steps(
        job_id: UUID,
        after: Annotated[int, Query(ge=0, le=MAX_SEQ)] = 0,
        limit: Annotated[int, Query(ge=1, le=MAX_PAGE)] = MAX_PAGE,
    ) -> StepList:
        """Steps with `seq` greater than `after`, in order, at most `limit`."""
        async with engine().connect() as conn:
            progress = await read_progress(conn, job_id, after_seq=after, limit=limit)
        if progress is None:
            raise HTTPException(status_code=404, detail="job not found")
        return StepList(steps=[StepView.model_validate(step) for step in progress[1]])

    @app.get("/jobs")
    async def read_jobs(
        status: JobStatus | None = None,
        before: UUID | None = None,
        limit: Annotated[int, Query(ge=1, le=MAX_JOBS)] = DEFAULT_JOBS,
    ) -> JobList:
        """Jobs, newest first, at most `limit`.

        `status` keeps the jobs in that status. `before` is a job id: the
        page holds the jobs older than it, so the last id of one page asks
        for the next. A page with fewer jobs than `limit` is the last. A job
        in `needs_approval` comes with its question. The spec and the lease
        are left out: `GET /jobs/{id}` has them.
        """
        async with engine().connect() as conn:
            found = await list_jobs(conn, status=status, before=before, limit=limit)
        return JobList(jobs=[JobSummaryView.model_validate(job) for job in found])

    @app.get("/", response_class=HTMLResponse)
    async def status_page(
        status: JobStatus | None = None,
        before: UUID | None = None,
        limit: Annotated[int, Query(ge=1, le=MAX_JOBS)] = DEFAULT_JOBS,
    ) -> HTMLResponse:
        """The jobs as `GET /jobs` lists them, as one HTML page with no form and no script."""
        async with engine().connect() as conn:
            found = await list_jobs(conn, status=status, before=before, limit=limit)
        return HTMLResponse(
            page.render(found, status=status, before=before, limit=limit), headers=page.HEADERS
        )

    @app.get("/jobs/{job_id}/events")
    async def follow_job(
        request: Request,
        job_id: UUID,
        after: Annotated[int, Query(ge=0, le=MAX_SEQ)] = 0,
        last_event_id: Annotated[int | None, Header(ge=0, le=MAX_SEQ)] = None,
    ) -> StreamingResponse:
        """Server-sent events: one `step` event per step, then one `end` event.

        Each step's event id is its `seq`. A client that lost the connection
        continues with `Last-Event-ID` or `?after=`. The stream ends when the
        job has a final status and every step was sent.

        A job that stops in `needs_approval` is not over. Each time it
        stops there the stream sends one `status` event that says so and
        stays open: the job goes on when
        a person approves or denies the call. Without the event a client would wait and
        could not tell why.

        At most `max_event_streams` are open at once; the next is refused with 429.
        """
        start = last_event_id if last_event_id is not None else after
        free = take_stream()
        try:
            async with engine().connect() as conn:
                if await read_progress(conn, job_id, after_seq=start, limit=1) is None:
                    raise HTTPException(status_code=404, detail="job not found")
        except BaseException:
            free()
            raise

        async def events() -> AsyncIterator[bytes]:
            last = start
            quiet_since = time.monotonic()
            # True while the client has been told that the job waits for approval.
            told_waiting = False
            # Whether a step other than a delivered notification came since the
            # last look at the status: the job may have stopped again. Kept
            # across full pages, which are read without a look.
            moved = False
            while not await request.is_disconnected():
                async with engine().connect() as conn:
                    progress = await read_progress(conn, job_id, after_seq=last, limit=page_size)
                if progress is None:
                    return
                status, steps = progress
                moved = moved or any(s.kind is not StepKind.NOTIFICATION_SENT for s in steps)
                for step in steps:
                    view = StepView.model_validate(step).model_dump(mode="json")
                    # json.dumps escapes everything outside ASCII. A raw
                    # U+2028 in the data would be read as a line end by
                    # clients that split lines the way Python does.
                    yield _event("step", json.dumps(view), step.seq)
                    last = step.seq
                if len(steps) == page_size:
                    # A full page: there may be more, so read on without waiting.
                    continue
                if status in FINAL_STATUSES:
                    yield _event("end", json.dumps({"status": status.value}))
                    return
                # Said once each time the job stops there, after its steps. A
                # job can stop there again between two polls, when it was
                # answered and its next call asks too. New steps show that.
                # A job that waits gets only one kind: the step that says its
                # question was delivered (ADR 0029), which is no new stop.
                waiting = status is JobStatus.NEEDS_APPROVAL
                if waiting and (moved or not told_waiting):
                    yield _event("status", json.dumps({"status": status.value}))
                told_waiting, moved = waiting, False
                if steps:
                    quiet_since = time.monotonic()
                elif time.monotonic() - quiet_since >= keep_alive:
                    yield b": keep-alive\n\n"
                    quiet_since = time.monotonic()
                await asyncio.sleep(poll_interval)

        return EventStream(events(), free)

    # FastAPI describes an added response in the route's media type. The
    # status page's 422 is JSON, as every other route's is.
    schema = app.openapi

    def openapi() -> dict[str, Any]:
        found = schema()
        content = found["paths"]["/"]["get"]["responses"]["422"]["content"]
        if "text/html" in content:
            content["application/json"] = content.pop("text/html")
        return found

    app.openapi = openapi  # type: ignore[method-assign]
    return app
