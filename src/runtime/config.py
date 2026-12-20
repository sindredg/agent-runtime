"""Settings read from environment variables."""

import os
import re
import socket
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

import httpx2

from runtime.api.bounds import MAX_TIMEOUT_SECONDS, MAX_TOKEN_BUDGET
from runtime.failpoints import NAMES as FAILPOINT_NAMES
from runtime.sandbox.docker import REQUEST_TIMEOUT
from runtime.sandbox.runner import (
    DEFAULT_WORKSPACE_ENTRIES,
    DEFAULT_WORKSPACE_LIMIT_MIB,
    MAX_SECONDS,
    MIB,
    SandboxSettings,
    call_within,
)
from runtime.store.kinds import DEFAULT_KINDS, JobKind

# Seconds a stop needs besides a sandboxed call: the scope's lookup ends at a
# stop, but the intent before the call, the result after it and the release
# of the job are written in that time.
STOP_MARGIN_SECONDS = 5.0
# Seconds the worker's model proxy gives its open connections at a stop,
# once the claim's calls have ended (ADR 0048).
MODEL_PROXY_SHUTDOWN_SECONDS = 5.0
# Seconds a stop of a `claude_code` job needs for its containers, besides the
# steps: a create in flight is waited for, then the container is removed,
# then its guard. Then the model proxy shuts down.
CLAUDE_CODE_STOP_SECONDS = 3 * REQUEST_TIMEOUT + MODEL_PROXY_SHUTDOWN_SECONDS


class ConfigError(Exception):
    """A required setting is missing or has a value that cannot be used."""


def _required(env: Mapping[str, str], name: str) -> str:
    value = env.get(name, "")
    if not value:
        raise ConfigError(f"{name} is not set")
    return value


def _positive_int(env: Mapping[str, str], name: str, default: int) -> int:
    text = env.get(name, "")
    if not text:
        return default
    try:
        value = int(text)
    except ValueError:
        value = 0
    if value < 1:
        raise ConfigError(f"{name} must be a positive integer, got {text!r}")
    return value


def _optional_positive_int(env: Mapping[str, str], name: str) -> int | None:
    """A positive integer, or None when the setting is unset or empty."""
    if not env.get(name, ""):
        return None
    return _positive_int(env, name, 1)


def _positive_float(env: Mapping[str, str], name: str, default: float) -> float:
    text = env.get(name, "")
    if not text:
        return default
    try:
        value = float(text)
    except ValueError:
        value = 0.0
    # `not value > 0` also refuses NaN.
    if not value > 0 or value == float("inf"):
        raise ConfigError(f"{name} must be a positive number, got {text!r}")
    return value


def http_url(env: Mapping[str, str], name: str) -> str | None:
    """An optional http or https URL, without a trailing slash.

    Paths are appended to it, so a query or a fragment would swallow them.
    A login part is refused too, and not repeated: it may hold a password.
    """
    value = env.get(name, "")
    if not value:
        return None
    if "@" in value:
        raise ConfigError(f"{name} must not hold a user name or password")
    try:
        parts = urlsplit(value)
        parts.port  # noqa: B018 - raises on a port that is not a number
    except ValueError:
        # Never the library's text, nor the error as the cause: both repeat
        # the part they could not read.
        raise ConfigError(f"{name} is not a URL") from None
    if parts.scheme not in ("http", "https") or not parts.netloc or "?" in value or "#" in value:
        # The value is not repeated: a query or a fragment may hold a token.
        raise ConfigError(f"{name} must be an http or https URL without a query or fragment")
    return value.rstrip("/")


