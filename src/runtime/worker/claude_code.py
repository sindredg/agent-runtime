"""Run a `claude_code` job: the coding agent in one container for the whole job (ADR 0042).

Each claim starts one container, after it removed the job's containers of
earlier claims. The session id is picked at the first start and kept in the
step log. A later start resumes the session when its file is in the
workspace, and starts it again under the same id when it is not. The prompt
reaches the coding agent on standard input, from a file the worker writes
into the workspace without following a link.

The worker removes its own container on cancel, deadline, stop, a lost lease
and at the end. Without a worker, `timeout` in the container ends it at the
job's deadline. It is the container's PID 1: the coding agent cannot stop
it with a signal (ADR 0044), nor slow it with a scheduling call (ADR 0045).

The workspace is measured before the start and every `watch_interval`
seconds while the container runs (ADR 0043). Over its limits, or not
measurable in time, the job fails and its container goes. A workspace is
removed only once the worker saw its container's removal succeed.
"""

import asyncio
import json
import logging
import math
import os
from collections.abc import Awaitable, Callable, Coroutine
from datetime import datetime
from functools import partial
from pathlib import Path, PurePosixPath
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import AsyncEngine

from runtime.api.models import RESERVED_PATHS, UNUSED_FIELDS, refused_model
from runtime.config import ClaudeCodeConfig
from runtime.sandbox.docker import REQUEST_TIMEOUT, Docker, DockerError, SandboxError
from runtime.sandbox.output import Frames
from runtime.sandbox.runner import (
    KILL_MARGIN,
    KIND_LABEL,
    SHELL,
    WORKDIR,
    SandboxSettings,
    container_body,
    remove_all,
    remove_older,
    under_timeout,
)
from runtime.spec import JobSpec
from runtime.store.clock import seconds_until
from runtime.store.jobs import Job
from runtime.store.kinds import JobKind
from runtime.store.status import FINAL_STATUSES, JobStatus
from runtime.store.steps import Step, StepKind
from runtime.tools.sandboxed import over_limits
from runtime.worker.agent import AgentSettings
from runtime.worker.halt import Halt, Halted, HaltReason
from runtime.worker.held_job import (
    Dropped,
    HeldJob,
    JobFailed,
    Outcome,
    cut,
    hold,
    race,
    read_log,
    run_held,
    storable,
    stored,
)
from runtime.worker.lease import Lease
from runtime.worker.workspace import (
    holds_regular_file,
    open_workspace,
    prepare_workspace,
    remove_workspace,
    write_private_file,
)

log = logging.getLogger("runtime.worker")

# The coding agent's home, and the directory of what the worker hands it, at
# the top of the workspace. The API refuses a seed file under either.
HOME = ".home"
RUNTIME = ".runtime"
PROMPT = "prompt"
# Where the coding agent keeps a session, below its home: one directory per
# working directory, named by the path with `/` as `-`.
SESSIONS = (".claude", "projects", "-workspace")
# The prompt of a start that resumes a session.
CONTINUE = "The session was interrupted. Continue the task."
# Debian's tini in the coding agent's image. It runs below `timeout` as a
# subreaper (`-s`), so it reaps the processes the agent leaves orphaned.
TINI_PROGRAM = "/usr/bin/tini"
# The coding agent uses its own tools without asking, inside the container
# (ADR 0040), and takes no MCP server from a settings file. The tool list is
# one argument.
PERMISSION_MODE = "bypassPermissions"
TOOLS = ("Bash", "Edit", "Read", "Write", "Glob", "Grep")
# Set by the worker for any image, as defaults: no telemetry, error reports
# or other traffic beside the model's, and no update of its own binary. A
# settings file's `env`, which the agent can write, can replace them.
ENVIRONMENT = ("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1", "DISABLE_AUTOUPDATER=1")
# The longest stdout line read. The `result` line holds the model's whole
# final text. A longer line is skipped and counted.
LINE_LIMIT = 1024 * 1024
# The end of stderr kept for a failure's reason.
STDERR_TAIL = 4096


