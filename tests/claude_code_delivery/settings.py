"""The delivery run's provider, limits and rates. All are fixed before a run.

One `claude_code` job builds the app that `job.json` describes, loses its
worker once and delivers one pull request to a Gitea on the same host. The
free run and the run on the Claude API submit the same bytes and take the same
path through the harness.

On the Claude API the limits nest: the job's deadline (`job.json`), the test's
wait, then the workflow's step and its job. After a slow set-up nothing is
submitted, so the wait ends 15 minutes before the step does, and a job that
succeeds at its deadline leaves 20. All reads share one limit from the set-up's
begin, and the export has its own (`time_limit.py`). So what is slow costs a part
of the evidence, not the export. The watch is cut one read after its wait. The
free run's step is shorter than the job's deadline, so its wait is too. A step that
is cut before the evidence is written leaves only the last sealed copy in `partial`.
"""

from collections.abc import Mapping
from pathlib import Path

from integration.conftest import REPO_ROOT

HERE = Path(__file__).parent
JOB_FILE = HERE / "job.json"
OVERLAY = HERE / "compose.delivery.yml"
# <provider>/work holds raw files, never published as they are. The workflow uploads
# <provider>/checked, which holds only what passed the scan, and <provider>/partial:
# the raw files so far, encrypted, until `checked` holds them or a hit withholds them.
RECORDS = REPO_ROOT / ".claude-code-delivery"

PROVIDERS = ("fake", "claude")
# Both runs submit it. The fake provider has a scenario of this name.
MODEL = "claude-sonnet-5-6"
# As in compose.delivery.yml.
LEASE_SECONDS = 30
HEARTBEAT_SECONDS = 10
WORKERS = 2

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
# Between two looks at the job. The slow one is from the kill to the first answer of
# the forge.
POLL_SECONDS = 0.2
SLOW_POLL_SECONDS = 1.0
# One look's database read, and then its commands together. Without an answer by then
# the look has failed.
READ_SECONDS = 60
# Between two lines of counts, each with a sealed copy of the files so far.
PROGRESS_SECONDS = 60
# The job's containers are counted at least this long after its end, once a look has seen it.
GONE_SECONDS = 5
# The free questions, and the reads of the key holders, the containers left, Gitea and
# the workers' logs, are tried again when they fail: this often in all, with a pause
# between, and all tries together end after the last number.
TRIES = 3
TRY_PAUSE_SECONDS = 5
TRY_WITHIN_SECONDS = 120

# US dollars per million tokens of MODEL. A cache write counts at the one-hour
# rate, the higher one: the recorded usage does not say which was written.
USD_PER_MILLION = {
    "input_tokens": 2.0,
    "output_tokens": 10.0,
    "cache_creation_input_tokens": 4.0,
    "cache_read_input_tokens": 0.1,
}
# The run cancels its job when the reported usage reaches the first number, or the
# reported and the uncertain dollars together the second. A call that was cut, or has
# no answer yet, reports no usage: it counts as uncertain, at its reservation, the most
# it can have cost. The coding agent repeats a broken answer up to ten times, so several
# such calls in a row are possible. One more call can still start before the cancel.
COST_STOP_USD = 8.5
COST_STOP_TOTAL_USD = 15.0

# The raw files are published only encrypted to this certificate.
CERTIFICATE = HERE / "evidence.crt"
# What the pull request must hold. Other files are counted, not refused.
EXPECTED_FILES = ("README.md", "report.pl", "sample.tsv", "test.pl")

BAD_PROVIDER = "CLAUDE_CODE_CHECK_PROVIDER is not fake or claude."
BAD_MODEL = f"CLAUDE_CODE_CHECK_MODEL is not {MODEL}."
NO_KEY = "The delivery run on the Claude API needs CLAUDE_API_KEY."


def provider(environ: Mapping[str, str]) -> str:
    """The run's provider. Raises ValueError with a fixed sentence that quotes no value."""
    chosen = environ.get("CLAUDE_CODE_CHECK_PROVIDER", "")
    if chosen not in PROVIDERS:
        raise ValueError(BAD_PROVIDER)
    if chosen == "claude":
        if environ.get("CLAUDE_CODE_CHECK_MODEL") != MODEL:
            raise ValueError(BAD_MODEL)
        if not environ.get("CLAUDE_API_KEY"):
            raise ValueError(NO_KEY)
    return chosen