def _notify_url(env: Mapping[str, str]) -> str | None:
    """NOTIFY_URL: where a parked job's question is posted (ADR 0029). None when unset.

    Kept exactly as given: the POST goes to that address, query included.
    A login part or a fragment is refused. The value is never repeated: a
    webhook's path or query can hold a token.
    """
    value = env.get("NOTIFY_URL", "")
    if not value:
        return None
    try:
        parts = urlsplit(value)
        parts.port  # noqa: B018 - raises on a port that is not a number
    except ValueError:
        raise ConfigError("NOTIFY_URL is not a URL") from None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ConfigError("NOTIFY_URL must be an http or https URL with a host")
    if "@" in parts.netloc or "#" in value:
        raise ConfigError("NOTIFY_URL must not hold a user name, a password or a fragment")
    if any(ord(char) <= 32 or ord(char) == 127 for char in value):
        raise ConfigError("NOTIFY_URL must not hold spaces or control characters")
    try:
        # The client parses it again for each POST. A URL it refuses would
        # otherwise fail every round, never as a failed delivery.
        httpx2.URL(value)
    except httpx2.InvalidURL:
        raise ConfigError("NOTIFY_URL is not a URL the HTTP client takes") from None
    return value


# The job kinds a worker can run. A kind the store knows but no runner
# serves is refused at start, never claimed and left unrun. `claude_code`
# also needs its image and the sandbox: see `WorkerConfig.from_env`.
RUNNABLE_KINDS = frozenset({JobKind.AGENT, JobKind.CLAUDE_CODE})


def _worker_kinds(env: Mapping[str, str]) -> tuple[JobKind, ...]:
    """WORKER_KINDS: the job kinds this worker claims, comma-separated. Default `agent`."""
    value = env.get("WORKER_KINDS", "")
    if not value:
        return DEFAULT_KINDS
    names = [name.strip() for name in value.split(",")]
    if not all(names):
        raise ConfigError(f"WORKER_KINDS must be kind names separated by commas, got {value!r}")
    kinds: list[JobKind] = []
    for name in names:
        if name not in JobKind:
            raise ConfigError(
                f"WORKER_KINDS names an unknown kind {name!r}; the kinds are {', '.join(JobKind)}"
            )
        kind = JobKind(name)
        if kind not in RUNNABLE_KINDS:
            raise ConfigError(
                f"WORKER_KINDS names {name}, which is not supported by this worker yet"
            )
        if kind not in kinds:
            kinds.append(kind)
    return tuple(kinds)


TRACKER_KINDS = ("fake", "gitea")
# Gitea's names for a repository's owner and name.
# A name of dots only would make a path like `/repos/../..` of the URL.
_GITEA_NAME = r"(?!\.+(?:/|$))[A-Za-z0-9_.-]+"
GITEA_REPO = re.compile(rf"{_GITEA_NAME}/{_GITEA_NAME}")
# Letters and digits only: a token that could break a header line could end
# up in an error message, and from there in the step log.
GITEA_TOKEN = re.compile(r"[A-Za-z0-9]+")


@dataclass(frozen=True, slots=True)
class TrackerConfig:
    """The issue tracker the `create_issue` tool opens issues in.

    TRACKER_KIND picks it: `fake` (the default) or `gitea`. Gitea also needs
    TRACKER_REPO (`owner/name`) and TRACKER_TOKEN, a token that can write
    issues and read its own user. The token is never printed.
    """

    kind: str
    url: str
    repo: str = ""
    token: str = field(default="", repr=False)

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> TrackerConfig | None:
        """None when TRACKER_URL is not set: the tool is then not offered."""
        url = http_url(env, "TRACKER_URL")
        kind = env.get("TRACKER_KIND") or "fake"
        if kind not in TRACKER_KINDS:
            raise ConfigError(
                f"TRACKER_KIND must be one of {', '.join(TRACKER_KINDS)}, got {kind!r}"
            )
        if url is None:
            return None
        if kind == "fake":
            return cls(kind, url)
        repo, token = _required(env, "TRACKER_REPO"), _required(env, "TRACKER_TOKEN")
        if not GITEA_REPO.fullmatch(repo):
            raise ConfigError(f"TRACKER_REPO must be owner/name, got {repo!r}")
        if not GITEA_TOKEN.fullmatch(token):
            # The value is not repeated: it is a secret.
            raise ConfigError("TRACKER_TOKEN must be letters and digits only")
        return cls(kind, url, repo, token)