class Transcript:
    """What the coding agent printed: its last `result` line on stdout, and the end of stderr.

    Stdout is read as lines of JSON. A line over `line_limit` bytes is
    skipped and counted; any other line that is not a JSON object is
    ignored.
    """

    def __init__(self, line_limit: int = LINE_LIMIT, tail_limit: int = STDERR_TAIL) -> None:
        self.line_limit = line_limit
        self.tail_limit = tail_limit
        self.result: dict[str, Any] | None = None
        # Lines over the limit.
        self.skipped = 0
        self._frames = Frames()
        self._line = bytearray()
        # The current line passed the limit: the rest of it is dropped.
        self._over = False
        self._tail = bytearray()

    def feed(self, chunk: bytes) -> None:
        """Take the next chunk of Docker's stream. Raises FramingError on a bad header."""
        for stream, data in self._frames.split(chunk):
            if stream == 1:
                self._stdout(bytes(data))
            else:
                self._tail += data
                del self._tail[: -self.tail_limit]

    def close(self) -> None:
        """The stream ended. A last line without a newline is read too."""
        if self._line or self._over:
            self._end_line()

    @property
    def stderr(self) -> str:
        return bytes(self._tail).decode("utf-8", "replace").strip()

    def _stdout(self, data: bytes) -> None:
        *ended, rest = data.split(b"\n")
        for part in ended:
            self._add(part)
            self._end_line()
        self._add(rest)

    def _add(self, part: bytes) -> None:
        if self._over:
            return
        if len(self._line) + len(part) > self.line_limit:
            self._over = True
            self._line.clear()
        else:
            self._line += part

    def _end_line(self) -> None:
        if self._over:
            self.skipped += 1
        else:
            self._read(bytes(self._line))
        self._line.clear()
        self._over = False

    def _read(self, line: bytes) -> None:
        try:
            event = json.loads(line)
        except ValueError, RecursionError:
            return
        if isinstance(event, dict) and event.get("type") == "result":
            self.result = event


def failure(exit_code: int, oom_killed: bool, transcript: Transcript) -> str | None:
    """Why the coding agent's run failed, or None when it succeeded.

    It succeeded only with exit status 0 and a last `result` line whose
    `is_error` is the JSON value false.
    """
    result = transcript.result
    if exit_code == 0 and result is not None and result.get("is_error") is False:
        return None
    if result is not None and result.get("is_error") is True:
        text = result.get("result")
        if isinstance(text, str) and text.strip():
            return text
        return f"the coding agent ended with an error ({result.get('subtype')!s:.100})"
    if oom_killed:
        return "the coding agent's container ran out of memory"
    if result is None:
        # Docker can miss an out-of-memory kill: it then shows as exit status 137.
        reason = f"the coding agent ended without a result (exit status {exit_code})"
        if transcript.skipped:
            reason += f"; {transcript.skipped} lines over {LINE_LIMIT // 1024 // 1024} MiB skipped"
        return reason
    if exit_code == 0:
        # A result line, but one that does not say `is_error: false`.
        return "the coding agent's result does not say is_error is false"
    reason = f"the coding agent ended with exit status {exit_code}"
    return f"{reason}: {transcript.stderr}" if transcript.stderr else reason


def refused_fields(spec: JobSpec) -> list[str]:
    """What the spec holds that the API refuses for this kind: it reached the table another way."""
    kind = JobKind.CLAUDE_CODE
    problems = [
        f"{name} is refused for kind {kind}"
        for name in UNUSED_FIELDS[kind]
        if getattr(spec, name) is not None
    ]
    reserved = RESERVED_PATHS[kind]
    taken = sorted({PurePosixPath(path).parts[0] for path in spec.files} & set(reserved))
    problems += [f"files may not hold {name} or a path under it" for name in taken]
    problems += refused_model(kind, spec.model)
    return problems


def recorded_session(steps: list[Step]) -> UUID | None:
    """The session id the first start picked, from the step log."""
    for step in reversed(steps):
        if step.kind is StepKind.CONTAINER_STARTED:
            return UUID(step.payload["session_id"])
    return None


def prepare_start(root: Path, job_id: UUID, session_id: UUID, prompt: str) -> bool:
    """Look for the session's file and write the prompt for this start. Raises OSError.

    Returns whether the session file is there. The prompt is the spec's when
    it is not, and CONTINUE when it is: a container killed before the
    session was written sends the task again. Neither follows a link.
    """
    fd = open_workspace(root, job_id)
    try:
        present = holds_regular_file(fd, (HOME, *SESSIONS, f"{session_id}.jsonl"))
        text = CONTINUE if present else prompt
        write_private_file(fd, RUNTIME, PROMPT, text.encode("utf-8"))
    finally:
        os.close(fd)
    return present


