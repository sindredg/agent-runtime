"""Submit once and keep watching until the job ends, even if a look fails."""

import asyncio
import base64
import hashlib
import json
import re
import time
from asyncio import to_thread
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx2

from claude_code_keyed.verdicts import REFUSALS, show
from claude_code_workers import SKILLS, Workers, docker_cli, read
from integration.test_api import Api, serving
from runtime.api.models import JobSubmission, JobView
from runtime.sandbox.runner import JOB_LABEL, LABEL
from runtime.store.jobs import Job
from runtime.store.status import FINAL_STATUSES, JobStatus
from runtime.store.steps import Step, StepKind
from skill_hash import skill_hash

from . import forge, probe, settings, verdicts
from . import record as r

# Open each directory in turn. Nothing the job wrote may redirect a read in the worker.
FILES = """
import base64, json, os, stat, sys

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
            with open(fd, "rb", closefd=False) as source:
                return base64.b64encode(source.read()).decode("ascii")
        finally:
            os.close(fd)
    except (FileNotFoundError, NotADirectoryError):
        return ""
    finally:
        os.close(directory)

job, session = sys.argv[1:]
print(json.dumps([read([job, "report.pl"], False) or 0,
    read([job, ".home", ".claude", "projects", "-workspace", session + ".jsonl"], True)]))
"""

TEST = re.compile(r"(?:cd [\w./-]+ && )?perl (?:\./)?test\.pl(?: 2>&1)?")
PUSH = re.compile(r"\bruntime-tool\.pl[ \t]+push\b")
TOOLS = ("Skill", "Write", "Edit", "Bash", "Read", "Glob", "Grep", "TodoWrite")
STOPS = ("end_turn", "tool_use", "max_tokens", "stop_sequence", "pause_turn", "refusal")


@contextmanager
def attempt(record: r.Record, label: str) -> Iterator[None]:
    try:
        yield
    except Exception as error:
        record["errors"].append((label, type(error).__name__))


def session_blocks(sessions: dict[str, bytes]) -> Iterator[dict[str, Any]]:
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
                yield from blocks