@dataclass(frozen=True, slots=True)
class ProviderConfig:
    """Which provider to call and how.

    ANTHROPIC_BASE_URL picks the provider: unset means the Claude API, and
    the compose stack points it at the fake provider. It is checked as
    `http_url` checks a URL, so a login in it is refused and not repeated.
    MODEL is the model for jobs that do not name one. No model id is
    written in the code.
    """

    # Left out of repr(), as TrackerConfig.token is. The base URL can hold
    # a login.
    api_key: str = field(repr=False)
    base_url: str | None = field(repr=False)
    model: str
    max_tokens: int

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> ProviderConfig:
        env = os.environ if env is None else env
        return cls(
            api_key=_required(env, "ANTHROPIC_API_KEY"),
            base_url=http_url(env, "ANTHROPIC_BASE_URL"),
            model=_required(env, "MODEL"),
            max_tokens=_positive_int(env, "MAX_TOKENS", 16_000),
        )


@dataclass(frozen=True, slots=True)
class SandboxConfig:
    """Where the worker starts tool containers, and what they get.

    SANDBOX_IMAGE switches the sandboxed tools on. Unset, they are not offered.
    """

    docker_socket: str
    settings: SandboxSettings
    # Docker networks whose subnets no scope can reach: the runtime's own.
    # The worker adds them, and the guard network's, to the deny list when
    # it starts (ADR 0009).
    deny_networks: tuple[str, ...] = ()

    @property
    def denied_networks(self) -> tuple[str, ...]:
        """The networks whose subnets go into the deny list: the guards' own first.

        The guards' network is in it so that one job's command cannot reach
        another job's guard or command.
        """
        if self.settings.network is None:
            return ()
        return (self.settings.network, *self.deny_networks)

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> SandboxConfig | None:
        env = os.environ if env is None else env
        image = env.get("SANDBOX_IMAGE", "")
        if not image:
            return None
        guard_image = env.get("GUARD_IMAGE") or None
        network = env.get("SANDBOX_NETWORK") or None
        if (guard_image is None) != (network is None):
            raise ConfigError("GUARD_IMAGE and SANDBOX_NETWORK are set together or not at all")
        deny_networks = tuple(
            name.strip() for name in env.get("SANDBOX_DENY_NETWORKS", "").split(",") if name.strip()
        )
        if guard_image is not None and not deny_networks:
            # A scoped tool on the runtime's own network could reach Postgres.
            raise ConfigError("SANDBOX_DENY_NETWORKS must name the runtime's own networks")
        return cls(
            docker_socket=env.get("DOCKER_SOCKET") or "/var/run/docker.sock",
            settings=SandboxSettings(
                image=image,
                volume=_required(env, "SANDBOX_VOLUME"),
                timeout=_positive_float(env, "SANDBOX_TIMEOUT_SECONDS", 30.0),
                workspace_limit=(
                    _positive_int(env, "SANDBOX_WORKSPACE_LIMIT_MIB", DEFAULT_WORKSPACE_LIMIT_MIB)
                    * MIB
                ),
                workspace_entries=_positive_int(
                    env, "SANDBOX_WORKSPACE_FILE_LIMIT", DEFAULT_WORKSPACE_ENTRIES
                ),
                watch_interval=_positive_float(env, "SANDBOX_WORKSPACE_POLL_SECONDS", 1.0),
                guard_image=guard_image,
                network=network,
            ),
            deny_networks=deny_networks,
        )


