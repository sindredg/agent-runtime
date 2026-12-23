"""One job of the delivery run without the runtime: the restart script, and what it did.

The script starts the coding agent's container. While that did not end by itself, it starts
it again, with the same workspace and session. The job, the container, the moment of
each kill and the count of the cost are those of the delivery run, by the same code.
"""

import asyncio
import json
import shutil
import subprocess
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from ipaddress import IPv4Address
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import NotRequired, TypedDict, cast
from uuid import UUID, uuid4

import claude_code_project as project
from claude_code_delivery import forge, settings, verdicts, watch
from claude_code_delivery import record as r
from claude_code_keyed.verdicts import show
from claude_code_workers import FAKE_PROVIDER, IMAGE, SKILLS, Workers, load_skills
from integration.conftest import REPO_ROOT
from lab.conftest import GITEA_URL
from runtime.config import ClaudeCodeConfig
from runtime.provider.messages import CLAUDE_API_URL
from runtime.sandbox.docker import Docker
from runtime.scope import FIXED_DENY
from runtime.store.jobs import Job
from runtime.store.status import JobStatus
from runtime.store.steps import Step, StepKind
from runtime.worker import claude_code as agent
from runtime.worker.held_job import cut
from runtime.worker.model_proxy import ModelProxy, agent_env

COMPOSE_FILE = Path(__file__).parent / "compose.alone.yml"
NETWORK, PORT = "agent-runtime_alone", 8000  # as in the Compose file
# <provider>/<number>-<task>/work holds raw files. The workflow uploads `checked` only.
RECORDS = REPO_ROOT / ".claude-code-alone"
TWINS = "dashboard dashboard dashboard markdown markdown-push"
# From the first twin's set-up. Then no container is started any more, and the step has time
# left to write the evidence. One twin waits as long as one delivery run does.
SERIES_SECONDS = {"fake": 1_800, "claude": 13_500}
# The provider keeps a prompt in its cache for 5 minutes after its last use.
CACHE_SECONDS = 420

# What the skill says of the runtime's own part. Without it the commands stay.
PROMISES = (
    " The runtime records each call. A call that\n"
    "succeeded is not made again: the same input returns its result.",
    " After a success, the same input again returns that\n"
    "  result and changes nothing, up to a limit for the whole run, counted over\n"
    "  all calls; past it, an error says so.\n"
    "- A call that was interrupted, or whose result was an error, can be sent\n"
    "  again with the same input. The runtime first checks whether it happened,\n"
    "  where the tool can tell; the call may then run again. After an error,\n"
    "  changing the input is quicker: the same input waits up to a minute first.\n"
    "- To make a second, separate change, change the input.\n"
    "- A result that says the check could not tell means nothing was sent. Try\n"
    "  the same input again later.",
)

# As the worker prepares a start. It runs in the gateway, as the workspace's owner.
PREPARE = """
import json, sys
from pathlib import Path
from uuid import UUID
from runtime.worker.claude_code import prepare_start
from runtime.worker.workspace import prepare_workspace
root, job, session, spec = Path("/workspaces"), *map(UUID, sys.argv[1:]), json.load(sys.stdin)
prepare_workspace(root, job, spec.get("files", {}))
print(json.dumps(prepare_start(root, job, session, spec["prompt"])))
"""

WRITTEN = """
import os, sys
path = os.path.join("/workspaces", *sys.argv[1:])
print(os.lstat(path).st_mtime if os.path.lexists(path) else "inf")
"""


class Start(TypedDict):
    resume: bool
    exit_code: int | None  # 137 for a killed one
    started_at: str  # by Docker, empty before its end. Between two is the harness's own work.
    finished_at: str


class Kill(TypedDict):  # read once the container no longer ran
    start: int
    exit_code: int
    answers: int  # whole ones in this start
    in_flight: bool  # the model call that the kill was meant to hit ended by it
    after_writing: bool  # that call began after the built file was last written
    built_bytes: int  # the task's built file and the session file
    session_bytes: int
    forge_calls: int  # `push` and `open_pull_request`, in all starts so far
    branches: int  # in the repository, `main` included
    push_seen: bool  # the session file holds the answer of a push that took effect


