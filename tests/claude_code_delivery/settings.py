"""The delivery run's provider, limits and rates. All are fixed before a run.

One `claude_code` job builds the app of its task, loses its worker as often as
the task says and delivers one pull request to a Gitea on the same host. The
free run and the run on the Claude API submit the same bytes and take the same
path through the harness.

On the Claude API the limits nest: the job's deadline (its job file), the test's
wait, then the workflow's step and its job. After a slow set-up nothing is
submitted, so the wait ends 15 minutes before the step does, and a job that
succeeds at its deadline leaves 20. All reads share one limit from the set-up's
begin, and the export has its own (`time_limit.py`). So what is slow costs a part
of the evidence, not the export. The watch is cut one read after its wait. The
free run's step is shorter than the job's deadline, so its wait is too. A step that
is cut before the evidence is written leaves only its log.
"""

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from integration.conftest import REPO_ROOT

HERE = Path(__file__).parent
JOB_FILE = HERE / "job.json"
MARKDOWN_JOB_FILE = HERE / "job-markdown.json"
SITE_JOB_FILE = HERE / "job-site.json"
FULL_SITE_JOB_FILE = HERE / "job-site-full.json"
OVERLAY = HERE / "compose.delivery.yml"
# Sets FAILPOINT and FAILPOINT_TOOL on every worker.
FAILPOINT_OVERLAY = REPO_ROOT / "tests" / "integration" / "compose.claude-code-failpoint.yml"
# On top of the stack's own file: the fake provider with the scenarios beside it.
SCENARIOS_OVERLAY = HERE / "compose.scenarios.yml"
# <provider>/work holds raw files, never published as they are. The workflow uploads
# <provider>/checked, which holds only what passed the scan.
RECORDS = REPO_ROOT / ".claude-code-delivery"

# The CommonMark specification is CC-BY-SA 4.0, so `make` fetches it and nothing commits it.
SPEC_FILE = RECORDS / "commonmark-0.31.2.txt"
SPEC_SHA256 = "257c41ad946f7a1414a499aca402a1aa8fdac3678532266611348c1cf54f4b80"
BAD_SPEC = f"{SPEC_FILE.name} is missing or not the specification of tag 0.31.2."

# The model of every task that names no other. The fake provider has a scenario for each.
MODEL = "claude-sonnet-5-6"


@dataclass(frozen=True)
class Task:
    """One app to build, and how its workers are lost. A lost worker is not started again."""

    name: str
    job_file: Path
    built: str  # the file that shows progress before a kill
    given: str  # the file of the job that is delivered unchanged
    more: tuple[str, ...] = ()  # what else the pull request must hold
    kills: int = 0  # by the harness, each of another worker
    answers: int = 0  # answers with status 200 that a claim has before its kill
    # A worker ends itself once this tool has run and before its result is stored.
    # The stop point works only on a job without a takeover, so once.
    stop_tool: str = ""
    model: str = MODEL

    @property
    def workers(self) -> int:
        return self.kills + bool(self.stop_tool) + 1

    @property
    def files(self) -> tuple[str, ...]:
        """What the pull request must hold. Other files are counted, not refused."""
        return tuple(sorted(("README.md", "test.pl", self.built, self.given, *self.more)))

    def submission(self) -> bytes:
        """The POST's body. Raises ValueError with a fixed sentence without the right spec."""
        data = self.job_file.read_bytes()
        if self.job_file == JOB_FILE:
            return data
        spec = SPEC_FILE.read_bytes() if SPEC_FILE.is_file() else b""
        if hashlib.sha256(spec).hexdigest() != SPEC_SHA256:
            raise ValueError(BAD_SPEC)
        files = {self.given: spec.decode()}
        return json.dumps({**json.loads(data), "model": self.model, "files": files}).encode()


# Its built file shows progress enough.
DASHBOARD = Task("dashboard", JOB_FILE, "report.pl", "sample.tsv", kills=1)
MARKDOWN = ("markdown.pl", "spec.txt")
TASKS = {
    task.name: task
    for task in (
        DASHBOARD,
        Task("markdown", MARKDOWN_JOB_FILE, *MARKDOWN, kills=3, answers=2),
        Task("markdown-kills", MARKDOWN_JOB_FILE, *MARKDOWN, kills=5, answers=2),
        Task("markdown-push", MARKDOWN_JOB_FILE, *MARKDOWN, stop_tool="push"),
        Task(
            "markdown-haiku",
            MARKDOWN_JOB_FILE,
            *MARKDOWN,
            kills=3,
            answers=2,
            model="claude-haiku-5-5",
        ),
        Task("site", SITE_JOB_FILE, *MARKDOWN, more=("site.pl",), kills=3, answers=2),
        Task("site-kills", FULL_SITE_JOB_FILE, *MARKDOWN, more=("site.pl",), kills=5, answers=2),
    )
}