# Container limits of a `claude_code` job (docs/claude-code/claude-code-image.md). The
# coding agent's scripted sessions pass at a quarter of the memory, the
# processes and the CPUs. The rest is for the build's own tools, which is not
# measured.
CLAUDE_CODE_MEMORY_MIB = 1024
# Docker refuses a memory limit below 6 MiB, and one in bytes past a
# signed 64-bit number.
MIN_MEMORY_MIB = 6
MAX_MEMORY_MIB = 2**43 - 1
CLAUDE_CODE_PIDS = 256
# The kernel refuses a process limit above its own most, and Docker the
# container with it.
MAX_PIDS = 4_194_304
CLAUDE_CODE_CPUS = 2.0
# Its workspace limits. A coding job's dependencies can pass the sandbox's
# 100,000 entries, and a walk over them its 3 s.
CLAUDE_CODE_WORKSPACE_LIMIT_MIB = 2048
CLAUDE_CODE_WORKSPACE_ENTRIES = 500_000
CLAUDE_CODE_MEASURE_SECONDS = 10.0
# Seconds between two measurements while the coding agent runs. Not the
# sandbox's 1 s: one walk may take its 10 s.
CLAUDE_CODE_POLL_SECONDS = 10.0
# The worker's TCP port that a `claude_code` container may reach (ADR 0049).
MODEL_PROXY_PORT = 8081


@dataclass(frozen=True, slots=True)
class ClaudeCodeConfig:
    """The container a `claude_code` job runs in, and the limits of its workspace.

    CLAUDE_CODE_IMAGE names the image. A worker runs the kind only with the
    image and the sandbox set: the container takes the sandbox's volume and user.
    """

    image: str
    memory: int = CLAUDE_CODE_MEMORY_MIB * MIB
    pids: int = CLAUDE_CODE_PIDS
    cpus: float = CLAUDE_CODE_CPUS
    # The soft size limit of the job's workspace in bytes, its limit on
    # files and directories, the seconds one measurement of it may take, and
    # the seconds between two measurements while the container runs.
    workspace_limit: int = CLAUDE_CODE_WORKSPACE_LIMIT_MIB * MIB
    workspace_entries: int = CLAUDE_CODE_WORKSPACE_ENTRIES
    measure_within: float = CLAUDE_CODE_MEASURE_SECONDS
    watch_interval: float = CLAUDE_CODE_POLL_SECONDS
    # The internal Docker network the worker and the guards of the kind's
    # containers share, and the worker's port on it (ADR 0049).
    proxy_network: str | None = None
    proxy_port: int = MODEL_PROXY_PORT
    # The Docker volume of skill folders the operator fills, and where this
    # worker mounts it, read-only (docs/claude-code/skills.md). Both or neither. That
    # both name one volume is the operator's to keep, as for the workspaces.
    skills_volume: str | None = None
    skills_root: Path | None = None
    # For failure tests only (KEEP_OLDER_CONTAINERS set to 1): a newer claim and the
    # sweep leave an older claim's container of a job that is not final
    # running, so a test can show what it can still do. A worker still removes
    # its own container, and the sweep a final job's.
    keep_older: bool = False

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> ClaudeCodeConfig | None:
        """None when CLAUDE_CODE_IMAGE is not set. The limits are checked either way."""
        env = os.environ if env is None else env
        cpus = _positive_float(env, "CLAUDE_CODE_CPUS", CLAUDE_CODE_CPUS)
        if cpus < 0.01:
            # Docker refuses a CPU limit below 0.01.
            raise ConfigError(f"CLAUDE_CODE_CPUS must be at least 0.01, got {cpus:g}")
        memory = _positive_int(env, "CLAUDE_CODE_MEMORY_MIB", CLAUDE_CODE_MEMORY_MIB)
        if memory < MIN_MEMORY_MIB:
            raise ConfigError(
                f"CLAUDE_CODE_MEMORY_MIB must be at least {MIN_MEMORY_MIB}, got {memory}"
            )
        if memory > MAX_MEMORY_MIB:
            raise ConfigError(
                f"CLAUDE_CODE_MEMORY_MIB must be at most {MAX_MEMORY_MIB}, got {memory}"
            )
        pids = _positive_int(env, "CLAUDE_CODE_PIDS", CLAUDE_CODE_PIDS)
        if pids > MAX_PIDS:
            raise ConfigError(f"CLAUDE_CODE_PIDS must be at most {MAX_PIDS}, got {pids}")
        poll = _positive_float(env, "CLAUDE_CODE_WORKSPACE_POLL_SECONDS", CLAUDE_CODE_POLL_SECONDS)
        if poll > MAX_SECONDS:
            raise ConfigError(
                f"CLAUDE_CODE_WORKSPACE_POLL_SECONDS must be at most {MAX_SECONDS:g}, got {poll:g}"
            )
        measure = _positive_float(
            env, "CLAUDE_CODE_WORKSPACE_MEASURE_SECONDS", CLAUDE_CODE_MEASURE_SECONDS
        )
        if measure > MAX_SECONDS:
            raise ConfigError(
                f"CLAUDE_CODE_WORKSPACE_MEASURE_SECONDS must be at most {MAX_SECONDS:g},"
                f" got {measure:g}"
            )
        port = _positive_int(env, "MODEL_PROXY_PORT", MODEL_PROXY_PORT)
        if port > 65535:
            raise ConfigError(f"MODEL_PROXY_PORT must be a port from 1 to 65535, got {port}")
        skills_volume = env.get("SKILLS_VOLUME") or None
        skills_root = env.get("SKILLS_ROOT") or None
        if (skills_volume is None) != (skills_root is None):
            raise ConfigError("SKILLS_VOLUME and SKILLS_ROOT are set together or not at all")
        config = cls(
            image=env.get("CLAUDE_CODE_IMAGE", ""),
            memory=memory * MIB,
            pids=pids,
            cpus=cpus,
            workspace_limit=(
                _positive_int(
                    env, "CLAUDE_CODE_WORKSPACE_LIMIT_MIB", CLAUDE_CODE_WORKSPACE_LIMIT_MIB
                )
                * MIB
            ),
            workspace_entries=_positive_int(
                env, "CLAUDE_CODE_WORKSPACE_FILE_LIMIT", CLAUDE_CODE_WORKSPACE_ENTRIES
            ),
            measure_within=measure,
            watch_interval=poll,
            proxy_network=env.get("MODEL_PROXY_NETWORK") or None,
            proxy_port=port,
            skills_volume=skills_volume,
            skills_root=None if skills_root is None else Path(skills_root),
            keep_older=env.get("KEEP_OLDER_CONTAINERS") == "1",
        )
        return config if config.image else None


