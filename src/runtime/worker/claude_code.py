"""Run a `claude_code` job: the coding agent in one container for the whole job (ADR 0042).

Each claim starts one container, after it removed the job's containers of
earlier claims. The session id is picked at the first start and kept in the
step log. A later start resumes the session when its file is in the
workspace, and starts it again under the same id when it is not. The prompt
reaches the coding agent on standard input, from a file the worker writes
into the workspace without following a link.

The container reaches one TCP port on its own worker and nothing else
(ADR 0049). It runs in the network namespace of a guard, a container of the
claim whose rules the coding agent cannot change, set up before the
container is made. On that port the worker's model proxy serves the coding
agent's model calls, under a token of the claim (ADR 0048), and the runtime
tools under the same token (ADR 0051).

The worker removes its own container, then the guard, on cancel, deadline,
stop, a lost lease, a model call refused for the token budget and at the
end. Without a worker, `timeout` in the container ends it at the job's
deadline, and the guard ends by itself soon after. `timeout` is the
container's PID 1: the coding agent cannot stop it with a signal (ADR 0044),
nor slow it with a scheduling call (ADR 0045).

The workspace is measured before the start and every `watch_interval`
seconds while the container runs (ADR 0043). Over its limits, or not
measurable in time, the job fails and its container goes. A workspace is
removed only once the worker saw its container's removal succeed.

The skills the job names are checked and hashed at every start, then each
is mounted read-only beside the workspace (ADR 0050). One that fails the
check fails the job before its guard and container are made.
"""

import asyncio
import ipaddress
import json
import logging
import math
import os
from collections.abc import Awaitable, Callable, Coroutine, Sequence
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import AsyncEngine

from runtime.api.models import SPEC_REFUSED, refused_fields
from runtime.config import ClaudeCodeConfig, ConfigError
from runtime.sandbox.docker import REQUEST_TIMEOUT, Docker, DockerError, SandboxError
from runtime.sandbox.output import Frames
from runtime.sandbox.runner import (
    KILL_MARGIN,
    KIND_LABEL,
    MIB,
    MODELS_LABEL,
    SHELL,
    WORKDIR,
    SandboxSettings,
    container_body,
    deny_list,
    guard_config,
    guard_ready,
    remove_all,
    remove_older,
    start_within_request,
    under_timeout,
)
from runtime.scope import Allowed, Network, Resolved
from runtime.spec import JobSpec
from runtime.store.clock import seconds_until
from runtime.store.errors import log_failure
from runtime.store.held import LeaseLost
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
    StoreUnreachable,
    cut,
    hold,
    race,
    read_log,
    run_held,
    storable,
    stored,
)
from runtime.worker.lease import Lease
from runtime.worker.model_proxy import (
    ClaimState,
    ModelProxy,
    OverBudget,
    ProxyFailed,
    agent_env,
    watching,
)
from runtime.worker.skills import SkillRefused, check_skills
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
# The prompt of a start that resumes a session. The session's text still speaks of the old
# container's /tmp and processes, which the new one does not have.
CONTINUE = (
    "The session was interrupted and goes on in a new container. Its /tmp is empty, and no"
    " earlier process runs in it. A command that was running may have stopped halfway: check"
    " what it did. Continue the task."
)
# The in-memory /tmp, where the agent puts its scratch files and test output. It counts toward
# the container's memory. A full one cuts a command's output, not always with an error.
TMP_SIZE = 128 * MIB
# Debian's tini in the coding agent's image. It runs below `timeout` as a
# subreaper (`-s`), so it reaps the processes the agent leaves orphaned.
TINI_PROGRAM = "/usr/bin/tini"
# The coding agent uses its own tools without asking, inside the container
# (ADR 0040), and takes no MCP server from a settings file. The tool list is
# one argument.
PERMISSION_MODE = "bypassPermissions"
TOOLS = ("Bash", "Edit", "Read", "Write", "Glob", "Grep")
# Added to TOOLS only for a job that names a skill: it runs the job's skills,
# and it adds the coding agent's skill list to every request (ADR 0050).
SKILL_TOOL = "Skill"
# Where each skill the job names is mounted, read-only, as `<this>/<name>`:
# the coding agent's managed skills directory. It loads skills from there
# before those of $HOME and the project, so a same-named skill the job writes
# does not take the name. It is outside the workspace, on the read-only root
# file system, and Docker makes its mount points as root: the job cannot add
# a managed skill or setting beside them (ADR 0050).
SKILLS_TARGET = "/etc/claude-code/.claude/skills"
# Set by the worker for any image, as defaults: no telemetry, error reports
# or other traffic beside the model's, and no update of its own binary. A
# settings file's `env`, which the agent can write, can replace them.
ENVIRONMENT = ("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1", "DISABLE_AUTOUPDATER=1")
# The longest stdout line read. The `result` line holds the model's whole
# final text. A longer line is skipped and counted.
LINE_LIMIT = 1024 * 1024
# The end of stderr kept for a failure's reason.
STDERR_TAIL = 4096
# Seconds a claim's guard has from its create to set its rules, as a scoped
# call's guard has (`SandboxSettings.start_within`). Past it the claim is dropped.
GUARD_START_WITHIN = 15.0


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