class Record(TypedDict):
    format: int
    provider: str
    task: str
    model: str
    commit: str  # the harness's own
    image: str  # the coding agent's image id
    started_at: str
    session: str
    # "itself", "wait" at the longest wait for one twin, or "series" at the time or the
    # cost stop of all twins together. Empty if the run failed before.
    ended: str
    finished: bool  # by the runtime's rule for the coding agent's success
    seconds: float  # from the first start to the last end, by Docker
    starts: list[Start]
    kills: list[Kill]
    calls: list[r.Call]
    tokens: int  # of whole answers
    uncertain_calls: int  # cut or without an answer: their usage is not known
    cost: r.Cost
    operations: list[r.Operation]  # one for each call of a forge tool
    names_pull_request: bool  # the last answer
    commits: NotRequired[int]  # on all branches, without the base
    forge: NotRequired[r.ForgeRead]
    delivery: NotRequired[r.Delivery]
    hits: int  # places the scan found the key or the forge token
    errors: list[tuple[str, str]]


@dataclass
class Series:
    """The twins of one run, one after the other, and what they have cost together."""

    provider: str
    key: str = field(repr=False)
    until: float
    reported: float = 0
    uncertain: float = 0
    # Either ends the list for good: a cost stop was reached, or an agent may have made calls
    # that are missing from the count.
    stopped: bool = False
    uncounted: bool = False

    def add(self, cost: r.Cost) -> None:
        self.reported += cost["reported_usd"]
        self.uncertain += cost["uncertain_usd"]

    def rest(self) -> None:
        """Let the prompt cache expire before the next twin. Its first call shows if it did."""
        ended = self.stopped or self.uncounted
        if self.provider == "claude" and self.reported + self.uncertain and not ended:
            time.sleep(max(0, min(CACHE_SECONDS, self.until - time.monotonic())))

    def over(self, cost: r.Cost) -> bool:
        """Whether the list has ended, with this twin's cost so far.

        A cost stop is for good: a call in flight can still end for less than it counts now."""
        reported = self.reported + cost["reported_usd"]
        most = reported + self.uncertain + cost["uncertain_usd"]
        self.stopped |= reported >= settings.COST_STOP_USD or most >= settings.COST_STOP_TOTAL_USD
        return self.stopped or self.uncounted or time.monotonic() >= self.until


def twins(environ: Mapping[str, str]) -> list[settings.Task]:
    """The tasks to run, in order. Raises ValueError with a sentence that quotes no value."""
    names = (environ.get("CLAUDE_CODE_ALONE_TWINS") or TWINS).split()
    if not names or not set(names) <= set(settings.TASKS):
        raise ValueError(f"CLAUDE_CODE_ALONE_TWINS takes only {', '.join(settings.TASKS)}.")
    return [settings.TASKS[name] for name in names]


def plain_skills(folder: Path) -> Path:
    """The repository's skills in `folder`, without the runtime's promises."""
    copy = shutil.copytree(SKILLS, folder / "skills")
    page = copy / "runtime-tools" / "SKILL.md"
    text = page.read_text()
    for promise in PROMISES:
        if text.count(promise) != 1:
            raise ValueError("The skill changed: read again what only the runtime does.")
        text = text.replace(promise, "")
    page.write_text(text)
    return copy


def steps(log: str, job: UUID) -> list[Step]:
    """The gateway's lines as steps, each start's number in the place of a claim's."""
    at = datetime.fromisoformat
    return [
        Step(job, e["seq"], StepKind(e["kind"]), e["payload"], e["start"], at(e["at"]))
        for e in map(json.loads, log.splitlines())
    ]


def whole(call: r.Call) -> bool:
    return call["status"] == 200 and not call["cut"]


def planned(task: settings.Task, kill: Kill) -> bool:
    """Whether the kill hit at the task's moment, the same as in the delivery run."""
    if kill["exit_code"] != 137:
        return False
    if task.stop_tool:
        return kill["branches"] == 2 and not kill["push_seen"]
    written = kill["built_bytes"] > 0 and kill["session_bytes"] > 0
    called = kill["answers"] >= task.answers and kill["in_flight"] and kill["after_writing"]
    return written and called and kill["forge_calls"] == 0


def problems(record: Record) -> list[str]:
    """Why the measurement is not valid. How the job went is no reason."""
    task, kills = settings.TASKS[record["task"]], record["kills"]
    found = [f"{label}: {error}" for label, error in record["errors"]]
    if len(kills) != task.kills + bool(task.stop_tool) or not all(planned(task, k) for k in kills):
        found.append("The kills are not those of the task.")
    if record["ended"] not in ("itself", "wait"):
        found.append("The time or the cost stop of all twins ended it.")
    if "forge" not in record:
        found.append("The repository was not read.")
    if record["hits"] != 0:
        found.append("The scan did not report zero hits.")
    return found