def _check_claude_code(
    claude_code: ClaudeCodeConfig | None, sandbox: SandboxConfig | None, stop_grace_seconds: float
) -> None:
    """Refuse `claude_code` in WORKER_KINDS without what its container needs, or a stop
    grace period that its container does not fit in."""
    missing = []
    if claude_code is None:
        missing.append("CLAUDE_CODE_IMAGE")
    if sandbox is None:
        missing.append("the sandbox (SANDBOX_IMAGE and SANDBOX_VOLUME)")
    elif sandbox.settings.guard_image is None:
        # The container's one path to its worker sits in a guard.
        missing.append("GUARD_IMAGE")
    if claude_code is not None and claude_code.proxy_network is None:
        missing.append("MODEL_PROXY_NETWORK")
    if missing:
        raise ConfigError(f"WORKER_KINDS includes claude_code, which needs {' and '.join(missing)}")
    assert claude_code is not None and sandbox is not None  # noqa: S101 - checked above
    if claude_code.proxy_network not in sandbox.deny_networks:
        # A scoped tool call of the agent kind could reach the worker's port on it.
        raise ConfigError(
            f"MODEL_PROXY_NETWORK ({claude_code.proxy_network}) must be in"
            " SANDBOX_DENY_NETWORKS: a scoped tool call could reach the worker on it"
        )
    if stop_grace_seconds < CLAUDE_CODE_STOP_SECONDS + STOP_MARGIN_SECONDS:
        # A stop would kill the worker before its job's container is removed
        # and the job released.
        raise ConfigError(
            f"a stop of a claude_code job can take {CLAUDE_CODE_STOP_SECONDS:g} s for its"
            f" containers and the model proxy, and {STOP_MARGIN_SECONDS:g} s for the steps:"
            " more than"
            f" STOP_GRACE_SECONDS ({stop_grace_seconds:g})"
        )