def recorded_session(steps: list[Step]) -> UUID | None:
    """The session id the first start picked, from the step log."""
    for step in reversed(steps):
        if step.kind is StepKind.CONTAINER_STARTED:
            return UUID(step.payload["session_id"])
    return None


def recorded_success(steps: list[Step]) -> bool:
    """Whether the last start's run ended with the coding agent's success, by the step log.

    As `failure` reads a run that succeeded: it finished with exit status 0
    and a `result` line whose `is_error` is false.
    """
    for step in reversed(steps):
        if step.kind is StepKind.CONTAINER_STARTED:
            return False
        if step.kind is StepKind.CONTAINER_ENDED:
            end = step.payload
            return (
                end.get("ended") == "finished"
                and end.get("exit_code") == 0
                and end.get("is_error") is False
            )
    return False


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


def command(
    seconds: float,
    model: str,
    session_id: UUID,
    *,
    resume: bool,
    skills: Sequence[str] = (),
) -> list[str]:
    """What the container runs: the coding agent, the prompt on stdin, ended at the deadline.

    `timeout` is PID 1 and `tini` its child, which starts the coding agent.
    SKILL_TOOL is in its tools only when `skills` names one.
    """
    tools = (*TOOLS, SKILL_TOOL) if skills else TOOLS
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
            ",".join(tools),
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


def guard_name(job_id: UUID, lease_epoch: int) -> str:
    """The name of the claim's guard, chosen by the worker as the container's is."""
    return container_name(job_id, lease_epoch) + "-guard"


def guard_lifetime(seconds: float) -> int:
    """The seconds a guard lives at most, for a job with `seconds` left.

    Past the container's own `timeout` by one Docker request: a claim reads
    the time for the guard before the guard is made, and again for the
    container once the guard is ready.
    """
    return math.ceil(seconds + KILL_MARGIN) + math.ceil(REQUEST_TIMEOUT)


@dataclass(frozen=True, slots=True)
class ModelPath:
    """The one address and TCP port a `claude_code` container reaches: its worker's (ADR 0049).

    `network` is the internal Docker network the guards and the worker
    share. `deny` is the fixed deny list and the subnets of the runtime's
    other networks, read once when the worker starts: a network made or
    changed later is not in it until the worker restarts. The subnet of
    `network` is not in it, since it holds the worker's address; the
    guards' rules keep the claims on it apart: each drops what it does not
    let out. The rules also drop new input.
    """

    guard_image: str
    network: str
    address: ipaddress.IPv4Address
    port: int
    deny: tuple[Network, ...]