def command(seconds: float, model: str, session_id: UUID, *, resume: bool) -> list[str]:
    """What the container runs: the coding agent, the prompt on stdin, ended at the deadline.

    `timeout` is PID 1 and `tini` its child, which starts the coding agent.
    """
    return under_timeout(
        # Whole seconds: `:g` would write a large number with an exponent.
        str(math.ceil(seconds + KILL_MARGIN)),
        [
            TINI_PROGRAM,
            "-s",
            "--",
            SHELL,
            "-c",
            f'exec "$@" < {WORKDIR}/{RUNTIME}/{PROMPT}',
            "sh",
            "claude",
            "-p",
            "--output-format",
            "stream-json",
            "--verbose",
            "--permission-mode",
            PERMISSION_MODE,
            "--tools",
            ",".join(TOOLS),
            "--strict-mcp-config",
            "--model",
            model,
            "--resume" if resume else "--session-id",
            str(session_id),
        ],
    )


def check_same_user(user: str, uid: int | None = None) -> None:
    """Refuse a container user whose uid is not the worker's.

    The worker reads and replaces what the coding agent leaves in the
    workspace, as the owner of those files. Raises SandboxError.
    """
    own = os.getuid() if uid is None else uid
    if int(user.split(":", 1)[0]) != own:
        raise SandboxError(
            f"WORKER_KINDS includes claude_code, and the sandbox user {user} is not the"
            f" worker's uid {own}: the worker could not replace the files of its jobs"
        )


def container_name(job_id: UUID, lease_epoch: int) -> str:
    """The name of the container a claim starts. Chosen by the worker, not by Docker: a
    container whose create was cut off before Docker's answer can still be removed by it."""
    return f"agent-runtime-claude-code-{job_id}-{lease_epoch}"


async def _settled(task: asyncio.Future[Any]) -> None:
    """Cancel `task` if it still runs, and wait for its end.

    A cancel of this wait does not cut it short: it is raised once the task
    has ended. Its result or error is read, so asyncio does not report it.
    """
    if not task.done():
        task.cancel()
    cancelled = False
    while not task.done():
        try:
            await asyncio.wait({task})
        except asyncio.CancelledError:
            cancelled = True
    if not task.cancelled():
        task.exception()
    if cancelled:
        raise asyncio.CancelledError


def _oom_killed(info: dict[str, Any]) -> bool:
    state = info.get("State")
    return isinstance(state, dict) and state.get("OOMKilled") is True


