"""The delivery run's provider, limits and rates. All are fixed before a run.

One `claude_code` job builds the app that `job.json` describes, loses its
worker once and delivers one pull request to a Gitea on the same host. The
free run and the run on the Claude API submit the same bytes and take the same
path through the harness.

The limits nest: the job's deadline (`job.json`), the test's wait, then the
workflow's step and its job. The test's wait ends first, so the evidence is
always written before a limit of the workflow kills the step.
"""

from collections.abc import Mapping
from pathlib import Path

from integration.conftest import REPO_ROOT

HERE = Path(__file__).parent
JOB_FILE = HERE / "job.json"
OVERLAY = HERE / "compose.delivery.yml"
# <provider>/work holds raw files, never published as they are. <provider>/checked
# holds only what passed the scan, and is the only folder the workflow uploads.
RECORDS = REPO_ROOT / ".claude-code-delivery"

PROVIDERS = ("fake", "claude")
# Both runs submit it. The fake provider has a scenario of this name.
MODEL = "claude-sonnet-5-6"
# As in compose.delivery.yml.
LEASE_SECONDS = 30
HEARTBEAT_SECONDS = 10
WORKERS = 2

# From the submission to the last look at the job. Past the job's deadline it
# leaves time for a takeover and the runtime's own end.
WAIT_SECONDS = 3_900
# Between two looks at the job, before the kill and after it.
POLL_SECONDS = 0.2
SLOW_POLL_SECONDS = 1.0
# The job's containers are gone this long after its end.
GONE_SECONDS = 5

# US dollars per million tokens of MODEL. A cache write counts at the one-hour
# rate, the higher one: the recorded usage does not say which was written.
USD_PER_MILLION = {
    "input_tokens": 2.0,
    "output_tokens": 10.0,
    "cache_creation_input_tokens": 4.0,
    "cache_read_input_tokens": 0.1,
}
# The run cancels its job when the reported usage reaches this. One answer in
# flight can still add up to its max_tokens.
COST_STOP_USD = 8.5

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
