"""The keyed check's verdicts K1 to K3 and its printed lines.

Pure functions of what the test read back, so the unit tests can break each
part (`tests/unit/test_claude_code_workers.py`). A printed line holds counts
and the runner's fixed labels, never stored text: the job's error can be the
model's last text or the coding agent's stderr.
"""

import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from claude_code_workers import Run, Watch
from runtime.logs import text_safe
from runtime.store.jobs import Job

# A job that reaches its deadline is final this long after it, and a job's
# containers are gone this long after it is final.
GONE_WITHIN = timedelta(seconds=5)
# The four counts of an answer's usage, in the order printed.
COUNTS = (
    "input_tokens",
    "cache_creation_input_tokens",
    "cache_read_input_tokens",
    "output_tokens",
)
PASSED = "PASS"
NOT_EXERCISED = "NOT EXERCISED: no answer reports cache tokens"
# A label the runner writes itself, as `container_ended`'s `ended`.
LABEL = re.compile(r"[a-z_]{1,40}")


@dataclass
class Checked:
    run: Run
    seen: Watch
    # The database clock when the job was first read as final, or None.
    final_at: datetime | None


def show(text: str) -> None:
    """Print a line of the check, with its workflow-command markers escaped."""
    print(text_safe(text), flush=True)


def _count(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def complete(usage: Any) -> bool:
    """A usage with all four counts as integers."""
    return isinstance(usage, dict) and all(_count(usage.get(name)) for name in COUNTS)


def recomputed(usage: dict[str, Any]) -> int:
    """An answer's tokens from its complete usage, counted here: the four counts,
    or the sum over its iterations when that is larger."""
    iterations = usage.get("iterations", 0)
    total: int = max(sum(usage[name] for name in COUNTS), iterations if _count(iterations) else 0)
    return total


def verdict(problems: list[str]) -> str:
    return "FAIL: " + "; ".join(problems) if problems else PASSED


def k1(job: Job, responses: list[dict[str, Any]], refused: list[dict[str, Any]]) -> str:
    problems = []
    if not [each for each in responses if each.get("status") == 200]:
        problems.append("no call was answered")
    if any(each.get("status") != 200 for each in responses):
        problems.append("a call was not answered 200")
    if any(each.get("model") != job.spec["model"] for each in responses):
        problems.append("an answer names another model than the job's")
    if refused:
        problems.append("the worker refused a call of the job")
    return verdict(problems)


def k2(job: Job, responses: list[dict[str, Any]], fake_sum: int | None) -> str:
    problems = []
    if any(each.get("cut") for each in responses):
        problems.append("a call was cut")
    usages = [each for each in responses if complete(each.get("usage"))]
    if len(usages) < len(responses):
        problems.append("an answer has no complete usage")
    if any(recomputed(each["usage"]) != each.get("tokens") for each in usages):
        problems.append("an answer's tokens differ from its usage")
    total = sum(each.get("tokens") or 0 for each in responses)
    if total != job.tokens_used:
        problems.append("tokens_used differs from the answers' sum")
    if job.tokens_used > job.token_budget:
        problems.append("tokens_used is over the budget")
    if fake_sum is not None and fake_sum != total:
        problems.append("the answers' sum differs from the fake's")
    cached = any(
        each["usage"]["cache_creation_input_tokens"] or each["usage"]["cache_read_input_tokens"]
        for each in usages
    )
    if not problems and not cached:
        return NOT_EXERCISED
    return verdict(problems)


def k3(job: Job, checked: Checked) -> str:
    """Final by the deadline (5 s past it for a job that reaches it), and the
    container and guard listed, then gone within 5 s of the job's end."""
    problems = []
    if checked.final_at is None or checked.final_at > job.deadline + GONE_WITHIN:
        problems.append("the job was not final by its deadline")
    if checked.seen.both_at is None:
        problems.append("the job's container and guard were never listed")
    elif (
        checked.final_at is None
        or checked.seen.gone_at is None
        or checked.seen.gone_at > checked.final_at + GONE_WITHIN
    ):
        problems.append("a container of the job was listed past the job's end")
    return verdict(problems)


def error_shown(error: str | None) -> str:
    """The job's error as its length only: it can hold the model's text or stderr."""
    return "none" if error is None else f"{len(error)} characters"


def _flag(value: Any) -> str:
    return str(value) if isinstance(value, bool) else "None"


def ended_shown(payload: dict[str, Any] | None) -> str:
    """`container_ended`'s fixed fields: why, exit status, out of memory, is_error."""
    if payload is None:
        return "none"
    why = payload.get("ended")
    label = why if isinstance(why, str) and LABEL.fullmatch(why) else "other"
    code = payload.get("exit_code")
    return (
        f"ended {label} exit_code {code if _count(code) else None}"
        f" oom_killed {_flag(payload.get('oom_killed'))} is_error {_flag(payload.get('is_error'))}"
    )
