"""The delivery checks, from the record alone."""

from collections.abc import Mapping, Sequence

from claude_code_keyed.verdicts import complete, recomputed

from . import settings
from .probe import ready
from .record import Call, Cost, Record, Start


def _uncertain(call: Call) -> bool:
    """The provider may have charged for it, and nothing says how much."""
    return call["cut"] or not call["answered"]


def _priced(usage: Mapping[str, int], rates: Mapping[str, float]) -> float:
    counts = {name: usage.get(name, 0) for name in rates}
    # The iterations can hold more tokens than the four counts. Of which kind is not stored.
    more = max(0, usage.get("iterations", 0) - sum(counts.values()))
    return sum(counts[name] * rate for name, rate in rates.items()) + more * max(rates.values())


def cost(calls: Sequence[Call], stopped: bool, model: str) -> Cost:
    rates = settings.USD_PER_MILLION[model]
    reported = sum(_priced(c["usage"], rates) for c in calls if not _uncertain(c))
    # The most expensive input is a one-hour cache write.
    uncertain = sum(
        c["input_bound"] * rates["cache_creation_input_tokens"]
        + c["max_tokens"] * rates["output_tokens"]
        for c in calls
        if _uncertain(c)
    )
    return Cost(
        usd_per_million=rates,
        reported_usd=reported / 1e6,
        uncertain_usd=uncertain / 1e6,
        stopped=stopped,
    )


def _claims(record: Record) -> range:
    """The judged claims: from the first lost one to the one that delivers.

    Without a kill the first two. An earlier claim is counted, not judged.
    """
    kills = record["kills"]
    return range(kills[0]["epoch"], kills[-1]["epoch"] + 2) if kills else range(1, 3)


def _starts(record: Record) -> list[Start]:
    return [s for s in record.get("starts", []) if s["epoch"] >= _claims(record)[0]]


def _kills(record: Record) -> list[str]:
    """The workers that the harness killed, each at the point that its task names."""
    problems = []
    kills, calls = record["kills"], record.get("calls", [])
    if [k["epoch"] for k in kills] != list(_claims(record)[:-1]) or not all(
        kill["count"] == 1
        and kill.get("limits_kept")
        and kill["report_bytes"] > 0
        and kill["session_bytes"] > 0
        and 0 < kill["answered_seq"] < kill["request_seq"]
        and any(c["seq"] == kill["request_seq"] and c["epoch"] == kill["epoch"] for c in calls)
        for kill in kills
    ):
        problems.append("Not every holder was killed once at the required point with both limits.")
    task = settings.TASKS[record["run"]["task"]]
    if any(
        sum(
            c["epoch"] == kill["epoch"]
            and c["seq"] < kill["request_seq"]
            and c["status"] == 200
            and not (c["cut"] or c["withheld"])
            for c in calls
        )
        < task.answers
        for kill in kills
    ):
        problems.append("A claim was killed before it had the task's answers.")
    if len(kills) != task.kills:
        problems.append("The number of kills is not the task's.")
    if not kills or not all(0 < k.get("lease_left", 0) <= settings.LEASE_SECONDS for k in kills):
        problems.append("A killed worker was not confirmed to hold the lease when it ended.")
    if (
        not kills
        or any(k.get("intents") != 0 for k in kills)
        or "operations" not in record
        or any(op["epoch"] <= kills[-1]["epoch"] for op in record["operations"])
    ):
        problems.append("Killed claims free of tool intents were not confirmed.")
    return problems


def _stopped(record: Record) -> list[str]:
    """The worker that ended itself after its tool ran and before the result was stored."""
    problems = []
    if record["kills"]:
        problems.append("The harness killed a worker.")
    stop = record.get("stop")
    if not (stop and stop["intents"] == 1 and stop["results"] == 0):
        problems.append("The first claim did not end with one tool intent and no result to it.")
    if not (stop and stop["exit_code"] == 137):
        problems.append("The first worker did not end at its stop point.")
    return problems


def takeover(record: Record) -> list[str]:
    task = settings.TASKS[record["run"]["task"]]
    problems = _stopped(record) if task.stop_tool else _kills(record)
    calls = record.get("calls", [])
    claims = _claims(record)
    if any(c["epoch"] < claims[0] for c in calls):
        problems.append("A claim before the first lost one sent a model request.")
    starts = _starts(record)
    if not (
        [s["epoch"] for s in starts] == list(claims)
        # A claim lost before the first judged one can have left its session file.
        and (claims[0] > 1 or not starts[0]["resume"])
        and all(s["resume"] for s in starts[1:])
        and starts[0]["session"]
        and len({s["session"] for s in starts}) == 1
        and all(s["owner"] for s in starts)
        and len({s["owner"] for s in starts}) == len(starts)
    ):
        problems.append("Different owners did not start and resume one session.")
    # Each lost claim adds one, those before the first judged one included.
    if "end" not in record or record["end"]["takeovers"] != claims[-1] - 1:
        problems.append("The recorded takeovers do not match the lost claims.")
    for epoch in claims[1:]:
        later = [c for c in calls if c["epoch"] == epoch]
        if not any(c["status"] == 200 and not (c["cut"] or c["withheld"]) for c in later):
            problems.append(f"Claim {epoch} has no successful answer.")
        carried = sum(
            c["tokens"] if c["answered"] else c["input_bound"] + c["max_tokens"]
            for c in calls
            if c["epoch"] < epoch
        )
        if not (later and later[0]["tokens_used"] == carried and later[0]["reserved"] == 0):
            problems.append(f"The first request of claim {epoch} did not carry all charges.")
    sent = record.get("thinking", [])
    if record["run"]["provider"] == "fake" and not (
        len(sent) == len(claims) - 1
        and all(t["kept"] == t["before"] > 0 and not t["refused"] for t in sent)
    ):
        problems.append("A resumed session did not send all earlier thinking back as it was.")
    return problems