async def worker_address(docker: Docker, hostname: str, network: str) -> ipaddress.IPv4Address:
    """The IPv4 address of the worker's own container on `network`. Raises SandboxError.

    The container is found by `hostname`, which Docker sets to its id.
    """
    try:
        info = await docker.inspect(hostname)
    except SandboxError as error:
        raise SandboxError(
            f"the worker's own container {hostname!r} cannot be inspected ({error}): a worker"
            " that runs claude_code jobs must run in a container"
        ) from error
    settings = info.get("NetworkSettings")
    networks = settings.get("Networks") if isinstance(settings, dict) else None
    entry = networks.get(network) if isinstance(networks, dict) else None
    text = entry.get("IPAddress") if isinstance(entry, dict) else None
    try:
        return ipaddress.IPv4Address(text if isinstance(text, str) else "")
    except ValueError as error:
        raise SandboxError(
            f"the worker has no IPv4 address on the network {network}: attach it to that"
            " network, or leave claude_code out of WORKER_KINDS"
        ) from error


async def check_cpus(docker: Docker, cpus: float) -> None:
    """Raise ConfigError when CLAUDE_CODE_CPUS is more than the Docker host has.

    Docker would refuse each of the kind's containers, at each claim. Asked
    once, at the worker's start. Raises SandboxError when Docker does not say.
    """
    count = (await docker.info()).get("NCPU")
    if not isinstance(count, int) or isinstance(count, bool) or count < 1:
        raise SandboxError("Docker did not say how many CPUs its host has")
    # As Docker compares them: in billionths of a CPU.
    if round(cpus * 1_000_000_000) > count * 1_000_000_000:
        raise ConfigError(
            f"CLAUDE_CODE_CPUS must be at most {count}, the Docker host's CPUs, got {cpus:g}"
        )


async def model_path(
    docker: Docker,
    *,
    guard_image: str,
    network: str,
    port: int,
    hostname: str,
    denied_networks: Sequence[str],
) -> ModelPath:
    """The path of this worker's `claude_code` containers, read once at its start.

    `denied_networks` are the runtime's networks; `network` is left out of
    them. The network must be internal and labelled MODELS_LABEL=true, so
    that every worker with a guard denies it to scoped calls. Raises
    SandboxError.
    """
    info = await docker.network(network)
    labels = info.get("Labels")
    if not isinstance(labels, dict) or labels.get(MODELS_LABEL) != "true":
        raise SandboxError(
            f"the network {network} has no label {MODELS_LABEL}=true: a scoped call on a worker"
            " that does not name it in SANDBOX_DENY_NETWORKS could reach this worker's port"
        )
    if info.get("Internal") is not True:
        raise SandboxError(
            f"the network {network} is not internal: only the guards' rules would keep its"
            " containers from other routes"
        )
    address = await worker_address(docker, hostname, network)
    deny = await deny_list(docker, [name for name in denied_networks if name != network])
    return ModelPath(guard_image, network, address, port, deny)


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


def _lost(error: BaseException | None, state: ClaimState) -> bool:
    """Whether the claim lost its lease or the store: by `error`, or by a call's failure."""
    errors = [error, state.failure()]
    if isinstance(error, ProxyFailed):
        errors.append(error.error)
    return state.running.lease.lost or any(
        isinstance(each, LeaseLost | StoreUnreachable) for each in errors
    )


def _loss(state: ClaimState) -> Exception:
    """The error of a claim that lost its lease or the store: a call's, else the lease's."""
    failure = state.failure()
    if isinstance(failure, LeaseLost | StoreUnreachable):
        return failure
    return LeaseLost(state.running.job.id, state.running.lease.epoch)


def _oom_killed(info: dict[str, Any]) -> bool:
    state = info.get("State")
    return isinstance(state, dict) and state.get("OOMKilled") is True


