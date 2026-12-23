"""The keyed check's verdicts K1 to K3 and its printed lines.

Pure functions of what the test read back, so the unit tests can break each
part (`tests/unit/test_claude_code_workers.py`). A printed line holds counts
and the runner's fixed labels, never stored text: the job's error can be the
model's last text or the coding agent's stderr.
"""

from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, TypeGuard

from claude_code_workers import Run, Watch
from runtime.logs import text_safe
from runtime.store.jobs import Job
from runtime.store.steps import Step, StepKind

# A job that reaches its deadline is final this long after it, and a job's
# containers are gone this long after it is final.
GONE_WITHIN = timedelta(seconds=5)
# The four counts of an answer's usage, in the order printed.
INPUT_COUNTS = (
    "input_tokens",
    "cache_creation_input_tokens",
    "cache_read_input_tokens",
)
COUNTS = (*INPUT_COUNTS, "output_tokens")
PASSED = "PASS"
NOT_EXERCISED = "NOT EXERCISED: no answer reports cache tokens"
# A label the runner writes itself, as `container_ended`'s `ended`.
ENDINGS = {"budget", "proxy", "deadline", "cancelled", "docker", "stopped", "workspace", "finished"}
REFUSALS = {
    "api_error",
    "authentication_error",
    "invalid_request_error",
    "rate_limit_error",
    "request_too_large",
    "timeout_error",
}


@dataclass
class Checked:
    run: Run
    seen: Watch
    # The database clock when the job was first read as final, or None.
    final_at: datetime | None


def show(text: str) -> None:
    """Print a line of the check, with its workflow-command markers escaped."""
    print(text_safe(text), flush=True)


def _count(value: Any) -> TypeGuard[int]:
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


def input_problem(requests: list[Step], responses: list[dict[str, Any]]) -> str | None:
    """An answer names the request step's seq. The request's own number is unrelated."""
    seen: set[int] = set()
    for answer in responses:
        seq = answer.get("request")
        matches = [step for step in requests if step.seq == seq]
        if not _count(seq) or seq in seen or len(matches) != 1:
            return "an answer has no unique request"
        seen.add(seq)
        bound = matches[0].payload.get("input_bound")
        if not _count(bound) or bound <= 0:
            return "a request has no valid input bound"
        # iterations includes output and belongs only in the total.
        if (
            complete(answer.get("usage"))
            and sum(answer["usage"][name] for name in INPUT_COUNTS) > bound
        ):
            return "reported input exceeds the request's bound"
    return None


def k2(
    job: Job, requests: list[Step], responses: list[dict[str, Any]], fake_sum: int | None
) -> str:
    problems = []
    if any(each.get("cut") for each in responses):
        problems.append("a call was cut")
    if problem := input_problem(requests, responses):
        problems.append(problem)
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
    container and guard listed, then gone within 5 s of the first look that
    finds the job ended (`final_at`)."""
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
        problems.append(
            "a container of the job was not seen gone 5 s after the job was found ended"
        )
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
    label = why if isinstance(why, str) and why in ENDINGS else "other"
    code = payload.get("exit_code")
    return (
        f"ended {label} exit_code {code if _count(code) else None}"
        f" oom_killed {_flag(payload.get('oom_killed'))} is_error {_flag(payload.get('is_error'))}"
    )


def _number(value: Any) -> int | None:
    return value if _count(value) else None


def call_lines(requests: list[Step], responses: list[dict[str, Any]], *, fake: bool) -> list[str]:
    lines = []
    for request in requests:
        number = _number(request.payload.get("request"))
        prefix = f"call {number} seq {request.seq}"
        if fake:
            prefix += f" input_bound {_number(request.payload.get('input_bound'))}"
        answers = [each for each in responses if each.get("request") == request.seq]
        if not answers:
            lines.append(f"{prefix}: no answer recorded")
        for answer in answers:
            usage = answer.get("usage") or {}
            counts = " ".join(f"{name} {_number(usage.get(name))}" for name in COUNTS)
            lines.append(
                f"{prefix} status {_number(answer.get('status'))} {counts}"
                f" cut {_flag(answer.get('cut'))}"
            )
    return lines


def hello_requested(steps: list[Step]) -> str:
    """Does a Write call request hello.txt with the word hello?
    Neither the tool result nor the file is checked.

    "yes": a Write of hello.txt that holds hello. "other call": a call names hello.txt
    otherwise, a Write of other text among them. "no": neither.
    """
    calls = [
        block
        for step in steps
        if step.kind is StepKind.MODEL_RESPONSE
        for block in step.payload.get("content") or []
        if isinstance(block, dict) and block.get("type") == "tool_use"
    ]
    for call in calls:
        given = call.get("input")
        if not isinstance(given, dict):
            continue
        path, text = given.get("file_path"), given.get("content")
        if (
            call.get("name") == "Write"
            and isinstance(path, str)
            and path.endswith("/hello.txt")
            and isinstance(text, str)
            and text.strip() == "hello"
        ):
            return "yes"
    if any("hello.txt" in str(call.get("input")) for call in calls):
        return "other call"
    return "no"


def most_in_flight(steps: list[Step]) -> int:
    answered = {
        step.payload.get("request")
        for step in steps
        if step.kind is StepKind.MODEL_RESPONSE and isinstance(step.payload.get("request"), int)
    }
    open_calls, most = 0, 0
    for step in sorted(steps, key=lambda each: each.seq):
        if step.kind is StepKind.MODEL_REQUEST:
            open_calls += 1
        elif step.kind is StepKind.MODEL_RESPONSE and step.payload.get("request") in answered:
            open_calls -= 1
        most = max(most, open_calls)
    return most


def other_calls(requests: list[Step]) -> int:
    """Calls that differ from the main loop's: another `max_tokens` asked than the
    first call's, or a body smaller than the call's before. The loop's body grows."""
    if not requests:
        return 0
    first = requests[0].payload.get("max_tokens_asked")
    differ = 0
    for before, call in zip([None, *requests], requests, strict=False):
        smaller = before is not None and call.payload.get("body_bytes", 0) < before.payload.get(
            "body_bytes", 0
        )
        differ += call.payload.get("max_tokens_asked") != first or smaller
    return differ


def k4(checked: Checked, refused: list[dict[str, Any]]) -> list[str]:
    """Observations only. Keep stored text out even when a verdict failed."""
    job, steps = checked.run.job, checked.run.steps
    requests = checked.run.of(StepKind.MODEL_REQUEST)
    ended = next(iter(checked.run.of(StepKind.CONTAINER_ENDED)), None)
    kinds: Counter[str] = Counter()
    for line in refused:
        kind = line.get("error_type")
        label = kind if isinstance(kind, str) and kind in REFUSALS else "other"
        kinds[f"{_number(line.get('status'))} {label}"] += 1
    first = _number(requests[0].payload.get("input_bound")) if requests else None
    lines = [f"K4 status {job.status.value} error {error_shown(job.error)}"]
    if checked.final_at is not None:
        early = (job.deadline - checked.final_at).total_seconds()
        side = "before" if early >= 0 else "after"
        lines.append(f"K4 final {abs(early):.1f} s {side} the deadline")
    return [
        *lines,
        f"K4 container_ended {ended_shown(ended.payload if ended else None)}",
        f"K4 hello.txt Write requested with hello: {hello_requested(steps)}",
        f"K4 calls {len(requests)} most in flight {most_in_flight(steps)}",
        f"K4 first input_bound {first} tokens_used {job.tokens_used}",
        f"K4 refusals {dict(sorted(kinds.items()))}",
        f"K4 calls that differ from the main loop's {other_calls(requests)}",
    ]