PROVIDERS = ("fake", "claude")
# As in compose.delivery.yml.
LEASE_SECONDS = 30
HEARTBEAT_SECONDS = 10

# Nothing is submitted when the set-up and the free questions took longer than this:
# the wait and the evidence would no longer fit in the step.
SUBMIT_WITHIN_SECONDS = 300
# From the submission to the last look at the job. On the Claude API it leaves time
# past the job's deadline for a takeover and the runtime's own end. On both it leaves
# the step minutes to write the evidence, also after the slowest set-up.
WAIT_SECONDS = {"fake": 480, "claude": 3_900}
# What all reads of Docker and Gitea may take past the longest set-up and the wait.
EVIDENCE_SECONDS = 300
# Then, for the scan, the sealing and the files that leave the run.
EXPORT_SECONDS = 180
# Between two looks at the job. The slow one is from the last kill to the first answer
# of the forge.
POLL_SECONDS = 0.2
SLOW_POLL_SECONDS = 1.0
# One look's database read, and then its commands together. Without an answer by then
# the look has failed.
READ_SECONDS = 60
# Between two lines of counts.
PROGRESS_SECONDS = 60
# The job's containers are counted at least this long after its end, once a look has seen it.
GONE_SECONDS = 5
# The free questions, the reads of the key holders, the containers left, Gitea and the
# workers' logs, and the scan and the publishing are tried again when they fail: this often
# in all, with a pause between. All tries together end after the last number.
TRIES = 3
TRY_PAUSE_SECONDS = 5
TRY_WITHIN_SECONDS = 120

# US dollars per million tokens. A cache write counts at the one-hour rate, the higher
# one: the recorded usage does not say which was written. claude-haiku-5-5 counts at its
# rates for prompts over 100,000 tokens. Shorter prompts cost a fifth, so its dollars are
# the most that the usage can have cost.
USD_PER_MILLION = {
    "claude-sonnet-5-6": {
        "input_tokens": 2.0,
        "output_tokens": 10.0,
        "cache_creation_input_tokens": 4.0,
        "cache_read_input_tokens": 0.1,
    },
    "claude-haiku-5-5": {
        "input_tokens": 0.5,
        "output_tokens": 2.5,
        "cache_creation_input_tokens": 1.0,
        "cache_read_input_tokens": 0.05,
    },
}
# The run cancels its job when the reported usage reaches the first number, or the
# reported and the uncertain dollars together the second. A call that was cut, or has
# no answer yet, reports no usage: it counts as uncertain, at its reservation, the most
# it can have cost. The coding agent repeats a broken answer up to ten times, so several
# such calls in a row are possible. One more call can still start before the cancel.
COST_STOP_USD = 8.5
COST_STOP_TOTAL_USD = 25.0

# The raw files are published only encrypted to this certificate.
CERTIFICATE = HERE / "evidence.crt"

BAD_TASK = f"CLAUDE_CODE_DELIVERY_TASK is not one of {', '.join(TASKS)}."
BAD_PROVIDER = "CLAUDE_CODE_CHECK_PROVIDER is not fake or claude."
BAD_MODEL = "CLAUDE_CODE_CHECK_MODEL is not the model of the task."
NO_KEY = "The delivery run on the Claude API needs CLAUDE_API_KEY."


def provider(environ: Mapping[str, str], model: str) -> str:
    """The run's provider. Raises ValueError with a fixed sentence that quotes no value."""
    chosen = environ.get("CLAUDE_CODE_CHECK_PROVIDER", "")
    if chosen not in PROVIDERS:
        raise ValueError(BAD_PROVIDER)
    if chosen == "claude":
        if environ.get("CLAUDE_CODE_CHECK_MODEL") != model:
            raise ValueError(BAD_MODEL)
        if not environ.get("CLAUDE_API_KEY"):
            raise ValueError(NO_KEY)
    return chosen


def task(environ: Mapping[str, str]) -> Task:
    """The run's task. Raises ValueError with a fixed sentence that quotes no value."""
    chosen = TASKS.get(environ.get("CLAUDE_CODE_DELIVERY_TASK") or DASHBOARD.name)
    if not chosen:
        raise ValueError(BAD_TASK)
    return chosen