class ClaudeCode:
    """Runs the containers of `claude_code` jobs. One per worker; it shares its Docker client."""

    def __init__(
        self,
        docker: Docker,
        config: ClaudeCodeConfig,
        *,
        volume: str,
        user: str,
        path: ModelPath,
        proxy: ModelProxy,
    ) -> None:
        self.docker = docker
        self.config = config
        self.volume = volume
        self.user = user
        self.path = path
        # The model endpoint its containers reach on `path`.
        self.proxy = proxy
        # Containers this worker started and has not seen removed: their
        # removal failed, or is still under way.
        self._unconfirmed: set[str] = set()

    def _settings(self) -> SandboxSettings:
        """A tool call's settings with this kind's image and limits, and the guard's network."""
        return SandboxSettings(
            image=self.config.image,
            volume=self.volume,
            user=self.user,
            cpus=self.config.cpus,
            memory=self.config.memory,
            pids=self.config.pids,
            tmp_size=TMP_SIZE,
            start_within=GUARD_START_WITHIN,
            guard_image=self.path.guard_image,
            network=self.path.network,
            deny=self.path.deny,
        )

    def guard_config(
        self, job_id: UUID, lease_epoch: int, ready: str, *, lifetime: int
    ) -> dict[str, Any]:
        """The body of the claim's guard: a scoped call's, whose rules let out TCP to the
        worker's address and port and nothing else, and this kind's label.

        The deny list comes first in the rules. It holds every runtime network
        but the guards' own, so the final drop is what keeps one claim from
        another on it. No name is pinned: the container gets the worker's
        address, not a name, and has no resolver.
        """
        path = self.path
        allowed = Allowed("worker", (ipaddress.ip_network(path.address),), (path.port,), ("tcp",))
        scope = Resolved(allowed=(allowed,), hosts=())
        body = guard_config(self._settings(), job_id, lease_epoch, scope, ready, lifetime=lifetime)
        body["Labels"][KIND_LABEL] = JobKind.CLAUDE_CODE.value
        return body

    def container_config(
        self,
        job_id: UUID,
        lease_epoch: int,
        cmd: list[str],
        *,
        guard: str | None = None,
        env: Sequence[str] = (),
        skills: Sequence[str] = (),
    ) -> dict[str, Any]:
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

        The coding agent's home in the workspace, ENVIRONMENT, then `env`.
        This kind's image and limits. With `guard`, the container joins that
        guard's network namespace; without, it has no network.

        After the workspace, one read-only mount per name in `skills`: that
        folder of the skills volume at SKILLS_TARGET. Raises ValueError for
        a skill on a worker without the volume.
        """
        body = container_body(self._settings(), job_id, lease_epoch, cmd, guard=guard)
        body["Env"] = [f"HOME={WORKDIR}/{HOME}", *ENVIRONMENT, *env]
        if skills and self.config.skills_volume is None:
            raise ValueError("skills named on a worker without SKILLS_VOLUME")
        body["HostConfig"]["Mounts"] += [
            {
                "Type": "volume",
                "Source": self.config.skills_volume,
                "Target": f"{SKILLS_TARGET}/{name}",
                "ReadOnly": True,
                # The name is checked (`runtime.spec.SKILL_NAME`): the
                # subpath is one folder at the top of the volume.
                "VolumeOptions": {"NoCopy": True, "Subpath": name},
            }
            for name in skills
        ]
        body["Labels"][KIND_LABEL] = JobKind.CLAUDE_CODE.value
        body["HostConfig"]["Init"] = False
        return body

    @property
    def keep_older(self) -> bool:
        """Whether older claims' containers are left running: for failure tests only."""
        return self.config.keep_older

    async def remove_older(self, job_id: UUID, lease_epoch: int) -> int:
        """The job's containers of earlier claims removed, whatever their state.

        With `keep_older`, none: the count is 0.
        """
        if self.keep_older:
            return 0
        return await remove_older(self.docker, job_id, lease_epoch)

    async def remove_all(self, job_id: UUID) -> int:
        """Every container of a final job removed, whatever its epoch and state."""
        return await remove_all(self.docker, job_id)

    def left_behind(self, job_id: UUID, lease_epoch: int) -> bool:
        """Whether that claim's container or guard may still be there: a removal was not seen
        to succeed.

        Asked once, after the claim. The answer is forgotten then.
        """
        names = {container_name(job_id, lease_epoch), guard_name(job_id, lease_epoch)}
        left = bool(names & self._unconfirmed)
        self._unconfirmed -= names
        return left

    async def measure(self, workspace: Path) -> str | None:
        """Why the workspace is over this kind's limits or not measurable in time, or None."""
        config = self.config
        return await over_limits(
            workspace, config.workspace_limit, config.workspace_entries, config.measure_within
        )

    async def hash_skills(self, names: Sequence[str]) -> dict[str, str]:
        """Each named skill's hash, after its check. Raises JobFailed when one fails it, or
        the worker has no skills volume, and Dropped when the volume could not be read in
        `measure_within` seconds."""
        root = self.config.skills_root
        if root is None:
            raise JobFailed(
                f"the job names skills ({', '.join(names)}), and this worker has no SKILLS_VOLUME"
            )
        try:
            return await check_skills(root, names, self.config.measure_within)
        except SkillRefused as refused:
            raise JobFailed(str(refused)) from None
        except OSError as error:
            raise Dropped(f"the job's skills could not be read: {error}") from error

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

    async def _kill_all(
        self, made: list[tuple[str, asyncio.Future[None]]], over: asyncio.Event
    ) -> None:
        """Remove what the claim made, the last made first: the container, then its guard.

        `over` is set after the container's removal, even a failed one: its guard's can
        take a while, and no call starts in it.
        """
        for name, creating in reversed(made):
            await self._kill(name, creating)
            over.set()

    async def _container(
        self,
        name: str,
        guard: str,
        lifetime: int,
        state: ClaimState,
        transcript: Transcript,
        body: Callable[[], Awaitable[dict[str, Any]]],
        at_end: Callable[[int, bool], Awaitable[None]],
    ) -> tuple[int, bool]:
        """Set up the guard, then create, attach, start and follow the container to its end.
        Returns its exit status and whether it ran out of memory. `at_end` is
        awaited with both as the run ends, before the removals. Once the coding
        agent has ended or the container is removed, no call of the claim starts.

        The guard is ready within GUARD_START_WITHIN, or the claim is
        dropped. `body` is called once it is: the time it reads is not
        eaten by the guard's setup.

        It runs under `race`: a stop, a halt or a lost lease cancels it. The
        container, then the guard, is removed afterwards, on each of those
        and at its end. A create sent is answered before its removal. A
        cancel during the removal is raised once the removal has ended.
        """
        running = state.running
        job_id, lease_epoch = running.job.id, running.lease.epoch
        start_by = asyncio.get_running_loop().time() + self._settings().start_within
        made: list[tuple[str, asyncio.Future[None]]] = []
        try:
            token = uuid4().hex
            config = self.guard_config(job_id, lease_epoch, token, lifetime=lifetime)
            made.append((guard, asyncio.ensure_future(self.docker.create(guard, config))))
            await asyncio.shield(made[-1][1])
            running.lease.check()
            async with self.docker.attach(guard) as said:
                await guard_ready(self.docker, guard, said, start_by, token)
            running.lease.check()
            config = await body()
            made.append((name, asyncio.ensure_future(self.docker.create(name, config))))
            await asyncio.shield(made[-1][1])
            running.lease.check()
            # Attached before the start: output from before the attach is lost.
            async with self.docker.attach(name) as stream:
                running.lease.check()
                await start_within_request(self.docker, name)
                async for chunk in stream:
                    transcript.feed(chunk)
                transcript.close()
                exit_code = await self.docker.wait(name)
                state.over.set()
            oom = _oom_killed(await self.docker.inspect(name))
            await at_end(exit_code, oom)
            return exit_code, oom
        finally:
            # Nothing was sent for these: nothing can be left of them.
            self._unconfirmed -= {guard, name} - {made_name for made_name, _ in made}
            removal = asyncio.ensure_future(self._kill_all(made, state.over))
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

    async def _raced(
        self,
        workspace: Path,
        container: Callable[[], Coroutine[Any, Any, tuple[int, bool]]],
        running: HeldJob,
        state: ClaimState,
    ) -> tuple[bool, tuple[int, bool] | str | None]:
        """Race the container's run, then end the claim's model calls.

        The calls end before the run's end is written: waited for up to
        their limit, then cancelled. Raises ProxyFailed when a call failed
        in a way that ends the claim.

        A budget refusal raises OverBudget, whatever else ended the claim:
        the container's own end, a stop, a halt, a Docker error or another
        call's failure. Only a lost lease or store comes before it, as
        nothing can be written then. A halt, a stop or a lost lease refuses
        every later call, so a refusal for the budget came before them.
        """
        try:
            try:
                done, ran = await race(
                    watching(partial(self._watched, workspace, container), state),
                    lease=running.lease,
                    halt=running.halt,
                    stop=running.stop,
                    failed=state.fail,
                )
            finally:
                await state.close()
        except Exception as raised:
            if (reason := state.budget_failure()) is None:
                raise
            if not _lost(raised, state):
                raise OverBudget(reason) from raised
            if isinstance(raised, OverBudget):
                # Lost after the refusal, while the calls ended: nothing is written.
                raise _loss(state) from None
            raise
        if (reason := state.budget_failure()) is not None and not _lost(None, state):
            raise OverBudget(reason)
        if (error := state.failure()) is not None:
            raise ProxyFailed(error)
        return done, ran

    async def run(
        self,
        engine: AsyncEngine,
        running: HeldJob,
        settings: AgentSettings,
        time_left: Callable[[AsyncEngine, datetime], Awaitable[float]],
    ) -> Outcome:
        """One claim of the job: one container, from the checks before it to its end.

        Returns the outcome to store: succeeded, or queued when the worker
        was stopped. Raises JobFailed, Halted, LeaseLost, StoreUnreachable,
        or Dropped when Docker failed in a way that may pass.
        """
        job, lease, halt, stop, writer = (
            running.job,
            running.lease,
            running.halt,
            running.stop,
            running.writer,
        )
        spec = JobSpec.model_validate(job.spec)
        if problems := refused_fields(JobKind.CLAUDE_CODE, spec):
            raise JobFailed(SPEC_REFUSED + "; ".join(problems))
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
        # An earlier claim's run succeeded, and its worker stopped before the
        # job's status was written. Nothing is left to start: the job is
        # finished, as the agent loop finishes a job whose answer is in the log.
        if recorded_success(running.steps):
            return Outcome(JobStatus.SUCCEEDED)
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
        # The named skills, checked and hashed for this start, after the older
        # containers went: a skill that fails ends the job beside none of them.
        names = spec.skills or ()
        hashes: dict[str, str] = {}
        if names:
            done, found = await race(self.hash_skills(names), lease=lease, halt=halt, stop=stop)
            lease.check()
            if stop.is_set() or not done or found is None:
                return Outcome(JobStatus.QUEUED)
            halt.check()
            hashes = found

        name = container_name(job.id, lease.epoch)
        guard = guard_name(job.id, lease.epoch)
        image = self.config.image
        await writer.append(
            StepKind.CONTAINER_STARTED,
            {
                "container": name,
                "guard": guard,
                "epoch": lease.epoch,
                "image": image,
                "session_id": str(session_id),
                "resume": resume,
                "skills": hashes,
            },
        )
        if stop.is_set():
            return Outcome(JobStatus.QUEUED)
        # For the guard, made before the container: it outlives the container.
        left = await stored(time_left(engine, job.deadline), write=False)
        if left <= 0:
            halt.set(HaltReason.DEADLINE)
        halt.check()
        model = spec.model or settings.default_model
        # The claim's token exists before the container's body names it.
        state = self.proxy.register(
            running, model, workspace=workspace, failpoints=settings.failpoints
        )
        env = agent_env(state.token, self.path.address, self.path.port, model)

        async def body() -> dict[str, Any]:
            # Read again once the guard is ready, so its setup is not taken
            # from the container's time.
            left = await stored(time_left(engine, job.deadline), write=False)
            if left <= 0:
                halt.set(HaltReason.DEADLINE)
            halt.check()
            cmd = command(left, model, session_id, resume=resume, skills=names)
            return self.container_config(
                job.id, lease.epoch, cmd, guard=guard, env=env, skills=names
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

        # Whether a failed run ended at or past the deadline.
        past_deadline = False

        async def at_end(exit_code: int, oom: bool) -> None:
            """Read the database clock, as the halt does, when a run fails. Read as it
            ends: the calls' close and the removals can take seconds. A run that ran out
            of memory keeps that reason. A failed read keeps the run's own reason."""
            nonlocal past_deadline
            if oom or failure(exit_code, oom, transcript) is None:
                return
            try:
                past_deadline = await time_left(engine, job.deadline) <= 0
            except Exception as error:
                log_failure(
                    log, "the time left was not read at the run's end", error, job_id=job.id
                )

        # Until the removals succeed, the workspace stays for the sweep.
        self._unconfirmed |= {name, guard}
        container = partial(
            self._container, name, guard, guard_lifetime(left), state, transcript, body, at_end
        )
        try:
            done, ran = await self._raced(workspace, container, running, state)
        except OverBudget as refused:
            await ended("budget")
            raise JobFailed(refused.reason) from None
        except ProxyFailed as failed:
            if isinstance(failed.error, JobFailed | Dropped):
                try:
                    await ended("proxy")
                except JobFailed as refused:
                    if not isinstance(failed.error, JobFailed):
                        raise
                    # Refused too: the call's tokens still go with the failure.
                    raise JobFailed(
                        str(refused), tokens=refused.tokens + failed.error.tokens
                    ) from refused
            elif isinstance(failed.error, Halted):
                # A halt seen first by a runtime tool call.
                await ended(failed.error.reason.value)
            # A lost lease or store: nothing more is written.
            raise failed.error from None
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
        finally:
            self.proxy.unregister(state)
        if not done or ran is None:
            await ended("stopped")
            return Outcome(JobStatus.QUEUED)
        if isinstance(ran, str):
            # The workspace passed a limit, or could not be measured in time.
            await ended("workspace")
            raise JobFailed(ran)
        exit_code, oom = ran
        if (reason := failure(exit_code, oom, transcript)) is None:
            await ended("finished", exit_code, oom)
            return Outcome(JobStatus.SUCCEEDED)
        # A failed run that ended at or after the deadline: its container's
        # `timeout` may have ended it before the halt did. The job fails for
        # its deadline.
        if past_deadline:
            await ended(HaltReason.DEADLINE.value, exit_code, oom)
            raise Halted(HaltReason.DEADLINE)
        await ended("finished", exit_code, oom)
        raise JobFailed(reason)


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
    the workspace. `time_left` is read before the guard is made, for its
    life, and again right before the container is made, for its timeout.
    """
    stopping = stop or asyncio.Event()

    async def body(running: HeldJob) -> Outcome:
        return await runner.run(engine, running, settings, time_left)

    async def run(lease: Lease, halt: Halt) -> JobStatus:
        # Before the older claims' containers go and before any start.
        settings.failpoints.hit("after_claim", takeovers=job.takeovers)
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