class ClaudeCode:
    """Runs the containers of `claude_code` jobs. One per worker; it shares its Docker client."""

    def __init__(self, docker: Docker, config: ClaudeCodeConfig, *, volume: str, user: str) -> None:
        self.docker = docker
        self.config = config
        self.volume = volume
        self.user = user
        # Containers this worker started and has not seen removed: their
        # removal failed, or is still under way.
        self._unconfirmed: set[str] = set()

    def container_config(self, job_id: UUID, lease_epoch: int, cmd: list[str]) -> dict[str, Any]:
        """The body of `POST /containers/create`: a tool call's, with the changes below.

        No init from Docker: `timeout` stays PID 1, so no signal from the
        coding agent stops its deadline. The kernel delivers no signal the
        init of a namespace has no handler for, SIGSTOP and SIGKILL among
        them, from inside it (see `runner.container_body`). The tool call's
        seccomp profile and limits keep it from slowing `timeout` with a
        scheduling call. When `timeout` ends, every process in the container
        ends with it.

        `tini -s` below it reaps orphaned processes while it runs, so they do
        not hold `pids`. The agent runs as the same uid and can stop or kill
        `tini`: stopped, orphans pile up within the `pids` limit; killed, the
        container ends.

        The coding agent's home in the workspace, and ENVIRONMENT. This
        kind's image and limits.
        """
        settings = SandboxSettings(
            image=self.config.image,
            volume=self.volume,
            user=self.user,
            cpus=self.config.cpus,
            memory=self.config.memory,
            pids=self.config.pids,
        )
        body = container_body(settings, job_id, lease_epoch, cmd)
        body["Env"] = [f"HOME={WORKDIR}/{HOME}", *ENVIRONMENT]
        body["Labels"][KIND_LABEL] = JobKind.CLAUDE_CODE.value
        body["HostConfig"]["Init"] = False
        return body

    async def remove_older(self, job_id: UUID, lease_epoch: int) -> int:
        """The job's containers of earlier claims removed, whatever their state."""
        return await remove_older(self.docker, job_id, lease_epoch)

    async def remove_all(self, job_id: UUID) -> int:
        """Every container of a final job removed, whatever its epoch and state."""
        return await remove_all(self.docker, job_id)

    def left_behind(self, job_id: UUID, lease_epoch: int) -> bool:
        """Whether that claim's container may still be there: its removal was not seen to succeed.

        Asked once, after the claim. The answer is forgotten then.
        """
        name = container_name(job_id, lease_epoch)
        left = name in self._unconfirmed
        self._unconfirmed.discard(name)
        return left

    async def measure(self, workspace: Path) -> str | None:
        """Why the workspace is over this kind's limits or not measurable in time, or None."""
        config = self.config
        return await over_limits(
            workspace, config.workspace_limit, config.workspace_entries, config.measure_within
        )

    async def _remove(self, name: str) -> bool:
        """Remove this worker's own container by name. False, and logged, when that failed."""
        try:
            await self.docker.remove(name)
        except SandboxError:
            log.exception("job container not removed", extra={"container": name})
            return False
        return True

    async def _kill(self, name: str, creating: asyncio.Future[None]) -> bool:
        # A create that was sent can still make the container: its answer
        # comes first, then the removal.
        await asyncio.wait({creating})
        # Read here: a create that failed after the run was cancelled has no
        # other reader, and asyncio would report it as never retrieved.
        if not creating.cancelled() and (error := creating.exception()) is not None:
            log.warning(
                "job container create failed", extra={"container": name, "error": str(error)}
            )
        removed = await self._remove(name)
        if removed:
            self._unconfirmed.discard(name)
        return removed

    async def _start(self, name: str) -> None:
        """Start the container. The whole request is bounded, not each phase of it."""
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT):
                await self.docker.start(name)
        except TimeoutError as error:
            raise SandboxError(
                f"Docker did not answer the start in {REQUEST_TIMEOUT:g} s"
            ) from error

    async def _container(
        self, name: str, body: dict[str, Any], running: HeldJob, transcript: Transcript
    ) -> tuple[int, bool]:
        """Create, attach, start and follow the container to its end. Returns its exit
        status and whether it ran out of memory.

        It runs under `race`: a stop, a halt or a lost lease cancels it. The
        container is removed afterwards, on each of those and at its end. A
        cancel during the removal is raised once the removal has ended.
        """
        creating = asyncio.ensure_future(self.docker.create(name, body))
        try:
            await asyncio.shield(creating)
            running.lease.check()
            # Attached before the start: output from before the attach is lost.
            async with self.docker.attach(name) as stream:
                running.lease.check()
                await self._start(name)
                async for chunk in stream:
                    transcript.feed(chunk)
                transcript.close()
                exit_code = await self.docker.wait(name)
            return exit_code, _oom_killed(await self.docker.inspect(name))
        finally:
            removal = asyncio.ensure_future(self._kill(name, creating))
            # Waited for through every cancel, also one that lands after a
            # run that ended by itself: the workspace may go once this ends.
            cancelled = False
            while not removal.done():
                try:
                    await asyncio.wait({removal})
                except asyncio.CancelledError:
                    cancelled = True
            if cancelled:
                if not removal.cancelled():
                    # Read, so asyncio does not report it.
                    removal.exception()
                raise asyncio.CancelledError
            await removal

    async def _watched(
        self,
        workspace: Path,
        run: Callable[[], Coroutine[Any, Any, tuple[int, bool]]],
    ) -> tuple[int, bool] | str:
        """Await the container's run while measuring the workspace every `watch_interval` seconds.

        Returns why it was stopped instead, once the workspace is over its
        limits or not measurable in time. Stopping cancels the run, and its
        container is removed before this returns, also when this is
        cancelled meanwhile: the workspace may go next. A run that ends while
        a measurement is under way is returned at once. The run is made
        here: a watch closed before its start leaves none behind.
        """
        task = asyncio.ensure_future(run())
        measuring: asyncio.Future[str | None] | None = None
        try:
            while True:
                done, _ = await asyncio.wait({task}, timeout=self.config.watch_interval)
                if done:
                    return task.result()
                measuring = asyncio.ensure_future(self.measure(workspace))
                await asyncio.wait({task, measuring}, return_when=asyncio.FIRST_COMPLETED)
                if task.done():
                    return task.result()
                if (reason := measuring.result()) is not None:
                    return reason
        finally:
            if measuring is not None:
                if not measuring.done():
                    # Its walk is told to stop.
                    measuring.cancel()
                elif not measuring.cancelled():
                    # Read, so asyncio does not report an error of a run that ended first.
                    measuring.exception()
            # Waited out through a second cancel too, unlike the sandbox's
            # `_watched`: this job's workspace can be removed right after this
            # returns, and must not be walked beside a container still there.
            await _settled(task)

    async def run(
        self,
        engine: AsyncEngine,
        running: HeldJob,
        settings: AgentSettings,
        time_left: Callable[[AsyncEngine, datetime], Awaitable[float]],
    ) -> Outcome:
        """One claim of the job: one container, from the checks before it to its end.

        Returns the outcome to store: succeeded, or queued when the worker
        was stopped. Raises JobFailed, Halted, LeaseLost, or Dropped when
        Docker failed in a way that may pass.
        """
        job, lease, halt, stop, writer = (
            running.job,
            running.lease,
            running.halt,
            running.stop,
            running.writer,
        )
        spec = JobSpec.model_validate(job.spec)
        if problems := refused_fields(spec):
            raise JobFailed("the job's spec does not fit its kind: " + "; ".join(problems))
        lease.check()
        # A stop is no end: the job goes back to the queue with no Docker call.
        if stop.is_set():
            return Outcome(JobStatus.QUEUED)
        # Older claims' containers go first: no exit after the spec checks can
        # make the job final before this, so its workspace is never removed
        # beside one of them.
        try:
            await self.remove_older(job.id, lease.epoch)
        except SandboxError as error:
            raise Dropped(f"the job's earlier containers were not removed: {error}") from error
        # Never write to the workspace of a job that may be final by now.
        lease.check()
        if stop.is_set():
            return Outcome(JobStatus.QUEUED)
        halt.check()
        root = settings.workspace_root
        await asyncio.to_thread(prepare_workspace, root, job.id, spec.files)
        lease.check()
        if stop.is_set():
            return Outcome(JobStatus.QUEUED)
        halt.check()

        session_id = recorded_session(running.steps) or uuid4()
        try:
            resume = await asyncio.to_thread(prepare_start, root, job.id, session_id, spec.prompt)
        except OSError as error:
            raise JobFailed(f"the job's workspace cannot be prepared: {error}") from error
        lease.check()
        if stop.is_set():
            return Outcome(JobStatus.QUEUED)
        halt.check()

        # Within its limits before the start, as before a tool call (ADR 0014).
        workspace = root / str(job.id)
        done, over = await race(self.measure(workspace), lease=lease, halt=halt, stop=stop)
        lease.check()
        if stop.is_set() or not done:
            return Outcome(JobStatus.QUEUED)
        halt.check()
        if over is not None:
            raise JobFailed(over)

        name = container_name(job.id, lease.epoch)
        image = self.config.image
        await writer.append(
            StepKind.CONTAINER_STARTED,
            {
                "container": name,
                "epoch": lease.epoch,
                "image": image,
                "session_id": str(session_id),
                "resume": resume,
            },
        )
        if stop.is_set():
            return Outcome(JobStatus.QUEUED)
        left = await stored(time_left(engine, job.deadline))
        if left <= 0:
            halt.set(HaltReason.DEADLINE)
        halt.check()
        model = spec.model or settings.default_model
        body = self.container_config(
            job.id, lease.epoch, command(left, model, session_id, resume=resume)
        )
        transcript = Transcript()

        async def ended(why: str, exit_code: int | None = None, oom: bool | None = None) -> None:
            result = transcript.result or {}
            text = result.get("result")
            is_error = result.get("is_error")
            await writer.append(
                StepKind.CONTAINER_ENDED,
                {
                    "container": name,
                    "ended": why,
                    "exit_code": exit_code,
                    "oom_killed": oom,
                    "is_error": is_error if isinstance(is_error, bool) else None,
                    "result": (
                        storable(cut(text), "the result cannot be stored as text")
                        if isinstance(text, str)
                        else None
                    ),
                    "lines_skipped": transcript.skipped,
                },
            )

        # Until the removal succeeds, the workspace stays for the sweep.
        self._unconfirmed.add(name)
        try:
            done, ran = await race(
                self._watched(workspace, partial(self._container, name, body, running, transcript)),
                lease=lease,
                halt=halt,
                stop=stop,
            )
        except Halted as halted:
            await ended(halted.reason.value)
            raise
        except SandboxError as error:
            if isinstance(error, DockerError) and error.status < 500:
                # Docker refused the request, such as for an image that is
                # not there: another claim would be refused the same way.
                # Its message names images, volumes and paths: the log only.
                log.warning(
                    "Docker refused the job's container",
                    extra={"job_id": job.id, "container": name, "error": str(error)},
                )
                await ended("docker")
                raise JobFailed(
                    f"Docker refused the job's container (status {error.status})"
                ) from error
            raise Dropped(f"Docker failed during the job's container: {error}") from error
        if not done or ran is None:
            await ended("stopped")
            return Outcome(JobStatus.QUEUED)
        if isinstance(ran, str):
            # The workspace passed a limit, or could not be measured in time.
            await ended("workspace")
            raise JobFailed(ran)
        exit_code, oom = ran
        await ended("finished", exit_code, oom)
        if (reason := failure(exit_code, oom, transcript)) is not None:
            raise JobFailed(reason)
        return Outcome(JobStatus.SUCCEEDED)


