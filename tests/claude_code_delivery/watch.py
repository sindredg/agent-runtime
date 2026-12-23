"""Submit once and keep watching until the job ends, even if a look fails."""

import asyncio
import base64
import hashlib
import json
import posixpath
import re
import subprocess
import time
from asyncio import to_thread
from collections.abc import Callable, Collection, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from itertools import groupby, pairwise, takewhile
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx2

import claude_code_project as project
from claude_code_keyed.verdicts import REFUSALS, show
from claude_code_workers import SKILLS, Workers, docker_cli, read
from forge_tools.snapshot import SKIPPED
from integration.test_api import Api, serving
from runtime.api.models import JobSubmission, JobView
from runtime.sandbox.runner import JOB_LABEL, LABEL
from runtime.store.jobs import Job
from runtime.store.status import FINAL_STATUSES, JobStatus
from runtime.store.steps import Step, StepKind
from skill_hash import skill_hash
from time_limit import at_most, rest, within

from . import forge, probe, settings, verdicts
from . import record as r

# Open each directory in turn. Nothing the job wrote may redirect a read in the worker.
FILES = """
import base64, json, os, stat, sys

LIMIT = 32 * 1024 * 1024

def read(parts, contents):
    directory = os.open("/workspaces", os.O_DIRECTORY)
    try:
        for part in parts[:-1]:
            child = os.open(part, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            os.close(directory)
            directory = child
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                return ""
            if not contents:
                return info.st_size
            # An open file outlives the workspace: its last lines can be read once the job is over.
            if waits:
                sys.stdin.read()
            # The job can write on while this reads. Over the limit the last copy stays.
            with open(fd, "rb", closefd=False) as source:
                data = source.read(LIMIT + 1)
            return "" if len(data) > LIMIT else base64.b64encode(data).decode("ascii")
        finally:
            os.close(fd)
    except (FileNotFoundError, NotADirectoryError):
        return ""
    finally:
        os.close(directory)

job, session, built, *waits = sys.argv[1:]
print(json.dumps([read([job, built], False) or 0,
    read([job, ".home", ".claude", "projects", "-workspace", session + ".jsonl"], True)]))
"""

# The shell keeps its folder from one command to the next. A test in another folder says nothing
# about the workspace's files: without the `cd`, the shell has to stand in the workspace.
TEST = re.compile(r"(cd /workspace/?\s*(?:&&|\n)\s*)?perl (?:\./)?test\.pl(?: 2>&1)?")
# What `push` answers, on its run and from the log, and only after a real push. An error flag
# on the same result is of another part of the command. A refused push names no number. No `\b`
# in front: the result is searched as JSON, where a line before it ends in a written `\n`.
PUSHED = re.compile(r"pushed \d+ files to\b")
# The CLI's words for a command that ran past its limit. It reports no error then.
MOVED = re.compile(r"did not complete within its \S+ timeout and was moved to the background")
TOOLS = ("Skill", "Write", "Edit", "Bash", "Read", "Glob", "Grep", "TodoWrite")
LONG_AGO = datetime.min.replace(tzinfo=UTC)
STOPS = ("end_turn", "tool_use", "max_tokens", "stop_sequence", "pause_turn", "refusal")


@contextmanager
def attempt(record: r.Record, label: str) -> Iterator[None]:
    try:
        yield
    except Exception as error:
        record["errors"].append((label, type(error).__name__))