def _check_skills(
    claude_code: ClaudeCodeConfig | None, sandbox: SandboxConfig | None, workspace_root: Path
) -> None:
    """Refuse a skills volume that is the workspaces' volume, or a skills root that is, holds
    or lies inside the workspace root: a job could name another job's workspace as a skill."""
    if claude_code is None or claude_code.skills_root is None:
        return
    if sandbox is not None and claude_code.skills_volume == sandbox.settings.volume:
        raise ConfigError(
            f"SKILLS_VOLUME ({claude_code.skills_volume}) is SANDBOX_VOLUME: a job could name"
            " another job's workspace as a skill"
        )
    skills, workspaces = claude_code.skills_root.resolve(), workspace_root.resolve()
    if skills.is_relative_to(workspaces) or workspaces.is_relative_to(skills):
        raise ConfigError(
            f"SKILLS_ROOT ({skills}) is, holds or lies inside WORKSPACE_ROOT ({workspaces}):"
            " a job could name another job's workspace as a skill"
        )


@dataclass(frozen=True, slots=True)
class WorkerConfig:
    # Holds the app role's password: left out of repr().
    database_url: str = field(repr=False)
    provider: ProviderConfig
    # Appears as `lease_owner` on the jobs this worker holds.
    worker_id: str
    # Each job gets the directory `<workspace_root>/<job id>`.
    workspace_root: Path
    # Seconds between two looks for a job when none was found.
    poll_interval: float
    # Touched every few seconds; the container health check reads its age.
    alive_file: Path
    # How long a claim holds a job. A job whose lease ran out is taken over
    # by the next worker that looks for one.
    lease_seconds: float
    # How often the worker renews the lease of the job it is running.
    heartbeat_seconds: float
    # Where the `create_issue` tool opens issues. Unset, the tool is not offered.
    tracker: TrackerConfig | None
    # For chaos tests only. The failpoint at which the worker ends its own
    # process, and the tool the tool failpoints are limited to.
    failpoint: str | None
    failpoint_tool: str | None
    # Set when FAILPOINT_SUMMARY=1: `after_model_request` stops the worker
    # only at a summary request.
    failpoint_summary: bool
    # Set when CHAOS_TOOLS=1: the directory the `crash_worker` tool logs its
    # runs to. Unset, that tool is not offered.
    chaos_log_dir: Path | None
    # Unset when SANDBOX_IMAGE is not set: no sandboxed tools then.
    sandbox: SandboxConfig | None
    # How often the worker removes the workspaces of final and unknown jobs.
    sweep_interval: float
    # Seconds the worker gets after SIGTERM before it is killed: compose's
    # `stop_grace_period`, which sets this too. A sandboxed call has to fit.
    stop_grace_seconds: float
    # Where parked jobs' questions are posted. Unset, this worker posts none.
    # Left out of repr(): a webhook's address can hold a token.
    notify_url: str | None = field(default=None, repr=False)
    # The tokens of a response at which the job's conversation is summarised
    # (ADR 0033). Unset, a job this worker starts never summarises.
    summary_trigger: int | None = None
    # The job kinds this worker claims. A job of another kind is left to
    # a worker that runs it.
    kinds: tuple[JobKind, ...] = DEFAULT_KINDS
    # Unset when CLAUDE_CODE_IMAGE is not set.
    claude_code: ClaudeCodeConfig | None = None

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> WorkerConfig:
        env = os.environ if env is None else env
        lease_seconds = _positive_float(env, "LEASE_SECONDS", 30.0)
        heartbeat_seconds = _positive_float(env, "HEARTBEAT_SECONDS", 10.0)
        if heartbeat_seconds >= lease_seconds:
            # A lease that is not renewed before it ends is lost on every job.
            raise ConfigError(
                f"HEARTBEAT_SECONDS ({heartbeat_seconds:g}) must be shorter than"
                f" LEASE_SECONDS ({lease_seconds:g})"
            )
        failpoint = env.get("FAILPOINT") or None
        if failpoint is not None and failpoint not in FAILPOINT_NAMES:
            raise ConfigError(
                f"FAILPOINT must be one of {', '.join(FAILPOINT_NAMES)}, got {failpoint!r}"
            )
        chaos_log_dir = None
        if env.get("CHAOS_TOOLS") == "1":
            chaos_log_dir = Path(_required(env, "CHAOS_LOG_DIR"))
        stop_grace_seconds = _positive_float(env, "STOP_GRACE_SECONDS", 75.0)
        sandbox = SandboxConfig.from_env(env)
        kinds = _worker_kinds(env)
        claude_code = ClaudeCodeConfig.from_env(env)
        if JobKind.CLAUDE_CODE in kinds:
            _check_claude_code(claude_code, sandbox, stop_grace_seconds)
        workspace_root = Path(env.get("WORKSPACE_ROOT") or "/tmp/workspaces")  # noqa: S108
        _check_skills(claude_code, sandbox, workspace_root)
        if sandbox is not None:
            within = call_within(sandbox.settings)
            if within + STOP_MARGIN_SECONDS > stop_grace_seconds:
                # A stop would kill the worker in the middle of a call, or
                # before its result is stored, and an interrupted run_shell
                # call needs a person.
                raise ConfigError(
                    f"a sandboxed call can take {within:g} s (SANDBOX_TIMEOUT_SECONDS"
                    f" {sandbox.settings.timeout:g} plus the start and Docker requests), and"
                    f" the steps around it {STOP_MARGIN_SECONDS:g} s more: more than"
                    f" STOP_GRACE_SECONDS ({stop_grace_seconds:g})"
                )
        return cls(
            database_url=_required(env, "DATABASE_URL"),
            provider=ProviderConfig.from_env(env),
            worker_id=env.get("WORKER_ID") or f"{socket.gethostname()}-{os.getpid()}",
            workspace_root=workspace_root,
            poll_interval=_positive_float(env, "POLL_INTERVAL_SECONDS", 1.0),
            alive_file=Path(env.get("WORKER_ALIVE_FILE") or "/tmp/worker.alive"),  # noqa: S108
            lease_seconds=lease_seconds,
            heartbeat_seconds=heartbeat_seconds,
            tracker=TrackerConfig.from_env(env),
            failpoint=failpoint,
            failpoint_tool=env.get("FAILPOINT_TOOL") or None,
            failpoint_summary=env.get("FAILPOINT_SUMMARY") == "1",
            chaos_log_dir=chaos_log_dir,
            sandbox=sandbox,
            sweep_interval=_positive_float(env, "SWEEP_INTERVAL_SECONDS", 300.0),
            stop_grace_seconds=stop_grace_seconds,
            notify_url=_notify_url(env),
            summary_trigger=_optional_positive_int(env, "SUMMARY_TRIGGER"),
            kinds=kinds,
            claude_code=claude_code,
        )


