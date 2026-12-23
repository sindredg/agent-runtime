"""The delivery checks, from the record alone."""

from collections.abc import Mapping, Sequence

from claude_code_keyed.verdicts import complete, recomputed

from . import settings
from .probe import ready
from .record import Call, Cost, Record, Start


def _uncertain(call: Call) -> bool:
    """The provider may have charged for it, and nothing says how much."""
    return call["cut"] or not call["answered"]


def _priced(usage: Mapping[str, int]) -> float:
    rates = settings.USD_PER_MILLION
    counts = {name: usage.get(name, 0) for name in rates}
    # The iterations can hold more tokens than the four counts. Of which kind is not stored.
    more = max(0, usage.get("iterations", 0) - sum(counts.values()))
    return sum(counts[name] * rate for name, rate in rates.items()) + more * max(rates.values())


def cost(calls: Sequence[Call], stopped: bool) -> Cost:
    rates = settings.USD_PER_MILLION
    reported = sum(_priced(c["usage"]) for c in calls if not _uncertain(c))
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


def _killed(record: Record) -> int:
    """The epoch of the killed claim. Without a kill the first, and the takeover line fails."""
    kill = record.get("kill")
    return kill["epoch"] if kill else 1


def _starts(record: Record) -> list[Start]:
    """The starts from the killed claim on. An earlier claim is counted, not judged."""
    return [s for s in record.get("starts", []) if s["epoch"] >= _killed(record)]


def takeover(record: Record) -> list[str]:
    problems = []
    kill = record.get("kill")
    calls = record.get("calls", [])
    epoch = _killed(record)
    if not (
        kill
        and kill["count"] == 1
        and kill.get("limits_kept")
        and kill["report_bytes"] > 0
        and kill["session_bytes"] > 0
        and 0 < kill["answered_seq"] < kill["request_seq"]
        and any(c["seq"] == kill["request_seq"] and c["epoch"] == epoch for c in calls)
    ):
        problems.append("The holder was not killed once at the required point with both limits.")
    if not (kill and 0 < kill.get("lease_left", 0) <= settings.LEASE_SECONDS):
        problems.append("The killed worker was not confirmed to hold the lease when it ended.")
    if any(c["epoch"] < epoch for c in calls):
        problems.append("A claim before the killed one sent a model request.")
    if (
        not kill
        or kill.get("intents") != 0
        or "operations" not in record
        or any(op["epoch"] <= epoch for op in record["operations"])
    ):
        problems.append("A killed claim free of tool intents was not confirmed.")
    starts = _starts(record)
    if not (
        [s["epoch"] for s in starts] == [epoch, epoch + 1]
        # A claim lost before the killed one can have left its session file.
        and (epoch > 1 or not starts[0]["resume"])
        and starts[1]["resume"]
        and starts[0]["session"]
        and starts[0]["session"] == starts[1]["session"]
        and all(s["owner"] for s in starts)
        and starts[0]["owner"] != starts[1]["owner"]
    ):
        problems.append("Two different owners did not start and resume one session.")
    # Each lost claim adds one, those before the kill included.
    if "end" not in record or record["end"]["takeovers"] != epoch:
        problems.append("The recorded takeovers do not match the killed claim.")
    later = [c for c in calls if c["epoch"] == epoch + 1]
    if not any(c["status"] == 200 and not (c["cut"] or c["withheld"]) for c in later):
        problems.append("The claim after the kill has no successful answer.")
    carried = sum(
        c["tokens"] if c["answered"] else c["input_bound"] + c["max_tokens"]
        for c in calls
        if c["epoch"] <= epoch
    )
    if not (later and later[0]["tokens_used"] == carried and later[0]["reserved"] == 0):
        problems.append("The first request after takeover did not carry all earlier charges.")
    sent = record.get("thinking")
    if record["run"]["provider"] == "fake" and not (
        sent and sent["kept"] == sent["before"] > 0 and not sent["refused"]
    ):
        problems.append("The resumed session did not send all earlier thinking back as it was.")
    return problems


def limits(record: Record) -> list[str]:
    problems = []
    end = record.get("end")
    if not (end and end["status"] == "succeeded" and end["before_deadline"] and end["limits_kept"]):
        problems.append("The job did not succeed within its original limits.")
    if not (
        end and end["exit_code"] == 0 and end["is_error"] is False and end["oom_killed"] is False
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
        matches = [op for op in record.get("operations", []) if op["name"] == name and op["ok"]]
        if not (
            len(matches) == 1
            and matches[0]["epoch"] == _killed(record) + 1
            and marker
            and matches[0]["operation_id"] == marker
        ):
            problems.append(f"The {name} marker does not match one good call after the kill.")
    return problems


def judge(record: Record) -> dict[str, list[str]]:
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
    if not ready(asked):
        wrong = f": {', '.join(asked['wrong'])}" if asked and asked["wrong"] else ""
        lines["submission"].append(f"Both workers did not pass every check{wrong}.")
    sent = record.get("submission")
    if not (sent and sent["posts"] == sent["jobs"] == 1 and sent["job_id"] and sent["as_sent"]):
        lines["submission"].append("One post and one matching job were not confirmed.")
    skills = record.get("skills")
    starts = _starts(record)
    if not (
        skills
        and set(skills["repository"]) == {"app-builder", "runtime-tools"}
        and len(starts) == 2
        and all(s["skills"] == skills["repository"] for s in starts)
    ):
        lines["skills"].append("The starts do not show both repository skill hashes.")
    if not skills or "app-builder" not in skills["used"]:
        lines["skills"].append("The session did not open app-builder.")
    delivery = record.get("delivery")
    if not delivery or {
        f["path"] for f in delivery["files"] if f["mode"] in ("100644", "100755")
    } != set(settings.EXPECTED_FILES):
        lines["delivery"].append("The four regular files were not found.")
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
    if (
        not key
        or key["holders_before"] != settings.WORKERS
        or key["holders_after"] != settings.WORKERS
    ):
        lines["after"].append("The two workers were not confirmed as the only key holders.")
    if not key or key["hits"] != 0:
        lines["after"].append("The scan did not report zero hits.")
    return lines