def activity(sessions: dict[str, bytes]) -> tuple[r.Tests, list[str]]:
    uses: set[str] = set()
    runs: dict[str, int] = {}
    passed: dict[str, int] = {}
    last_change = -1
    push = None
    for index, block in enumerate(session_blocks(sessions)):
        if block.get("type") == "tool_result":
            call = block["tool_use_id"]
            if call in runs and block.get("is_error") is False:
                passed[call] = index
        if block.get("type") != "tool_use":
            continue
        name, args = block["name"], block["input"]
        if name == "Skill" and args.get("skill") in ("app-builder", "runtime-tools"):
            uses.add(args["skill"])
        if name in ("Write", "Edit") and args.get("file_path", "").endswith(".pl"):
            last_change = index
        if name == "Bash":
            command = args.get("command", "").strip()
            # A command in the background answers at once, whatever its end.
            if TEST.fullmatch(command) and not args.get("run_in_background"):
                runs[block["id"]] = index
            if push is None and PUSH.search(command):
                push = index
    after = [end for call, end in passed.items() if last_change < runs[call] < end]
    return r.Tests(
        runs=len(runs),
        passed=len(passed),
        passed_after_last_change=bool(after),
        passed_before_push=push is not None and any(end < push for end in after),
    ), sorted(uses)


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
                error_type=error if error in REFUSALS else None,
                tokens=answer.get("tokens", 0),
                cut=answer.get("cut", False),
                withheld=answer.get("withheld", False),
                usage={
                    k: v
                    for k, v in usage.items()
                    if (k in settings.USD_PER_MILLION or k == "iterations") and type(v) is int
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
    found = []
    for step in steps:
        if step.kind != StepKind.TOOL_INTENT:
            continue
        operation = step.payload["operation_id"]
        results = [
            s.payload
            for s in steps
            if s.kind == StepKind.TOOL_RESULT and s.payload["operation_id"] == operation
        ]
        name = step.payload["name"]
        found.append(
            r.Operation(
                seq=step.seq,
                epoch=step.lease_epoch,
                operation_id=operation,
                name=name if name in ("push", "open_pull_request") else "other",
                results=len(results),
                ok=len(results) == 1 and results[0]["is_error"] is False,
            )
        )
    return found


def can_kill(job: Job, steps: list[Step], report: int, session: bytes) -> bool:
    return bool(
        job.status == JobStatus.RUNNING
        and job.lease_epoch == 1
        and report
        and session
        and steps
        and steps[-1].kind == StepKind.MODEL_REQUEST
        and not any(
            s.kind == StepKind.TOOL_INTENT
            or (s.kind == StepKind.MODEL_RESPONSE and s.payload["request"] == steps[-1].seq)
            for s in steps
        )
    )


def snapshot(worker: str, job: UUID, session: str) -> tuple[int, bytes]:
    """The size of `report.pl` and the session file's bytes, each empty if it is not there."""
    report, data = json.loads(
        docker_cli("exec", worker, "python", "-c", FILES, str(job), str(UUID(session)))
    )
    return report, base64.b64decode(data)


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
    repository: forge.Forge | None = None
    record: r.Record = field(init=False)
    steps: list[Step] = field(default_factory=list, repr=False)
    sessions: dict[str, bytes] = field(default_factory=dict, repr=False)
    refusals: list[str] = field(default_factory=list, repr=False)
    owners: dict[int, str] = field(default_factory=dict)
    reader: str | None = None
    holder: str | None = None
    posted: JobView | None = field(default=None, repr=False)
    killed: bool = False
    stopped: bool = False

    def __post_init__(self) -> None:
        self.record = r.Record(
            format=1,
            errors=[],
            failed_looks={},
            run=r.Run(
                provider=self.provider,
                commit="",
                model=settings.MODEL,
                image="",
                workers=settings.WORKERS,
                started_at=datetime.now(UTC).isoformat(),
            ),
        )

    @contextmanager
    def look(self) -> Iterator[None]:
        """Count an error and go on: a failed look never ends the watch or fails the run."""
        try:
            yield
        except Exception as error:
            failed = self.record["failed_looks"]
            failed[type(error).__name__] = failed.get(type(error).__name__, 0) + 1

    async def observe(self, api: Api, first: JobView, job: Job) -> None:
        if job.lease_owner:
            owner = self.owners.setdefault(job.lease_epoch, job.lease_owner)
            changed = ("owner", "Changed")  # within one claim, which a lease rules out
            if owner != job.lease_owner and changed not in self.record["errors"]:
                self.record["errors"].append(changed)
        starts = [s for s in self.steps if s.kind == StepKind.CONTAINER_STARTED]
        if not starts or job.status != JobStatus.RUNNING:
            return
        session = starts[-1].payload["session_id"]
        if not self.reader:
            names = await to_thread(self.workers.names)
            if job.lease_epoch == 1 and job.lease_owner:
                self.holder = await to_thread(self.workers.holding, job.lease_owner)
            self.reader = next(name for name in names if name != self.holder)
        report, data = await to_thread(snapshot, self.reader, job.id, session)
        if data:
            self.sessions[session] = data
        if self.killed or not self.holder or not can_kill(job, self.steps, report, data):
            return
        current, steps = await read(api.engine, job.id)
        if current.lease_owner != job.lease_owner or not can_kill(current, steps, report, data):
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
        self.killed = True
        await to_thread(self.workers.kill_one, self.holder)
        after, self.steps = await read(api.engine, job.id)
        self.record["kill"] = r.Kill(
            count=1,
            epoch=current.lease_epoch,
            answered_seq=answered,
            request_seq=request,
            report_bytes=report,
            session_bytes=len(data),
            in_flight=not any(
                s.kind == StepKind.MODEL_RESPONSE and s.payload["request"] == request
                for s in self.steps
            ),
            intents=sum(s.kind == StepKind.TOOL_INTENT and s.lease_epoch == 1 for s in self.steps),
            limits_kept=same_limits(current, first) and same_limits(after, first),
        )

    async def watch(self, api: Api, first: JobView, until: float) -> None:
        limits_kept = True
        while time.monotonic() < until:
            with self.look():
                job, self.steps = await read(api.engine, first.id)
                limits_kept &= same_limits(job, first)
                over = job.status in FINAL_STATUSES
                with self.look():
                    self.record["calls"] = calls(self.steps)
                    cost = verdicts.cost(self.record["calls"], self.stopped)
                    self.record["cost"] = cost
                    spent = cost["reported_usd"] >= settings.COST_STOP_USD
                    if spent and not (over or self.stopped):
                        (await api.client.post(f"/jobs/{job.id}/cancel")).raise_for_status()
                        self.stopped = True
                if over:
                    ended = next(
                        (
                            s.payload
                            for s in reversed(self.steps)
                            if s.kind == StepKind.CONTAINER_ENDED
                        ),
                        {},
                    )
                    now = datetime.now(UTC)
                    end = r.End(
                        status=job.status.value,
                        takeovers=job.takeovers,
                        before_deadline=now < first.deadline,
                        limits_kept=limits_kept,
                        tokens_used=job.tokens_used,
                        token_budget=job.token_budget,
                        exit_code=ended.get("exit_code"),
                        is_error=ended.get("is_error"),
                        oom_killed=ended.get("oom_killed"),
                        seconds=(now - first.created_at).total_seconds(),
                        containers_left=-1,
                    )
                    self.record["end"] = end
                    await asyncio.sleep(settings.GONE_SECONDS)
                    with attempt(self.record, "containers"):
                        end["containers_left"] = await to_thread(containers_left, job.id)
                    return
                if not self.stopped:
                    await self.observe(api, first, job)
            await asyncio.sleep(
                settings.SLOW_POLL_SECONDS if self.killed else settings.POLL_SECONDS
            )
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
        await self.watch(api, first, until)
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
            sample_sha256=hashlib.sha256(sent.files["sample.tsv"].encode()).hexdigest(),
        )
        self.record["submission"] = submission
        async with serving(self.workers.database_url) as api:
            before = datetime.now(UTC)
            until = time.monotonic() + settings.WAIT_SECONDS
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
        record = self.record
        with attempt(record, "holders"):
            record["key"]["holders_after"] = probe.holders(self.workers)
        with attempt(record, "steps"):
            record["starts"] = [
                r.Start(
                    seq=s.seq,
                    epoch=s.lease_epoch,
                    owner=self.owners.get(s.lease_epoch, ""),
                    session=s.payload["session_id"],
                    resume=s.payload["resume"],
                    skills=s.payload["skills"],
                )
                for s in self.steps
                if s.kind == StepKind.CONTAINER_STARTED
            ]
            record["operations"] = operations(self.steps)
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
                record["forge"], delivery = forge.read(self.repository, ids, sample(), work)
                if delivery:
                    record["delivery"] = delivery
                answer = next(
                    (
                        s.payload.get("result") or ""
                        for s in reversed(self.steps)
                        if s.kind == StepKind.CONTAINER_ENDED
                    ),
                    "",
                )
                number = record["forge"]["pull_number"]
                record["answer"] = r.Answer(
                    characters=len(answer),
                    names_pull_request=bool(
                        number and re.search(rf"\bPull request #?{number}\b", answer, re.I)
                    ),
                )


def sample() -> bytes:
    return str(json.loads(settings.JOB_FILE.read_bytes())["files"]["sample.tsv"]).encode()