DEFAULT_ALLOWED_HOSTS = ("localhost", "127.0.0.1")
# The API's database pool: 5 connections kept open and 10 more on demand.
API_POOL_SIZE = 5
API_POOL_OVERFLOW = 10
# Each event stream's poll takes one connection of the pool. The limit on
# open streams leaves at least this many connections for the other routes.
API_POOL_LEFT_FOR_ROUTES = 5
MAX_EVENT_STREAMS_CEILING = API_POOL_SIZE + API_POOL_OVERFLOW - API_POOL_LEFT_FOR_ROUTES
DEFAULT_MAX_EVENT_STREAMS = 10


def _one_process(env: Mapping[str, str]) -> None:
    """The API runs as one process: its stream count and its pool are per process.

    uvicorn reads `WEB_CONCURRENCY` for its number of worker processes.
    """
    value = env.get("WEB_CONCURRENCY")
    if value is not None and value.strip() != "1":
        raise ConfigError(
            f"WEB_CONCURRENCY must be 1 or unset, got {value!r}: the API runs as one process,"
            " and its event stream limit and database pool are per process"
        )


_HOST_NAME = re.compile(r"[a-z0-9]([a-z0-9.-]*[a-z0-9])?")


def allowed_hosts(env: Mapping[str, str]) -> tuple[str, ...]:
    """API_ALLOWED_HOSTS: comma-separated names, without ports. No wildcards."""
    value = env.get("API_ALLOWED_HOSTS")
    if value is None:
        return DEFAULT_ALLOWED_HOSTS
    names = tuple(name.strip().lower() for name in value.split(",") if name.strip())
    if not names or not all(_HOST_NAME.fullmatch(name) for name in names):
        raise ConfigError(
            "API_ALLOWED_HOSTS must be host names or IPv4 addresses, without ports or wildcards"
        )
    return names