def tried[**P, T](ask: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
    """The answer to a read that may fail for a moment. The last try's error is raised."""
    with within(settings.TRY_WITHIN_SECONDS):
        for _ in range(settings.TRIES - 1):
            try:
                return ask(*args, **kwargs)
            except Exception:
                if rest() <= settings.TRY_PAUSE_SECONDS:
                    raise
                time.sleep(settings.TRY_PAUSE_SECONDS)
                if rest() <= 0:  # The pause can take longer on a busy host.
                    raise
        return ask(*args, **kwargs)


def session_blocks(sessions: dict[str, bytes]) -> Iterator[tuple[str, dict[str, Any]]]:
    """Each block, with the folder the shell stands in when its line is written."""
    for data in sessions.values():
        for line in data.splitlines():
            try:
                entry = json.loads(line)
            except ValueError:
                continue  # The last write may still be in progress.
            if entry.get("type") not in ("assistant", "user"):
                continue
            blocks = entry["message"]["content"]
            if isinstance(blocks, list):
                yield from ((entry.get("cwd", ""), block) for block in blocks)


def script(path: str, folder: str) -> bool:
    """A `.pl` file of the workspace that a push sends. The path is read as the CLI reads it."""
    path = re.sub("^~/", "/workspace/.home/", path.strip())
    # `normpath` keeps two slashes in front.
    whole = "/" + posixpath.normpath(posixpath.join(folder, path)).lstrip("/")
    return (
        whole.startswith("/workspace/")
        and whole.endswith(".pl")
        and whole.split("/")[2] not in SKIPPED
    )


def activity(sessions: dict[str, bytes]) -> tuple[r.Tests, list[str]]:
    """The tests that ran and the skills that opened, by the job's own session files."""
    skills: dict[str, str] = {}
    opened: set[str] = set()
    runs: set[str] = set()
    plain: set[str] = set()  # runs without a `cd`: the line of the result names their folder
    passed: dict[str, int] = {}
    edits: dict[str, str] = {}  # the paths of Write and Edit calls without a result so far
    # The calls of one message can all be written before the first result. So a change, a test
    # and the push are each dated by their result.
    changes: dict[str, int] = {}
    push = None
    for index, (folder, block) in enumerate(session_blocks(sessions)):
        if block.get("type") == "tool_result":
            # Most tools set the flag on an error only. Bash always sets it.
            call, error = block["tool_use_id"], block.get("is_error")
            text = json.dumps(block.get("content"))
            if call in plain and folder != "/workspace":
                runs.discard(call)  # It tested the files of another folder.
            if call in runs and error is False and not MOVED.search(text):
                passed[call] = index
            elif call in runs:
                changes[call] = index  # Only a later pass makes up for it.
            elif call in edits:
                changes.pop(call, None)
                # An earlier call of the message can have moved the shell to this folder.
                if script(edits.pop(call), folder) and error is not True:
                    changes[call] = index
            elif call in skills and error is not True:
                opened.add(skills[call])
            if push is None and PUSHED.search(text):
                push = index
        if block.get("type") != "tool_use":
            continue
        name, args, call = block["name"], block["input"], block["id"]
        if name == "Skill" and args.get("skill") in ("app-builder", "runtime-tools"):
            skills[call] = args["skill"]
        if name in ("Write", "Edit"):
            edits[call] = args.get("file_path", "")
            if script(edits[call], folder):
                changes[call] = index  # It counts without a result too.
        # A command in the background answers at once, whatever its end.
        if (
            name == "Bash"
            and (test := TEST.fullmatch(args.get("command", "").strip()))
            and not args.get("run_in_background")
        ):
            runs.add(call)
            if not test[1]:
                plain.add(call)
    # A test that did not pass counts as a change. What changed after the push was not delivered.
    last_change = max((i for i in changes.values() if push is None or i < push), default=-1)
    after = [end for end in passed.values() if last_change < end]
    return r.Tests(
        runs=len(runs),
        passed=len(passed),
        passed_after_last_change=bool(after),
        passed_before_push=push is not None and any(end < push for end in after),
    ), sorted(opened)


def names_pull(answer: str, number: int | None) -> bool:
    """Whether the answer names the pull request by its number, in one line, as the job asks."""
    # Possessive: there is one way only to match a long run of `*` or `_`.
    marks = r"[*_]*+(?: number| no\.)?+[:*_]*+[^\S\n]*+[*_`\[(#]*+"
    name = rf"\b(?:pull request|PR){marks}{number}\b"
    return number is not None and re.search(name, answer, re.IGNORECASE) is not None


def calls(steps: list[Step]) -> list[r.Call]:
    answers = {s.payload["request"]: s.payload for s in steps if s.kind == StepKind.MODEL_RESPONSE}
    found = []
    for step in steps:
        if step.kind != StepKind.MODEL_REQUEST:
            continue
        request = step.payload
        answer = answers.get(step.seq, {})
        stop, error = answer.get("stop_reason"), answer.get("error_type")
        usage = answer.get("usage") or {}
        found.append(
            r.Call(
                seq=step.seq,
                epoch=step.lease_epoch,
                number=request["request"],
                input_bound=request["input_bound"],
                max_tokens=request["max_tokens"],
                max_tokens_asked=request["max_tokens_asked"],
                reserved=request["reserved"],
                tokens_used=request["tokens_used"],
                answered=bool(answer),
                status=answer.get("status"),
                stop_reason=stop if stop in STOPS else None,
                error_type=error if error in (*REFUSALS, "not_sent") else None,
                tokens=answer.get("tokens", 0),
                cut=answer.get("cut", False),
                withheld=answer.get("withheld", False),
                usage={
                    k: v
                    for k, v in usage.items()
                    if (k in settings.USD_PER_MILLION[settings.MODEL] or k == "iterations")
                    and type(v) is int
                },
                tools=[
                    b["name"] if b.get("name") in TOOLS else "other"
                    for b in answer.get("content", [])
                    if b.get("type") == "tool_use"
                ],
            )
        )
    return found


def operations(steps: list[Step]) -> list[r.Operation]:
    """One for each operation id. The same call after an error has the same id."""
    found: dict[str, r.Operation] = {}
    for step in steps:
        if step.kind != StepKind.TOOL_INTENT or step.payload["operation_id"] in found:
            continue
        operation = step.payload["operation_id"]
        results = [
            s.payload
            for s in steps
            if s.kind == StepKind.TOOL_RESULT and s.payload["operation_id"] == operation
        ]
        name = step.payload["name"]
        found[operation] = r.Operation(
            seq=step.seq,
            epoch=step.lease_epoch,
            operation_id=operation,
            name=name if name in ("push", "open_pull_request") else "other",
            results=len(results),
            ok=sum(each["is_error"] is False for each in results) == 1,
        )
    return list(found.values())


def thinking(requests: list[dict[str, Any]], session: str) -> list[r.Thinking]:
    """What the fake provider's log says of the thinking that a resumed session sends back.

    The fake refuses a block when what came before it has changed, as the API does. It
    cannot tell that a block was left out: the two requests around a takeover show that.
    """

    def blocks(request: dict[str, Any]) -> list[str]:
        return [
            block["signature"]
            for message in request["body"]["messages"]
            if isinstance(message["content"], list)
            for block in message["content"]
            if block["type"] == "thinking"
        ]

    sent = [q for q in requests if q["session_id"] == session]
    # One group for each worker: none gets the job a second time.
    workers = [list(each) for _, each in groupby(sent, key=lambda q: q["client"])]
    found = []
    for lost, following in pairwise(workers):
        before, after = blocks(lost[-1]), blocks(following[0])
        same = takewhile(lambda pair: pair[0] == pair[1], zip(before, after, strict=False))
        found.append(
            r.Thinking(
                before=len(before),
                kept=len(list(same)),
                refused=sum(q.get("status") == 400 for q in (*lost, *following)),
            )
        )
    return found


def can_kill(
    job: Job,
    steps: list[Step],
    report: int,
    session: bytes,
    answers: int,
    killed: Collection[int] = (),
) -> bool:
    """Progress on disk, a call in flight, enough answers in the present claim, and
    every call so far made by it or by a claim that was killed before."""
    epoch = job.lease_epoch
    asked = {s.lease_epoch for s in steps if s.kind == StepKind.MODEL_REQUEST}
    answered = sum(
        s.kind == StepKind.MODEL_RESPONSE
        and s.lease_epoch == epoch
        and s.payload.get("status") == 200
        and not (s.payload.get("cut") or s.payload.get("withheld"))
        for s in steps
    )
    return bool(
        job.status == JobStatus.RUNNING
        and epoch not in killed
        and asked <= {epoch, *killed}
        and answered >= answers
        and report
        and session
        and steps
        and steps[-1].kind == StepKind.MODEL_REQUEST
        and steps[-1].lease_epoch == epoch
        and not any(
            s.kind == StepKind.TOOL_INTENT
            or (s.kind == StepKind.MODEL_RESPONSE and s.payload["request"] == steps[-1].seq)
            for s in steps
        )
    )


def snapshot(worker: str, job: UUID, session: str, built: str) -> tuple[int, bytes]:
    """The size of the built file and the session file's bytes, each empty if it is not there."""
    report, data = json.loads(
        docker_cli("exec", worker, "python", "-c", FILES, str(job), str(UUID(session)), built)
    )
    return report, base64.b64decode(data)


def hold(worker: str, job: UUID, session: str, built: str) -> subprocess.Popen[str]:
    """A reader that keeps the session file open, and reads it once its input ends."""
    command = ["exec", "--interactive", worker, "python", "-c", FILES]
    return subprocess.Popen(  # noqa: S603 - fixed command, a name from compose and two ids
        [*project.LOCAL, *command, str(job), str(UUID(session)), built, "waits"],
        env=project.paths(),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )


def held_bytes(reader: subprocess.Popen[str]) -> bytes:
    """What the session file holds now, also when the workspace is gone."""
    answer, _ = reader.communicate(timeout=at_most(settings.READ_SECONDS))
    return base64.b64decode(json.loads(answer)[1])


def steps_file(steps: list[Step]) -> bytes:
    return json.dumps([asdict(s) for s in steps], default=str).encode()


def session_files(sessions: dict[str, bytes]) -> dict[str, bytes]:
    """The session files, by the names they are sealed under."""
    return {f"session-{index}.jsonl": data for index, data in enumerate(sessions.values())}


def containers_left(job: UUID) -> int:
    return len(
        docker_cli(
            "ps",
            "--all",
            "--quiet",
            "--filter",
            f"label={LABEL}=1",
            "--filter",
            f"label={JOB_LABEL}={job}",
        ).split()
    )


def ended_at(worker: str) -> datetime:
    """When Docker saw it end. One that still runs ended in the year 1."""
    return datetime.fromisoformat(
        docker_cli("inspect", "--format", "{{.State.FinishedAt}}", worker).strip()
    )


def exit_code(workers: Workers, hostname: str) -> int | None:
    """What the worker with this hostname ended with."""
    for name in workers.names(include_exited=True):
        if workers.hostname(name) == hostname:
            return int(docker_cli("inspect", "--format", "{{.State.ExitCode}}", name))
    return None


def same_limits(job: Job, first: JobView) -> bool:
    return job.token_budget == first.token_budget and job.deadline == first.deadline


def as_sent(job: JobView, sent: JobSubmission, before: datetime, after: datetime) -> bool:
    # The API runs in this process, so one clock set the deadline and both bounds.
    submitted = job.deadline - timedelta(seconds=sent.timeout_seconds or 0)
    return (
        job.kind == sent.kind
        and job.spec
        == sent.model_dump(
            mode="json", exclude={"kind", "token_budget", "timeout_seconds"}, exclude_none=True
        )
        and job.token_budget == sent.token_budget
        and before <= submitted <= after
    )


@dataclass
class Run:
    workers: Workers
    provider: str
    task: settings.Task
    repository: forge.Forge | None = None
    began: float = field(default_factory=time.monotonic)  # the fixture, before its set-up
    record: r.Record = field(init=False)
    steps: list[Step] = field(default_factory=list, repr=False)
    sessions: dict[str, bytes] = field(default_factory=dict, repr=False)
    refusals: list[str] = field(default_factory=list, repr=False)
    logs: list[dict[str, Any]] = field(default_factory=list, repr=False)  # the workers' own
    owners: dict[int, str] = field(default_factory=dict)
    # The worker that holds the job, the one that reads its files, and for which claim.
    # Fixed while a kill is not confirmed, and once the task's last one was sent.
    holder: str = ""
    reader: str = ""
    epoch: int = 0
    # The lease's end by the last read before the kill. Later heartbeats only extend it.
    lease_until: datetime = LONG_AGO
    # The process that keeps the session file open, and the start of its container.
    held: subprocess.Popen[str] | None = field(default=None, repr=False)
    held_start: Step | None = field(default=None, repr=False)
    posted: JobView | None = field(default=None, repr=False)
    stopped: bool = False
    overspent: bool = False  # a cost stop was reached while the job ran
    progress_at: float = 0

    def __post_init__(self) -> None:
        self.record = r.Record(
            format=2,
            kills=[],
            errors=[],
            failed_looks={},
            run=r.Run(
                provider=self.provider,
                task=self.task.name,
                commit="",
                model=self.task.model,
                image="",
                workers=self.task.workers,
                started_at=datetime.now(UTC).isoformat(),
            ),
        )

    @property
    def killed(self) -> list[int]:
        """The claims whose worker was killed and no longer runs."""
        return [kill["epoch"] for kill in self.record["kills"] if kill["count"]]

    @property
    def pending(self) -> bool:
        """A kill was sent and is not confirmed."""
        return len(self.killed) < len(self.record["kills"])

    def secrets(self) -> list[str]:
        """What no file may hold that leaves the run."""
        token = [self.repository.token] if self.repository else []
        return [self.workers.env["CLAUDE_API_KEY"], *token]

    @contextmanager
    def look(self) -> Iterator[None]:
        """Count an error and go on: a failed look never ends the watch or fails the run."""
        try:
            yield
        except Exception as error:
            failed = self.record["failed_looks"]
            failed[type(error).__name__] = failed.get(type(error).__name__, 0) + 1

    async def read(self, api: Api, job: UUID) -> tuple[Job, list[Step]]:
        async with asyncio.timeout(settings.READ_SECONDS):
            return await read(api.engine, job)

    def progress(self, job: Job) -> None:
        """A line of counts: the log outlives a step that is cut."""
        self.progress_at = time.monotonic() + settings.PROGRESS_SECONDS
        with self.look():
            count, cost = len(self.record["calls"]), self.record["cost"]
            show(
                f"epoch {job.lease_epoch} calls {count} tokens {job.tokens_used}"
                f" reported_usd {cost['reported_usd']:.2f}"
                f" uncertain_usd {cost['uncertain_usd']:.2f}"
                f" killed {len(self.killed)} job {job.status.value}"
            )

    async def copy(self, job: UUID) -> tuple[int, bytes]:
        """The size of the built file, and the newest session file. Its last copy stays if empty."""
        start = next(s for s in reversed(self.steps) if s.kind == StepKind.CONTAINER_STARTED)
        session = start.payload["session_id"]
        report, data = await to_thread(snapshot, self.reader, job, session, self.task.built)
        if data:
            self.sessions[session] = data
            with self.look():
                if self.held_start != start or not self.held or self.held.poll() is not None:
                    self.release()
                    self.held = hold(self.reader, job, session, self.task.built)
                    self.held_start = start
        return report, data

    async def last_copy(self) -> None:
        """The session file as the job left it. An empty or older one replaces nothing."""
        if self.held and self.held_start:
            session = self.held_start.payload["session_id"]
            data = await to_thread(held_bytes, self.held)
            if len(data) > len(self.sessions[session]):
                self.sessions[session] = data

    def release(self) -> None:
        held, self.held = self.held, None
        if held:
            with held:  # Closes its pipes and waits for it.
                held.kill()

    async def confirm(self) -> None:
        """The kill counts once its worker no longer runs, whatever the kill itself answered."""
        if self.holder not in await to_thread(self.workers.names):
            kill, ended = self.record["kills"][-1], await to_thread(ended_at, self.holder)
            kill["lease_left"] = (self.lease_until - ended).total_seconds()
            kill["count"] = 1
            self.progress_at = 0

    def after_kill(self, job: Job, first: JobView) -> None:
        """Fill what only a read after the kill can say."""
        kill = next(
            (k for k in self.record["kills"] if k["count"] and "limits_kept" not in k), None
        )
        if not kill:
            return
        kill["in_flight"] = not any(
            s.kind == StepKind.MODEL_RESPONSE and s.payload["request"] == kill["request_seq"]
            for s in self.steps
        )
        kill["intents"] = sum(
            s.kind == StepKind.TOOL_INTENT and s.lease_epoch == kill["epoch"] for s in self.steps
        )
        kill["limits_kept"] = same_limits(job, first)

    async def observe(self, api: Api, job: Job) -> None:
        if job.lease_owner:
            owner = self.owners.setdefault(job.lease_epoch, job.lease_owner)
            changed = ("owner", "Changed")  # within one claim, which a lease rules out
            if owner != job.lease_owner and changed not in self.record["errors"]:
                self.record["errors"].append(changed)
        started = any(s.kind == StepKind.CONTAINER_STARTED for s in self.steps)
        if not started or not job.lease_owner or job.status != JobStatus.RUNNING:
            return
        kills = self.record["kills"]
        if self.pending:
            await self.confirm()
        fixed = self.pending or 0 < self.task.kills == len(kills)
        if not fixed and self.epoch != job.lease_epoch:
            names = await to_thread(self.workers.names)
            self.holder = await to_thread(self.workers.holding, job.lease_owner)
            # The last worker still reads, but is never killed.
            self.reader = next((name for name in names if name != self.holder), self.holder)
            self.epoch = job.lease_epoch
        report, data = await self.copy(job.id)
        killed, answers = self.killed, self.task.answers
        if (
            len(killed) == self.task.kills
            or self.holder == self.reader
            or not can_kill(job, self.steps, report, data, answers, killed)
        ):
            return
        current, steps = await self.read(api, job.id)
        if (
            not current.lease_expires_at
            or current.lease_owner != job.lease_owner
            or not can_kill(current, steps, report, data, answers, killed)
        ):
            return
        request = steps[-1].seq
        answered = max(
            (
                s.seq
                for s in steps
                if s.kind == StepKind.MODEL_RESPONSE
                and s.payload.get("status") == 200
                and not s.payload.get("withheld")
                and any(b.get("type") == "tool_use" for b in s.payload.get("content", []))
            ),
            default=0,
        )
        self.lease_until = current.lease_expires_at
        # Written first: a kill whose answer is lost may still have worked. One that is sent
        # again replaces its entry.
        kills[len(killed) :] = [
            r.Kill(
                count=0,
                epoch=current.lease_epoch,
                answered_seq=answered,
                request_seq=request,
                report_bytes=report,
                session_bytes=len(data),
            )
        ]
        with self.look():
            await to_thread(self.workers.kill_one, self.holder)
        await self.confirm()

    async def watch(self, api: Api, first: JobView, until: float) -> None:
        limits_kept = True
        while time.monotonic() < until:
            with self.look():
                job, self.steps = await self.read(api, first.id)
                limits_kept &= same_limits(job, first)
                over = job.status in FINAL_STATUSES
                # Nobody else cancels it: a cancel whose answer was lost shows here only.
                self.stopped |= job.status == JobStatus.CANCELLED
                if over:
                    # The job can end between two looks, and its last lines can hold the push.
                    # Its worker has removed the workspace: only an open file still has them.
                    with self.look(), within(settings.READ_SECONDS):
                        await self.last_copy()
                if over and self.pending:
                    with self.look(), within(settings.READ_SECONDS):
                        await self.confirm()
                with self.look():
                    self.after_kill(job, first)
                with self.look():
                    self.record["calls"] = calls(self.steps)
                    cost = verdicts.cost(self.record["calls"], self.stopped, self.task.model)
                    self.record["cost"] = cost
                    reported, uncertain = cost["reported_usd"], cost["uncertain_usd"]
                    spent = (
                        reported >= settings.COST_STOP_USD
                        or reported + uncertain >= settings.COST_STOP_TOTAL_USD
                    )
                    self.overspent |= spent and not over
                    if spent and not (over or self.stopped):
                        async with asyncio.timeout(settings.READ_SECONDS):
                            (await api.client.post(f"/jobs/{job.id}/cancel")).raise_for_status()
                        # Also in the record: every later look can fail.
                        self.stopped = cost["stopped"] = True
                if over:
                    if self.overspent and job.status != JobStatus.CANCELLED:
                        self.record["errors"].append(("cost", "NotCancelled"))
                    ended = next(
                        (
                            s.payload
                            for s in reversed(self.steps)
                            if s.kind == StepKind.CONTAINER_ENDED
                        ),
                        {},
                    )
                    # A look can come late. The last step's time does not depend on it.
                    ended_at = self.steps[-1].created_at if self.steps else datetime.now(UTC)
                    end = r.End(
                        status=job.status.value,
                        takeovers=job.takeovers,
                        before_deadline=ended_at < first.deadline,
                        limits_kept=limits_kept,
                        tokens_used=job.tokens_used,
                        token_budget=job.token_budget,
                        exit_code=ended.get("exit_code"),
                        is_error=ended.get("is_error"),
                        oom_killed=ended.get("oom_killed"),
                        seconds=(ended_at - first.created_at).total_seconds(),
                        containers_left=-1,
                    )
                    self.record["end"] = end
                    # Reading Gitea can take minutes. A step cut there still leaves the job's end.
                    self.progress(job)
                    await asyncio.sleep(settings.GONE_SECONDS)
                    with attempt(self.record, "containers"):
                        end["containers_left"] = await to_thread(tried, containers_left, job.id)
                    return
                if time.monotonic() >= self.progress_at:
                    self.progress(job)
                if not self.stopped:
                    with within(settings.READ_SECONDS):
                        await self.observe(api, job)
            # Fast again once the forge has answered: the job's end is near.
            delivers = any(s.kind == StepKind.TOOL_RESULT for s in self.steps)
            slow = len(self.killed) == self.task.kills and not delivers
            await asyncio.sleep(settings.SLOW_POLL_SECONDS if slow else settings.POLL_SECONDS)
        raise TimeoutError

    async def find(
        self, api: Api, sent: JobSubmission, before: datetime, until: float, *, last: bool = False
    ) -> bool:
        submission = self.record["submission"]
        retry = min(until, time.monotonic() + 60)
        while True:
            with self.look():
                rows = (await api.client.get("/jobs")).raise_for_status().json()["jobs"]
                submission["jobs"] = len(rows)
                if not rows and (last or time.monotonic() >= retry):
                    return False
                if len(rows) > 1:
                    return True  # No unique row to adopt. The submission check fails.
                if rows:
                    response = (await api.client.get(f"/jobs/{rows[0]['id']}")).raise_for_status()
                    first = JobView.model_validate(response.json())
                    show("submissions 1")
                    submission["job_id"] = str(first.id)
                    submission["created_at"] = first.created_at.isoformat()
                    submission["deadline"] = first.deadline.isoformat()
                    with attempt(self.record, "compare"):
                        submission["as_sent"] = as_sent(first, sent, before, datetime.now(UTC))
                        if self.posted:
                            submission["as_sent"] &= (
                                self.posted.id == first.id
                                and self.posted.deadline == first.deadline
                                and self.posted.token_budget == first.token_budget
                            )
                    break
            if time.monotonic() >= until:
                raise TimeoutError
            await asyncio.sleep(settings.POLL_SECONDS)

        # Also a job that is not as sent: to leave now would end what may be paid for.
        try:
            await self.watch(api, first, until)
        finally:
            self.release()
        return True

    async def submit(self, data: bytes) -> None:
        sent = JobSubmission.model_validate_json(data)
        submission = r.Submission(
            posts=0,
            status=None,
            jobs=0,
            job_id=None,
            as_sent=False,
            created_at=None,
            deadline=None,
            job_file_sha256=hashlib.sha256(data).hexdigest(),
            sample_sha256=hashlib.sha256(sent.files[self.task.given].encode()).hexdigest(),
        )
        self.record["submission"] = submission
        async with serving(self.workers.database_url) as api:
            before = datetime.now(UTC)
            until = time.monotonic() + settings.WAIT_SECONDS[self.provider]
            # As the log's last word on it, this says: one submission, state unknown.
            show("submitting")
            submission["posts"] = 1
            try:
                response = await api.client.post(
                    "/jobs", content=data, headers={"Content-Type": "application/json"}
                )
                submission["status"] = response.status_code
                if response.status_code == 201:
                    with attempt(self.record, "post answer"):
                        self.posted = JobView.model_validate(response.json())
            except httpx2.HTTPError:
                pass  # The transaction may have committed. Never send the request again.
            if await self.find(api, sent, before, until):
                return
        # No insert can still be in flight. Read once more on the same database.
        async with serving(self.workers.database_url) as api:
            if not await self.find(api, sent, before, until, last=True):
                show("submissions 0")

    def finish(self, work: Path) -> None:
        """The last reads, the least needed ones last: they share what is left of one limit."""
        record = self.record
        with attempt(record, "steps"):
            record["starts"] = [
                r.Start(
                    seq=s.seq,
                    epoch=s.lease_epoch,
                    owner=self.owners.get(s.lease_epoch, "").rsplit("-", 1)[0],
                    session=s.payload["session_id"],
                    resume=s.payload["resume"],
                    skills=s.payload["skills"],
                )
                for s in self.steps
                if s.kind == StepKind.CONTAINER_STARTED
            ]
            record["operations"] = operations(self.steps)
        if self.provider == "fake":
            with attempt(record, "thinking"):
                session = record["starts"][-1]["session"]
                record["thinking"] = thinking(self.workers.requests(), session)
        with attempt(record, "sessions"):
            record["tests"], used = activity(self.sessions)
            record["skills"] = r.Skills(
                repository={
                    name: skill_hash(SKILLS / name) for name in ("app-builder", "runtime-tools")
                },
                used=used,
            )
        if self.repository:
            with attempt(record, "forge"):
                ids = [op["operation_id"] for op in record.get("operations", [])]
                record["forge"], delivery = tried(
                    forge.read, self.repository, self.task, ids, sample(self.task), work
                )
                if delivery:
                    record["delivery"] = delivery
        with attempt(record, "answer"):
            answer = next(
                (
                    s.payload.get("result") or ""
                    for s in reversed(self.steps)
                    if s.kind == StepKind.CONTAINER_ENDED
                ),
                "",
            )
            found = record.get("forge")
            record["answer"] = r.Answer(
                characters=len(answer),
                names_pull_request=found is not None and names_pull(answer, found["pull_number"]),
            )
        with attempt(record, "holders"):
            record["key"]["holders_after"] = tried(probe.holders, self.workers)
        with attempt(record, "worker logs"):
            self.logs = tried(self.workers.log)
        with attempt(record, "owners"):
            self.name_owners()
        if self.task.stop_tool:
            with attempt(record, "stop"):
                record["stop"] = self.stop()

    def stop(self) -> r.Stop:
        """What claim 1 left at the stop point, and how its worker ended.

        A later claim runs a tool again only when it had no effect: a second intent."""
        asked = [
            s.payload["operation_id"]
            for s in self.steps
            if s.kind == StepKind.TOOL_INTENT and s.payload["name"] == self.task.stop_tool
        ]
        owner = next(s["owner"] for s in self.record["starts"] if s["epoch"] == 1)
        return r.Stop(
            intents=len(asked),
            results=sum(
                s.kind == StepKind.TOOL_RESULT
                and s.lease_epoch == 1
                and s.payload["operation_id"] in asked
                for s in self.steps
            ),
            exit_code=tried(exit_code, self.workers, owner),
        )

    def name_owners(self) -> None:
        """The owner of a claim that no look saw run, from the line its worker logged."""
        for start in self.record.get("starts", []):
            claim = ("job claimed", str(self.steps[0].job_id), start["epoch"])
            for line in self.logs:
                found = (line.get("message"), line.get("job_id"), line.get("lease_epoch"))
                if not start["owner"] and found == claim:
                    start["owner"] = tried(self.workers.hostname, line["logged_by"])


def sample(task: settings.Task) -> bytes:
    return str(json.loads(task.submission())["files"][task.given]).encode()