async def remove_ended(runner: ClaudeCode, root: Path, job_id: UUID) -> None:
    """Remove what is left of a job a claim ended: its containers, then its workspace.

    A workspace whose containers could not all be removed stays: one may
    still run. The sweep removes both later. Failures are logged.
    """
    try:
        removed = await runner.remove_all(job_id)
    except Exception:
        log.exception("containers of an ended job not removed", extra={"job_id": job_id})
        return
    try:
        await asyncio.to_thread(remove_workspace, root, job_id)
    except Exception:
        log.exception("workspace could not be removed", extra={"job_id": job_id})
        return
    log.info("ended job removed", extra={"job_id": job_id, "containers": removed})


async def run_claude_code_job(
    engine: AsyncEngine,
    runner: ClaudeCode,
    job: Job,
    settings: AgentSettings,
    *,
    claimed_at: float | None = None,
    stop: asyncio.Event | None = None,
    time_left: Callable[[AsyncEngine, datetime], Awaitable[float]] = seconds_until,
) -> JobStatus | None:
    """Run a `claude_code` job this worker has claimed. Returns the status it left the job in.

    As `runtime.worker.agent.run_job`: None when the worker dropped the job,
    and the workspace removed once the job is final, unless the claim's
    container may still be there. The sweep then removes the container, then
    the workspace. `time_left` is read right before the container is made,
    for its timeout.
    """
    stopping = stop or asyncio.Event()

    async def body(running: HeldJob) -> Outcome:
        return await runner.run(engine, running, settings, time_left)

    async def run(lease: Lease, halt: Halt) -> JobStatus:
        # Named here, so a test that replaces them in this module replaces them in the run.
        return await run_held(
            engine, job, lease, stopping, halt, body, read=read_log, time_left=seconds_until
        )

    try:
        status = await hold(
            engine,
            job,
            run,
            lease=settings.lease,
            heartbeat=settings.heartbeat,
            claimed_at=claimed_at,
        )
    finally:
        # Asked even when the hold raises: the runner forgets the claim's container.
        left = runner.left_behind(job.id, job.lease_epoch)
    if status in FINAL_STATUSES and left:
        # Its container may still run: removing the workspace now would walk
        # it by path while the coding agent can swap a link in.
        log.warning(
            "workspace left for the sweep: its container was not removed", extra={"job_id": job.id}
        )
    elif status in FINAL_STATUSES:
        try:
            await asyncio.to_thread(remove_workspace, settings.workspace_root, job.id)
        except Exception:
            # The job is final either way. Only its directory is left behind.
            log.exception("workspace could not be removed", extra={"job_id": job.id})
    return status