@dataclass
class Twin:
    series: Series
    task: settings.Task
    job: UUID = field(default_factory=uuid4)
    session: UUID = field(default_factory=uuid4)
    repository: forge.Forge = field(init=False)
    gateway: str = field(init=False)  # its container
    log: str = field(default="", repr=False)
    steps: list[Step] = field(default_factory=list, repr=False)
    progress_at: float = 0
    refused: bool = False  # the gateway refused a call for its price
    aim: int = 0  # the model call that the last kill was meant to hit
    record: Record = field(init=False)

    def __post_init__(self) -> None:
        self.submission = self.task.submission()
        self.volume, self.skills = (f"test-{kind}-{self.job.hex}" for kind in ("alone", "skills"))
        self.record = Record(
            format=1,
            provider=self.series.provider,
            task=self.task.name,
            model=self.task.model,
            commit=forge.git(REPO_ROOT, "rev-parse", "HEAD").decode().strip(),
            image=project.local_docker("image", "inspect", "--format", "{{.Id}}", IMAGE).strip(),
            started_at=datetime.now(UTC).isoformat(),
            session=str(self.session),
            ended="",
            finished=False,
            seconds=0,
            starts=[],
            kills=[],
            calls=[],
            tokens=0,
            uncertain_calls=0,
            cost=verdicts.cost([], False, self.task.model),
            operations=[],
            names_pull_request=False,
            hits=-1,
            errors=[],
        )

    @contextmanager
    def attempt(self, label: str) -> Iterator[None]:
        """A failure is recorded, and what can still be read is read."""
        try:
            yield
        except Exception as error:
            self.record["errors"].append((label, type(error).__name__))

    @contextmanager
    def up(self) -> Iterator[None]:
        """A repository, two volumes and a gateway of its own. Only the repository stays."""
        self.repository = forge.set_up(f"alone-{self.job.hex[:16]}")
        fake = self.series.provider == "fake"
        left = settings.COST_STOP_TOTAL_USD - self.series.reported - self.series.uncertain
        env = {
            **project.paths(),
            **self.repository.settings(),
            "DOCKER_GID": project.group(),  # The stack's file asks for it.
            "CLAUDE_API_KEY": self.series.key,
            "ALONE_PROVIDER_URL": FAKE_PROVIDER if fake else CLAUDE_API_URL,
            "ALONE_SCENARIOS": "" if self.task.job_file == settings.JOB_FILE else "/scenarios",
            "ALONE_HOLD_TOOL": self.task.stop_tool,
            "ALONE_MODEL": self.task.model,
            "ALONE_LEFT_USD": str(left),
            "ALONE_RATES": json.dumps(settings.USD_PER_MILLION[self.task.model]),
            "ALONE_JOB": str(self.job),
            "ALONE_WORKSPACES": self.volume,
        }
        services = Workers("", env, "", files=(COMPOSE_FILE,))
        try:
            for name in (self.volume, self.skills):
                project.local_docker("volume", "create", "--label", project.OWNER, name)
            with TemporaryDirectory() as folder:
                load_skills(self.skills, plain_skills(Path(folder)))
            names = ("gateway", "fake-provider") if fake else ("gateway",)
            services.compose("up", "--detach", "--wait", "--no-build", *names)
            self.gateway = services.compose("ps", "--quiet", "gateway").strip()
            yield
        finally:
            # The key's holder first, then the agent's containers and the volumes.
            project.cleanup(project.local_docker)
            services.compose("down")

    def prepare(self) -> bool:
        """The workspace and the prompt of the next start. Says if there is a session to resume."""
        ids = (str(self.job), str(self.session))
        done = subprocess.run(  # noqa: S603 - fixed command, two ids
            [*project.LOCAL, "exec", "-i", self.gateway, "python", "-c", PREPARE, *ids],
            env=project.paths(),
            input=self.submission,
            capture_output=True,
            check=True,
            timeout=90,
        )
        return json.loads(done.stdout) is True

    def look(self) -> None:
        """Read what the gateway counted so far, and print a line of it once a minute."""
        self.log = watch.tried(project.local_docker, "logs", self.gateway)
        self.steps = steps(self.log, self.job)
        record, calls = self.record, watch.calls(self.steps)
        record["calls"], record["cost"] = calls, verdicts.cost(calls, False, self.task.model)
        record["tokens"] = sum(call["tokens"] for call in calls if whole(call))
        record["uncertain_calls"] = sum(c["cut"] or not c["answered"] for c in calls)
        self.refused = any(step.payload.get("denied") for step in self.steps)
        self.series.stopped |= self.refused
        self.series.over(record["cost"])
        record["cost"]["stopped"] = self.series.stopped
        if time.monotonic() >= self.progress_at:
            self.progress_at = time.monotonic() + settings.PROGRESS_SECONDS
            counts = f"start {len(record['starts'])} killed {len(record['kills'])}"
            dollars = f"reported_usd {self.series.reported + record['cost']['reported_usd']:.2f}"
            show(f"{self.task.name} {counts} calls {len(calls)} {dollars}")

    def files(self) -> tuple[int, bytes]:
        """The size of the built file, and the session file."""
        ids = (self.gateway, self.job, str(self.session))
        return watch.tried(watch.snapshot, *ids, self.task.built)

    def due(self) -> bool:
        """Whether to kill the present start now, by the rule of the delivery run."""
        kills, number = self.record["kills"], len(self.record["starts"])
        if len(kills) == self.task.kills + bool(self.task.stop_tool):
            return False
        if self.task.stop_tool:
            return any(s.payload.get("held") for s in self.steps)
        # All that the rule reads of a job.
        job = cast(Job, SimpleNamespace(status=JobStatus.RUNNING, lease_epoch=number))
        rest = (self.task.answers, range(1, number))  # Every start before this one has ended.
        if not watch.can_kill(job, self.steps, 1, b"-", *rest):
            return False  # The files are read only while a call is in flight.
        files = self.files()
        self.look()  # That took a moment.
        self.aim = self.steps[-1].seq
        return watch.can_kill(job, self.steps, *files, *rest) and self.after_writing()

    def after_writing(self) -> bool:
        """Whether the call aimed at began after the built file was last written.

        Here the agent runs a tool as soon as that part of an answer has come. The worker passes
        an answer on once it is whole, so there no call in flight has written anything yet."""
        ids = ("exec", self.gateway, "python", "-c", WRITTEN, str(self.job), self.task.built)
        written = float(watch.tried(project.local_docker, *ids))
        return any(s.seq == self.aim and written < s.created_at.timestamp() for s in self.steps)

    def killed(self, exit_code: int) -> Kill:
        self.look()
        built, session = self.files()
        number = len(self.record["starts"])
        calls = [call for call in self.record["calls"] if call["epoch"] == number]
        # Another call may have begun since. Only the one that was aimed at counts.
        ends = {
            s.payload["request"]: s.payload for s in self.steps if s.kind == StepKind.MODEL_RESPONSE
        }
        url = f"{GITEA_URL}/{self.repository.repository}.git"
        return Kill(
            start=number,
            exit_code=exit_code,
            answers=sum(map(whole, calls)),
            in_flight=self.aim > 0 and ends.get(self.aim, {"gone": True}).get("gone", False),
            after_writing=self.after_writing(),
            built_bytes=built,
            session_bytes=len(session),
            forge_calls=sum(s.kind == StepKind.TOOL_INTENT for s in self.steps),
            branches=len(forge.git(REPO_ROOT, "ls-remote", "--heads", url).splitlines()),
            push_seen=bool(watch.PUSHED.search(session.decode(errors="replace"))),
        )

    async def run(self, docker: Docker) -> None:
        """The restart script."""
        spec, starts = json.loads(self.submission), self.record["starts"]
        networks = (await docker.inspect(self.gateway))["NetworkSettings"]["Networks"]
        address = IPv4Address(networks[NETWORK]["IPAddress"])
        runner = agent.ClaudeCode(
            docker,
            ClaudeCodeConfig(IMAGE, skills_volume=self.skills, skills_root=Path("/skills")),
            volume=self.volume,
            user="10001:10001",
            # Only `container_config` is used, which needs neither a guard nor the proxy.
            path=agent.ModelPath("none", NETWORK, address, PORT, FIXED_DENY),
            proxy=cast(ModelProxy, None),
        )
        until = time.monotonic() + settings.WAIT_SECONDS[self.series.provider]
        while not self.record["ended"]:
            if self.series.over(self.record["cost"]):
                self.record["ended"] = "series"
                self.record["cost"]["stopped"] = self.series.stopped
                return
            number, resume, model = len(starts) + 1, self.prepare(), spec["model"]
            left, skills = max(1, until - time.monotonic()), spec["skills"]
            line = agent.command(left, model, self.session, resume=resume, skills=skills)
            env = agent_env(f"start-{number}", address, PORT, model)
            body = runner.container_config(
                self.job, number, line, guard="none", env=env, skills=skills
            )
            body["HostConfig"]["NetworkMode"] = NETWORK
            body["HostConfig"]["LogConfig"] = {"Type": "json-file", "Config": {}}
            name = agent.container_name(self.job, number)
            await docker.create(name, body)
            try:
                await docker.start(name)
                starts.append(Start(resume=resume, exit_code=None, started_at="", finished_at=""))
                await self.follow(docker, name, until)
            except Exception:
                # Nobody watches the cost any more. A later twin starts only if this agent
                # surely ended and all its calls are counted.
                self.series.uncounted = True
                with suppress(Exception):
                    await docker.kill(name, "KILL")
                async with asyncio.timeout(60):
                    await docker.wait(name)
                self.look()
                self.series.uncounted = False
                raise

    async def follow(self, docker: Docker, name: str, until: float) -> None:
        """One start, to its end or its kill."""
        record, due, stop = self.record, False, ""
        while (state := (await docker.inspect(name))["State"])["Running"]:
            self.look()
            if self.series.over(record["cost"]):
                stop = "series"
            elif time.monotonic() >= until:
                stop = "wait"
            else:
                due = self.due()
            if due or stop:
                await docker.kill(name, "KILL")
                await docker.wait(name)
            else:
                await asyncio.sleep(settings.POLL_SECONDS)
        code: int = state["ExitCode"]
        starts, ends = record["starts"], (state["StartedAt"], state["FinishedAt"])
        starts[-1]["exit_code"] = code
        starts[-1]["started_at"], starts[-1]["finished_at"] = ends
        if due:
            record["kills"].append(self.killed(code))
        self.look()
        if self.refused:  # Maybe after the look before.
            stop = "series"
        first, last = map(datetime.fromisoformat, (starts[0]["started_at"], ends[1]))
        record["seconds"] = (last - first).total_seconds()
        # The script's one rule: a container that was killed is started again.
        record["ended"] = stop or ("" if code == 137 else "itself")

    def read(self, work: Path) -> None:
        """The raw files, the last answer, and what the repository holds."""
        record, raw, printed = self.record, work / "raw", ""
        (raw / "gateway.jsonl").write_text(self.log)
        (raw / "session.jsonl").write_bytes(self.files()[1])
        for number in range(1, len(record["starts"]) + 1):
            printed = project.local_docker("logs", agent.container_name(self.job, number))
            (raw / f"start-{number}.jsonl").write_text(printed)
        said = agent.Transcript()
        said._stdout(printed.encode())
        said.close()
        code = record["starts"][-1]["exit_code"] if record["starts"] else None
        record["finished"] = code is not None and agent.failure(code, False, said) is None
        record["operations"] = watch.operations(self.steps)
        ids = [operation["operation_id"] for operation in record["operations"]]
        sample = json.loads(self.submission)["files"][self.task.given].encode()
        found, delivery = watch.tried(forge.read, self.repository, self.task, ids, sample, work)
        mirror, main, head = work / "mirror.git", found["main_sha"], found["pull_head_sha"]
        if not delivery and head:
            # With more than one new branch, the pull request says which one is delivered.
            listed = ("for-each-ref", f"--points-at={head}", "--format=%(refname:short)")
            branch = forge.git(mirror, *listed, "refs/heads").decode().split()[0]
            of = (work, self.repository, self.task, main, branch, head)
            delivery = forge._delivery(*of, sample)
        record["forge"] = found
        if delivery:
            record["delivery"] = delivery
        added = forge.git(mirror, "rev-list", "--count", "--branches", f"^{found['base_sha']}")
        record["commits"] = int(added)
        answer = cut(str((said.result or {}).get("result", "")))
        record["names_pull_request"] = watch.names_pull(answer, found["pull_number"])