def limits(record: Record) -> list[str]:
    problems = []
    end = record.get("end")
    if not (end and end["status"] == "succeeded" and end["before_deadline"] and end["limits_kept"]):
        problems.append("The job did not succeed within its original limits.")
    # A process killed for memory may be a test of the job's own, which the agent got past.
    # An agent that ended for it has no exit 0. The record says it either way.
    # False equals 0 in Python, so the exit code has to be a number too.
    if not (
        end
        and type(end.get("exit_code")) is int
        and end["exit_code"] == 0
        and end.get("is_error") is False
        and isinstance(end.get("oom_killed"), bool)
    ):
        problems.append("The container did not report a clean exit.")
    calls = record.get("calls", [])
    if not (
        end
        and calls
        and sum(c["tokens"] for c in calls) == end["tokens_used"] <= end["token_budget"]
    ):
        problems.append("The answers do not add up to the recorded use within budget.")
    if any(
        not complete(c["usage"]) or recomputed(c["usage"]) != c["tokens"]
        for c in calls
        if c["status"] == 200 and not c["cut"]
    ):
        problems.append("An answer has missing or inconsistent usage.")
    return problems


def forge(record: Record) -> list[str]:
    found = record.get("forge")
    if not found:
        return ["The repository was not read."]
    problems = []
    claims, stop_tool = _claims(record), settings.TASKS[record["run"]["task"]].stop_tool
    if found["main_sha"] != found["base_sha"]:
        problems.append("The base branch moved.")
    if not (
        found["branches"] == 2
        and found["head_sha"]
        and found["head_sha"] != found["base_sha"]
        and found["commits"] == 2
        and found["parents"] == [found["base_sha"]]
        and found["author_is_bot"]
    ):
        problems.append("Expected one new branch with one commit by the bot on the base.")
    if found["tags"] or found["issues"]:
        problems.append("The repository has a tag or issue.")
    if not (
        found["pulls"] == 1
        and found["pull_number"]
        and found["pull_open"]
        and found["pull_into_main"]
        and found["pull_by_bot"]
        and found["pull_head_sha"] == found["head_sha"]
    ):
        problems.append("Expected one open pull request by the bot from that commit into main.")
    for name, marker in (
        ("push", found["commit_operation"]),
        ("open_pull_request", found["pull_operation"]),
    ):
        # An operation counts from its first intent.
        began = claims[0] if name == stop_tool else claims[-1]
        matches = [op for op in record.get("operations", []) if op["name"] == name and op["ok"]]
        if not (
            len(matches) == 1
            and matches[0]["epoch"] == began
            and marker
            and matches[0]["operation_id"] == marker
        ):
            problems.append(f"The {name} marker does not match one good call of claim {began}.")
    return problems


def judge(record: Record) -> dict[str, list[str]]:
    task = settings.TASKS[record["run"]["task"]]
    lines: dict[str, list[str]] = {
        "submission": [],
        "takeover": takeover(record),
        "limits": limits(record),
        "skills": [],
        "forge": forge(record),
        "delivery": [],
        "tests": [],
        "answer": [],
        "after": [],
    }
    asked = record.get("preflight")
    if not ready(asked, task.workers):
        wrong = f": {', '.join(asked['wrong'])}" if asked and asked["wrong"] else ""
        lines["submission"].append(f"Not every worker passed every check{wrong}.")
    sent = record.get("submission")
    if not (sent and sent["posts"] == sent["jobs"] == 1 and sent["job_id"] and sent["as_sent"]):
        lines["submission"].append("One post and one matching job were not confirmed.")
    skills = record.get("skills")
    starts = _starts(record)
    if not (
        skills
        and set(skills["repository"]) == {"app-builder", "runtime-tools"}
        and len(starts) == len(_claims(record))
        and all(s["skills"] == skills["repository"] for s in starts)
    ):
        lines["skills"].append("The starts do not show both repository skill hashes.")
    if not skills or "app-builder" not in skills["used"]:
        lines["skills"].append("The session did not open app-builder.")
    delivery = record.get("delivery")
    if not delivery or {
        f["path"] for f in delivery["files"] if f["mode"] in ("100644", "100755")
    } != set(task.files):
        lines["delivery"].append("The task's regular files were not found.")
    if not delivery or not delivery["sample_as_submitted"]:
        lines["delivery"].append("The submitted sample was not delivered unchanged.")
    tests = record.get("tests")
    if not (
        tests
        and tests["runs"] >= tests["passed"] > 0
        and tests["passed_after_last_change"]
        and tests["passed_before_push"]
    ):
        lines["tests"].append(
            "No passing perl test.pl in the workspace after the last change of a script before the"
            " push, and before the push."
        )
    answer = record.get("answer")
    if not answer or not answer["names_pull_request"]:
        lines["answer"].append("The last answer did not name the pull request number.")
    if "end" not in record or record["end"]["containers_left"] != 0:
        lines["after"].append("Removal of the job containers was not confirmed.")
    key = record.get("key")
    if not key or key["holders_before"] != task.workers or key["holders_after"] != task.workers:
        lines["after"].append("The workers were not confirmed as the only key holders.")
    if not key or key["hits"] != 0:
        lines["after"].append("The scan did not report zero hits.")
    return lines