@dataclass(frozen=True, slots=True)
class ApiConfig:
    # Holds the app role's password: left out of repr().
    database_url: str = field(repr=False)
    # Used for a submission that does not give its own.
    default_token_budget: int
    default_timeout_seconds: int
    # The API has no authentication. It listens on localhost unless told otherwise.
    host: str
    port: int
    # The names a request may address the API by, in its Host and Origin.
    allowed_hosts: tuple[str, ...] = DEFAULT_ALLOWED_HOSTS
    # Event streams open at once; the next is refused with 429.
    max_event_streams: int = DEFAULT_MAX_EVENT_STREAMS

    def __post_init__(self) -> None:
        # A submission without its own value takes these: the same bounds.
        if not 1 <= self.default_token_budget <= MAX_TOKEN_BUDGET:
            raise ConfigError(
                f"DEFAULT_TOKEN_BUDGET must be from 1 to {MAX_TOKEN_BUDGET},"
                f" got {self.default_token_budget}"
            )
        if not 1 <= self.default_timeout_seconds <= MAX_TIMEOUT_SECONDS:
            raise ConfigError(
                f"DEFAULT_TIMEOUT_SECONDS must be from 1 to {MAX_TIMEOUT_SECONDS},"
                f" got {self.default_timeout_seconds}"
            )
        if self.max_event_streams < 1:
            raise ConfigError(
                f"API_MAX_EVENT_STREAMS must be at least 1, got {self.max_event_streams}"
            )
        if self.max_event_streams > MAX_EVENT_STREAMS_CEILING:
            raise ConfigError(
                f"API_MAX_EVENT_STREAMS must be at most {MAX_EVENT_STREAMS_CEILING},"
                f" got {self.max_event_streams}: the streams would leave fewer than"
                f" {API_POOL_LEFT_FOR_ROUTES} of the pool's {API_POOL_SIZE + API_POOL_OVERFLOW}"
                " connections to the other routes"
            )

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> ApiConfig:
        env = os.environ if env is None else env
        _one_process(env)
        return cls(
            database_url=_required(env, "DATABASE_URL"),
            default_token_budget=_positive_int(env, "DEFAULT_TOKEN_BUDGET", 1_000_000),
            default_timeout_seconds=_positive_int(env, "DEFAULT_TIMEOUT_SECONDS", 3600),
            host=env.get("API_HOST") or "127.0.0.1",
            port=_positive_int(env, "API_PORT", 8000),
            allowed_hosts=allowed_hosts(env),
            max_event_streams=_positive_int(
                env, "API_MAX_EVENT_STREAMS", DEFAULT_MAX_EVENT_STREAMS
            ),
        )
