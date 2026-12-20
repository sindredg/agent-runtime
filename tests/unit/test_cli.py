"""The `runtime` command against a stubbed API: arguments, requests, output, exit status."""

import io
import json
from pathlib import Path
from typing import Any

import httpx2
import pytest

from runtime import cli
from runtime.api.models import JobSubmission
from runtime.cli import DEFAULT_API_URL, FOLLOW_ATTEMPTS, build_parser, format_step, main

JOB_ID = "01a1d655-88bd-7468-afc4-5ca3a1947906"
EXAMPLES = Path(__file__).resolve().parents[2] / "examples"


def job(status: str = "queued", error: str | None = None, tokens_used: int = 0) -> dict[str, Any]:
    return {
        "id": JOB_ID,
        "status": status,
        "kind": "agent",
        "spec": {"prompt": "go", "files": {}},
        "token_budget": 1000,
        "tokens_used": tokens_used,
        "deadline": "2026-11-13T20:00:00Z",
        "not_before": None,
        "lease_owner": None,
        "lease_expires_at": None,
        "lease_epoch": 0,
        "cancel_requested": False,
        "error": error,
        "created_at": "2026-11-13T19:00:00Z",
    }


def step(seq: int, kind: str, payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "seq": seq,
        "kind": kind,
        "payload": payload,
        "lease_epoch": 1,
        "created_at": "2026-11-13T19:00:01Z",
    }


STEPS = [
    step(1, "model_request", {"model": "hello", "max_tokens": 100, "messages": 1}),
    step(
        2,
        "model_response",
        {
            "id": "msg_1",
            "content": [
                {"type": "text", "text": "Reading\nthe file."},
                {"type": "tool_use", "id": "t1", "name": "read_file", "input": {"path": "a.txt"}},
            ],
            "stop_reason": "tool_use",
            "usage": {"input_tokens": 12, "output_tokens": 7},
        },
    ),
    step(3, "tool_intent", {"tool_use_id": "t1", "name": "read_file", "input": {"path": "a.txt"}}),
    step(4, "tool_result", {"tool_use_id": "t1", "content": "Hello!\n", "is_error": False}),
]
LINES = [
    "   1  model_request   model=hello messages=1",
    "   2  model_response  stop_reason=tool_use tokens=12+7 Reading the file.",
    '   3  tool_intent     read_file {"path": "a.txt"}',
    "   4  tool_result     ok Hello!",
]


def sse(steps: list[dict[str, Any]], end: str | None, status: str | None = None) -> httpx2.Response:
    text = "".join(f"id: {s['seq']}\nevent: step\ndata: {json.dumps(s)}\n\n" for s in steps)
    text += ": keep-alive\n\n"
    if status is not None:
        text += f"event: status\ndata: {json.dumps({'status': status})}\n\n"
    if end is not None:
        text += f"event: end\ndata: {json.dumps({'status': end})}\n\n"
    return httpx2.Response(200, headers={"content-type": "text/event-stream"}, text=text)


class StubApi:
    """Answers like the API and records what it was asked."""

    def __init__(self, final: dict[str, Any] | None = None, end: str | None = "succeeded") -> None:
        self.requests: list[httpx2.Request] = []
        self.final = final or job("succeeded", tokens_used=19)
        self.end = end
        self.submit_response = httpx2.Response(201, json=job())
        self.drop_after: int | None = None
        self.approve_response = httpx2.Response(200, json=job("queued"))
        self.deny_response = httpx2.Response(200, json=job("queued"))
        # The job's steps, for the pages and for the stream.
        self.steps = STEPS
        self.cancel_response = httpx2.Response(200, json=job("cancelled"))
        # A `status` event the stream carries after the steps, if any.
        self.status: str | None = None
        # The answer to `GET /jobs`.
        self.jobs: list[dict[str, Any]] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        path = request.url.path
        if request.method == "POST" and path == "/jobs":
            return self.submit_response
        if request.method == "GET" and path == "/jobs":
            return httpx2.Response(200, json={"jobs": self.jobs})
        if path == f"/jobs/{JOB_ID}":
            return httpx2.Response(200, json=self.final)
        if request.method == "POST" and path == f"/jobs/{JOB_ID}/approve":
            return self.approve_response
        if request.method == "POST" and path == f"/jobs/{JOB_ID}/deny":
            return self.deny_response
        if request.method == "POST" and path == f"/jobs/{JOB_ID}/cancel":
            return self.cancel_response
        if path == f"/jobs/{JOB_ID}/steps":
            # Pages of two, to show that the command reads on.
            after = int(request.url.params.get("after", "0"))
            page = [s for s in self.steps if s["seq"] > after][:2]
            return httpx2.Response(200, json={"steps": page})
        if path == f"/jobs/{JOB_ID}/events":
            after = int(request.url.params.get("after", "0"))
            remaining = [s for s in self.steps if s["seq"] > after]
            # `drop_after` cuts each answer short, like a connection that breaks.
            end = self.end if self.drop_after is None else None
            return sse(remaining[: self.drop_after], end, self.status)
        return httpx2.Response(404, json={"detail": "job not found"})


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tests do not wait between two tries to follow a stream."""
    monkeypatch.setattr(cli, "FOLLOW_RETRY_DELAY", 0.0)


@pytest.fixture(autouse=True)
def not_from_uv(monkeypatch: pytest.MonkeyPatch) -> None:
    """The tests run under `uv run`, which sets UV. A test that wants it sets it."""
    monkeypatch.delenv("UV", raising=False)


def run(*argv: str, api: StubApi | None = None) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    transport = httpx2.MockTransport(api or StubApi())
    code = main(list(argv), out=out, err=err, transport=transport)
    return code, out.getvalue(), err.getvalue()


@pytest.fixture
def job_file(tmp_path: Path) -> Path:
    path = tmp_path / "job.json"
    path.write_text(json.dumps({"prompt": "go", "files": {"a.txt": "Hello!\n"}}))
    return path


# Arguments


def test_arguments_are_parsed() -> None:
    parser = build_parser()
    submit = parser.parse_args(["submit", "job.json", "--follow"])
    assert (submit.command, submit.file, submit.follow) == ("submit", Path("job.json"), True)
    assert parser.parse_args(["submit", "job.json"]).follow is False
    status = parser.parse_args(["status", JOB_ID, "--json"])
    assert (status.command, status.job_id, status.json) == ("status", JOB_ID, True)
    logs = parser.parse_args(["logs", JOB_ID])
    assert (logs.command, logs.job_id, logs.follow) == ("logs", JOB_ID, False)


def test_api_url_comes_from_the_flag_then_the_environment_then_the_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("RUNTIME_API_URL", raising=False)
    assert build_parser().parse_args(["status", JOB_ID]).api_url == DEFAULT_API_URL
    monkeypatch.setenv("RUNTIME_API_URL", "http://env:1")
    assert build_parser().parse_args(["status", JOB_ID]).api_url == "http://env:1"
    parsed = build_parser().parse_args(["--api-url", "http://flag:2", "status", JOB_ID])
    assert parsed.api_url == "http://flag:2"


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["submit"],
        ["status"],
        ["logs"],
        ["dance", "x"],
        # A job id goes into the URL. Only a UUID is accepted.
        ["status", "../healthz"],
        ["logs", "not-a-uuid", "--follow"],
        ["list", "--status", "done"],
        ["list", "--limit", "0"],
        ["list", "--limit", "201"],
        ["list", "--limit", "ten"],
        ["list", "--before", "../healthz"],
    ],
)
def test_bad_usage_exits_with_2(argv: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as stopped:
        main(argv)
    assert stopped.value.code == 2
    assert "usage: runtime" in capsys.readouterr().err


# submit


def test_submit_posts_the_file_and_prints_the_job_id(job_file: Path) -> None:
    api = StubApi()
    code, out, err = run("submit", str(job_file), api=api)
    assert (code, out, err) == (0, f"{JOB_ID}\n", "")
    (request,) = api.requests
    assert (request.method, request.url.path) == ("POST", "/jobs")
    assert json.loads(request.content) == {"prompt": "go", "files": {"a.txt": "Hello!\n"}}


def test_submit_follow_prints_each_step_then_the_outcome(job_file: Path) -> None:
    code, out, err = run("submit", str(job_file), "--follow")
    assert out.splitlines() == [JOB_ID, *LINES, "succeeded  tokens_used=19"]
    assert (code, err) == (0, "")


@pytest.mark.parametrize("status", ["failed", "cancelled"])
def test_following_a_job_that_did_not_succeed_exits_with_1(job_file: Path, status: str) -> None:
    api = StubApi(final=job(status, error="model call failed", tokens_used=3), end=status)
    code, out, _ = run("submit", str(job_file), "--follow", api=api)
    assert code == 1
    assert out.splitlines()[-1] == f"{status}  tokens_used=3  error=model call failed"


def test_submit_of_a_missing_or_broken_file_exits_with_2(tmp_path: Path) -> None:
    api = StubApi()
    code, out, err = run("submit", str(tmp_path / "nope.json"), api=api)
    assert (code, out) == (2, "")
    assert "cannot read" in err
    broken = tmp_path / "broken.json"
    broken.write_text("{")
    code, _, err = run("submit", str(broken), api=api)
    assert code == 2
    assert "not valid JSON" in err
    assert api.requests == []


def test_a_submission_the_api_refuses_exits_with_2_and_shows_why(job_file: Path) -> None:
    api = StubApi()
    api.submit_response = httpx2.Response(
        422, json={"detail": [{"loc": ["body", "prompt"], "msg": "Field required"}]}
    )
    code, out, err = run("submit", str(job_file), api=api)
    assert (code, out) == (2, "")
    assert "422" in err
    assert "Field required" in err


# status


def test_status_prints_the_fields_that_are_set() -> None:
    code, out, _ = run("status", JOB_ID, api=StubApi(final=job("failed", error="boom")))
    assert code == 0
    assert out.splitlines() == [
        f"id:           {JOB_ID}",
        "status:       failed",
        "kind:         agent",
        "tokens_used:  0",
        "token_budget: 1000",
        "deadline:     2026-11-13T20:00:00Z",
        "created_at:   2026-11-13T19:00:00Z",
        "error:        boom",
    ]
    _, ok, _ = run("status", JOB_ID)
    assert "error:" not in ok


def test_status_json_prints_the_job_as_the_api_returned_it() -> None:
    code, out, _ = run("status", JOB_ID, "--json")
    assert code == 0
    assert json.loads(out) == job("succeeded", tokens_used=19)


@pytest.mark.parametrize("argv", [["status"], ["logs"], ["logs", "--follow"]])
def test_an_unknown_job_exits_with_2(argv: list[str]) -> None:
    command, *flags = argv
    code, out, err = run(command, "00000000-0000-7000-8000-000000000000", *flags)
    assert (code, out, err) == (2, "", "runtime: job not found\n")


# logs


def test_logs_prints_every_step_across_pages() -> None:
    api = StubApi()
    code, out, _ = run("logs", JOB_ID, api=api)
    assert code == 0
    assert out.splitlines() == LINES
    pages = [r.url.params["after"] for r in api.requests if r.url.path.endswith("/steps")]
    assert pages == ["0", "2", "4"]


def test_logs_follow_prints_the_stream_and_the_outcome() -> None:
    code, out, _ = run("logs", JOB_ID, "--follow")
    assert code == 0
    assert out.splitlines() == [*LINES, "succeeded  tokens_used=19"]


ASKED = step(
    5,
    "approval_requested",
    {
        "tool_use_id": "t2",
        "name": "run_shell",
        "input": {"command": "rm -rf  build\n\x1b[2J\u202e" + "x" * 200},
        "operation_id": f"{JOB_ID}:t2",
        "reason": "the job's spec asks for a person's approval before this tool runs",
    },
)


@pytest.mark.parametrize("command", ["submit", "logs"])
@pytest.mark.parametrize(
    ("uv", "runtime"), [(None, "runtime"), ("/home/u/.local/bin/uv", "uv run runtime")]
)
def test_following_a_job_that_stops_for_approval_shows_the_call_and_exits_with_3(
    job_file: Path,
    command: str,
    uv: str | None,
    runtime: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The stream of such a job stays open. The command must not wait on it for ever.

    The person decides about the call, so it is shown in full, on one line
    and without what a terminal would act on.
    """
    if uv is not None:
        monkeypatch.setenv("UV", uv)
    api = StubApi(final=job("needs_approval", tokens_used=19), end=None)
    api.status = "needs_approval"
    api.steps = [*STEPS, ASKED]
    target = str(job_file) if command == "submit" else JOB_ID
    code, out, err = run(command, target, "--follow", api=api)
    assert (code, err) == (3, "")
    assert out.splitlines()[-(len(LINES) + 9) :] == [
        *LINES,
        format_step(ASKED),
        "needs_approval  tokens_used=19",
        "The job waits for a person to decide about a tool call.",
        # The number of the question: the seq of its step. The answer names it.
        "  question: 5",
        "  tool:     run_shell",
        # Exactly as given, two spaces included.
        '  input:    {"command": "rm -rf  build\\n\\u001b[2J\\u202e' + "x" * 200 + '"}',
        "  reason:   the job's spec asks for a person's approval before this tool runs",
        # Copied as printed, it runs in the shell this command ran in:
        # after the quickstart that is through `uv run`.
        f"To let the call run: {runtime} approve {JOB_ID} 5",
        f"To refuse it:        {runtime} deny {JOB_ID} 5",
    ]
    # One look at the stream was enough.
    assert len([r for r in api.requests if r.url.path.endswith("/events")]) == 1


def test_a_status_event_for_a_job_that_goes_on_is_passed_over() -> None:
    api = StubApi()
    api.status = "running"
    code, out, _ = run("logs", JOB_ID, "--follow", api=api)
    assert code == 0
    assert out.splitlines() == [*LINES, "succeeded  tokens_used=19"]


def test_a_stream_that_keeps_ending_without_its_end_event_exits_with_2() -> None:
    api = StubApi(end=None)
    code, out, err = run("logs", JOB_ID, "--follow", api=api)
    assert code == 2
    # Every step once: the tries after the first ask only for what is new.
    assert out.splitlines() == LINES
    assert "ended before the job did" in err
    asked = [r.url.params["after"] for r in api.requests if r.url.path.endswith("/events")]
    assert asked == ["0"] + ["4"] * FOLLOW_ATTEMPTS


def test_a_stream_that_breaks_is_continued_after_the_last_printed_step() -> None:
    """Each connection delivers one step and drops. The last one delivers the end."""

    class Dropping(StubApi):
        def __call__(self, request: httpx2.Request) -> httpx2.Response:
            if request.url.path.endswith("/events"):
                after = int(request.url.params.get("after", "0"))
                self.drop_after = 1 if after < len(STEPS) else None
            return super().__call__(request)

    api = Dropping()
    code, out, err = run("logs", JOB_ID, "--follow", api=api)
    assert (code, err) == (0, "")
    assert out.splitlines() == [*LINES, "succeeded  tokens_used=19"]
    asked = [r.url.params["after"] for r in api.requests if r.url.path.endswith("/events")]
    assert asked == ["0", "1", "2", "3", "4"]


def test_a_connection_that_fails_while_following_is_tried_again_then_given_up() -> None:
    calls = 0

    def refuse(request: httpx2.Request) -> httpx2.Response:
        nonlocal calls
        calls += 1
        raise httpx2.ReadError("connection reset", request=request)

    out, err = io.StringIO(), io.StringIO()
    code = main(
        ["logs", JOB_ID, "--follow"], out=out, err=err, transport=httpx2.MockTransport(refuse)
    )
    assert code == 2
    assert calls == FOLLOW_ATTEMPTS
    assert "the event stream broke" in err.getvalue()


def test_a_reader_that_goes_away_is_not_an_error() -> None:
    """`runtime logs <id> | head`: writing fails once the reader has closed the pipe."""

    class ClosedAfterOneLine(io.StringIO):
        def write(self, text: str) -> int:
            if self.getvalue().count("\n") >= 1:
                raise BrokenPipeError
            return super().write(text)

    out, err = ClosedAfterOneLine(), io.StringIO()
    code = main(["logs", JOB_ID], out=out, err=err, transport=httpx2.MockTransport(StubApi()))
    assert (code, err.getvalue()) == (0, "")
    assert out.getvalue().splitlines() == LINES[:1]


def test_an_api_that_cannot_be_reached_exits_with_2() -> None:
    def refuse(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("connection refused", request=request)

    out, err = io.StringIO(), io.StringIO()
    code = main(["status", JOB_ID], out=out, err=err, transport=httpx2.MockTransport(refuse))
    assert code == 2
    assert "cannot reach the API" in err.getvalue()


def test_a_step_with_unicode_line_separators_is_one_event() -> None:
    """U+2028, U+2029 and U+0085 are line ends to Python, not to an event stream."""
    text = "one\u2028two\u2029three\u0085four"
    tricky = step(1, "tool_result", {"tool_use_id": "t", "content": text, "is_error": False})
    body = (
        f"id: 1\nevent: step\ndata: {json.dumps(tricky, ensure_ascii=False)}\n\n"
        'event: end\ndata: {"status": "succeeded"}\n\n'
    )

    def api(request: httpx2.Request) -> httpx2.Response:
        if request.url.path.endswith("/events"):
            return httpx2.Response(200, headers={"content-type": "text/event-stream"}, text=body)
        return httpx2.Response(200, json=job("succeeded"))

    out, err = io.StringIO(), io.StringIO()
    code = main(["logs", JOB_ID, "--follow"], out=out, err=err, transport=httpx2.MockTransport(api))
    assert (code, err.getvalue()) == (0, "")
    first = out.getvalue().split("\n")[0]
    assert first.startswith("   1  tool_result     ok one")
    assert "four" in first


@pytest.mark.parametrize(
    "events",
    [
        "event: step\ndata: not json\n\n",
        'event: step\ndata: {"seq": 1}\n\n',
        "event: end\ndata: {}\n\n",
        'event: end\ndata: ["succeeded"]\n\n',
        "event: status\ndata: not json\n\n",
        'event: status\ndata: ["needs_approval"]\n\n',
    ],
)
def test_a_stream_with_unexpected_data_exits_with_2_without_a_traceback(events: str) -> None:
    def api(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, headers={"content-type": "text/event-stream"}, text=events)

    out, err = io.StringIO(), io.StringIO()
    code = main(["logs", JOB_ID, "--follow"], out=out, err=err, transport=httpx2.MockTransport(api))
    assert code == 2
    assert err.getvalue().startswith("runtime: unexpected data")
    assert "Traceback" not in err.getvalue()


@pytest.mark.parametrize(
    "response",
    [
        httpx2.Response(200, text="<html>not the API</html>"),
        httpx2.Response(200, json=["a", "list"]),
        httpx2.Response(200, json={"status": "ok"}),
        httpx2.Response(302, headers={"location": "http://elsewhere/"}),
    ],
    ids=["html", "list", "other-object", "redirect"],
)
def test_an_answer_that_is_not_a_job_exits_with_2(response: httpx2.Response) -> None:
    out, err = io.StringIO(), io.StringIO()
    transport = httpx2.MockTransport(lambda request: response)
    code = main(["status", JOB_ID], out=out, err=err, transport=transport)
    assert code == 2
    assert err.getvalue().startswith("runtime: ")


@pytest.mark.parametrize("text", ['{"prompt": NaN}', '{"prompt": "\\ud800"}'])
def test_a_job_file_that_cannot_be_sent_exits_with_2(tmp_path: Path, text: str) -> None:
    path = tmp_path / "job.json"
    path.write_text(text)
    api = StubApi()
    code, out, err = run("submit", str(path), api=api)
    assert (code, out) == (2, "")
    assert err.startswith("runtime: ")


def test_an_api_url_that_is_not_a_url_exits_with_2() -> None:
    out, err = io.StringIO(), io.StringIO()
    code = main(["--api-url", "http://[::1", "status", JOB_ID], out=out, err=err)
    assert code == 2
    assert "cannot reach the API" in err.getvalue()


# Step lines


def test_terminal_control_codes_are_not_printed() -> None:
    hostile = "\x1b[2K\x1b[1Agone\x1b]0;title\x07 done"
    line = format_step(
        step(4, "tool_result", {"tool_use_id": "t", "content": hostile, "is_error": False})
    )
    assert "\x1b" not in line
    assert "\x07" not in line
    assert line == "   4  tool_result     ok ?[2K?[1Agone?]0;title? done"


HOSTILE = "\x1b[2Kgone\x1b]0;title\x07\x9b1A\nnext"


def test_status_does_not_print_terminal_control_codes_from_the_error() -> None:
    # A job's error can quote model or tool text. It is shown whole, on one line.
    error = f"tool failed: {HOSTILE} " + "x" * 300
    code, out, _ = run("status", JOB_ID, api=StubApi(final=job("failed", error=error)))
    assert code == 0
    assert not {"\x1b", "\x07", "\x9b"} & set(out)
    assert out.splitlines()[-1] == (
        "error:        tool failed: ?[2Kgone?]0;title??1A next " + "x" * 300
    )


def test_a_refusal_that_is_not_json_is_shown_without_terminal_control_codes(
    job_file: Path,
) -> None:
    api = StubApi()
    api.submit_response = httpx2.Response(502, text=f"bad gateway {HOSTILE}")
    code, out, err = run("submit", str(job_file), api=api)
    assert (code, out) == (2, "")
    assert err == "runtime: the API answered 502: bad gateway ?[2Kgone?]0;title??1A next\n"


def test_error_and_failed_tool_steps_are_marked() -> None:
    failed = step(
        4, "tool_result", {"tool_use_id": "t", "content": "no such file", "is_error": True}
    )
    assert format_step(failed) == "   4  tool_result     error no such file"
    error = step(5, "error", {"message": "model call failed: 404"})
    assert format_step(error) == "   5  error           model call failed: 404"


def test_a_wait_for_a_busy_provider_says_until_when() -> None:
    waited = step(
        3,
        "status_changed",
        {
            "from": "running",
            "to": "waiting",
            "cause": "provider_busy",
            "not_before": "2026-11-18T15:00:05+00:00",
            "attempt": 1,
        },
    )
    assert format_step(waited) == (
        "   3  status_changed  running -> waiting (provider_busy) until 2026-11-18T15:00:05+00:00"
    )


def test_long_text_is_cut_to_one_short_line() -> None:
    long = step(9, "tool_result", {"tool_use_id": "t", "content": "x" * 500, "is_error": False})
    line = format_step(long)
    assert "\n" not in line
    assert line.endswith("...")
    assert len(line) < 140


@pytest.mark.parametrize(
    "payload",
    [
        {"id": "m", "content": "just a string", "stop_reason": "end_turn", "usage": {}},
        {"id": "m", "content": ["not a block"], "stop_reason": "x", "usage": None},
        {
            "id": "m",
            "content": [{"type": "text"}],
            "stop_reason": "x",
            "usage": {"input_tokens": 1},
        },
        {},
    ],
)
def test_a_step_with_an_unusual_payload_is_printed_as_json(payload: dict[str, Any]) -> None:
    """The worker stores a malformed response as it came. Its log must still print."""
    line = format_step(step(2, "model_response", payload))
    assert line.startswith("   2  model_response")
    assert "\n" not in line
    for kind in ("model_request", "tool_intent", "tool_result", "error"):
        assert format_step(step(3, kind, {"odd": True})).endswith('{"odd": true}')


MARKER = "explanation-marker"


def refused(refusal: Any) -> dict[str, Any]:
    return step(
        2,
        "model_response",
        {
            "id": "msg_1",
            "content": [{"type": "text", "text": "No."}],
            "stop_reason": "refusal",
            "usage": {"input_tokens": 12, "output_tokens": 7},
            "refusal": refusal,
        },
    )


def test_a_refused_step_shows_its_category_and_not_its_explanation() -> None:
    line = format_step(refused({"category": "cyber", "explanation": MARKER}))
    assert line == "   2  model_response  stop_reason=refusal refusal=cyber tokens=12+7 No."


def test_a_refused_step_without_a_category_prints_as_before() -> None:
    line = format_step(refused({"category": None, "explanation": MARKER}))
    assert line == "   2  model_response  stop_reason=refusal tokens=12+7 No."


def test_a_category_is_shown_without_terminal_control_codes() -> None:
    line = format_step(refused({"category": "cy\x1b[31mber\x07\u202e\nx", "explanation": MARKER}))
    assert "refusal=cy?[31mber?? x" in line
    assert "\x1b" not in line and "\x07" not in line and "\u202e" not in line
    assert "\n" not in line


@pytest.mark.parametrize("category", [7, ["cyber"], {"explanation": MARKER}, True])
def test_a_category_that_is_not_text_is_not_shown(category: Any) -> None:
    line = format_step(refused({"category": category, "explanation": MARKER}))
    assert "refusal=" not in line
    assert MARKER not in line


def test_a_long_category_is_cut_on_its_line() -> None:
    line = format_step(refused({"category": "c" * 500, "explanation": MARKER}))
    assert "c" * 101 not in line


@pytest.mark.parametrize(
    "content",
    [[{"type": "text"}], ["not a block"], "just a string"],
    ids=["no text", "not a block", "not a list"],
)
def test_the_json_of_an_unusual_refused_step_leaves_the_explanation_out(content: Any) -> None:
    """Such a step prints as JSON, and the first 100 characters would reach the field."""
    payload = {
        "content": content,
        "refusal": {"category": "cyber", "explanation": MARKER},
    }
    line = format_step(step(2, "model_response", payload))
    assert MARKER not in line
    assert "cyber" in line


def test_a_refused_summary_shows_its_category_and_not_its_explanation() -> None:
    payload = {**refused({"category": "cyber", "explanation": MARKER})["payload"]}
    payload["problem"] = "it stopped with stop_reason refusal"
    line = format_step(step(2, "summary", payload))
    assert line == "   2  summary         stop_reason=refusal refusal=cyber tokens=12+7 No."


def stored_response(stop_reason: Any, input_tokens: Any, output_tokens: Any) -> dict[str, Any]:
    """A response step as an older runtime stored it, before the provider client checked it."""
    return {
        "id": "msg_1",
        "content": [{"type": "text", "text": "Done."}],
        "stop_reason": stop_reason,
        "usage": {"input_tokens": input_tokens, "output_tokens": output_tokens},
    }


@pytest.mark.parametrize("kind", ["model_response", "summary"])
def test_a_stop_reason_and_counts_are_shown_without_terminal_control_codes(kind: str) -> None:
    payload = stored_response(f"end{HOSTILE}", f"1{HOSTILE}", f"2{HOSTILE}")
    line = format_step(step(2, kind, payload))
    assert not {"\x1b", "\x07", "\x9b", "\n"} & set(line)
    shown = "?[2Kgone?]0;title??1A next"
    assert f"stop_reason=end{shown} tokens=1{shown}+2{shown} Done." in line


@pytest.mark.parametrize("kind", ["model_response", "summary"])
@pytest.mark.parametrize("field", ["stop_reason", "input_tokens", "output_tokens"])
def test_a_long_stop_reason_or_count_is_cut_on_its_line(kind: str, field: str) -> None:
    values: dict[str, Any] = {"stop_reason": "end_turn", "input_tokens": 1, "output_tokens": 2}
    values[field] = "x" * 200_000
    line = format_step(step(2, kind, stored_response(**values)))
    assert "x" * cli.PREVIEW not in line
    assert len(line) < 300


def test_a_step_of_a_kind_with_no_line_of_its_own_leaves_the_explanation_out() -> None:
    payload = {"refusal": {"category": "cyber", "explanation": MARKER}}
    line = format_step(step(2, "some_later_kind", payload))
    assert MARKER not in line
    assert "cyber" in line


def test_an_unknown_step_kind_is_still_printed() -> None:
    assert format_step(step(7, "approval_requested", {"why": "rerun"})).startswith(
        "   7  approval_requested"
    )


# The example file


@pytest.mark.parametrize("path", sorted(EXAMPLES.glob("*.json")), ids=lambda p: p.name)
def test_every_example_is_a_valid_submission(path: Path) -> None:
    JobSubmission.model_validate_json(path.read_text())


def test_there_is_a_hello_example() -> None:
    assert (EXAMPLES / "hello.json").is_file()


# approve


def test_approve_posts_the_question_to_the_job_and_prints_its_new_status() -> None:
    api = StubApi()
    code, out, err = run("approve", JOB_ID, "5", api=api)
    assert (code, err) == (0, "")
    assert out == "queued\n"
    assert [(r.method, r.url.path) for r in api.requests] == [("POST", f"/jobs/{JOB_ID}/approve")]
    assert json.loads(api.requests[0].content) == {"question": 5}


def test_an_approval_the_api_refuses_exits_with_2_and_shows_why() -> None:
    api = StubApi()
    api.approve_response = httpx2.Response(
        409, json={"detail": "job is running; only a job that needs approval can be approved"}
    )
    code, out, err = run("approve", JOB_ID, "5", api=api)
    assert (code, out) == (2, "")
    assert "409" in err
    assert "only a job that needs approval" in err


@pytest.mark.parametrize("command", ["approve", "deny"])
def test_an_answer_to_a_question_the_job_no_longer_waits_on_shows_the_open_one(
    command: str,
) -> None:
    api = StubApi()
    refused = httpx2.Response(
        409, json={"detail": "job waits on question 9, not on 5; read question 9 before you"}
    )
    api.approve_response = api.deny_response = refused
    code, out, err = run(command, JOB_ID, "5", api=api)
    assert (code, out) == (2, "")
    assert "waits on question 9, not on 5" in err


@pytest.mark.parametrize("command", ["approve", "deny"])
def test_an_answer_needs_a_job_id(capsys: pytest.CaptureFixture[str], command: str) -> None:
    with pytest.raises(SystemExit) as stopped:
        run(command, "not-a-job-id", "5")
    assert stopped.value.code == 2
    assert "not a job id" in capsys.readouterr().err


@pytest.mark.parametrize("command", ["approve", "deny"])
def test_an_answer_needs_the_question_number(
    capsys: pytest.CaptureFixture[str], command: str
) -> None:
    with pytest.raises(SystemExit) as stopped:
        run(command, JOB_ID)
    assert stopped.value.code == 2
    assert "question" in capsys.readouterr().err


@pytest.mark.parametrize("command", ["approve", "deny"])
@pytest.mark.parametrize("number", ["0", "-1", "x", "1.0", "+5", " 5", "\u0663", "2147483648"])
def test_a_question_number_is_a_positive_whole_number(
    capsys: pytest.CaptureFixture[str], command: str, number: str
) -> None:
    with pytest.raises(SystemExit) as stopped:
        run(command, JOB_ID, number)
    assert stopped.value.code == 2
    assert "not a question number" in capsys.readouterr().err


def test_approval_steps_show_the_call_and_the_reason() -> None:
    asked = step(
        5,
        "approval_requested",
        {
            "tool_use_id": "t1",
            "name": "create_issue",
            "input": {"title": "CI is red"},
            "operation_id": "0190:t1",
            "reason": "the tool is not idempotent and has no check",
        },
    )
    given = step(6, "approval_given", {"tool_use_id": "t1", "operation_id": "0190:t1"})
    assert format_step(asked) == (
        "   5  approval_requested  create_issue:"
        " the tool is not idempotent and has no check (0190:t1)"
    )
    assert format_step(given) == "   6  approval_given  0190:t1"
    denied = step(6, "approval_denied", {"tool_use_id": "t1", "operation_id": "0190:t1"})
    assert format_step(denied) == "   6  approval_denied  0190:t1"


# deny


def test_deny_posts_the_question_to_the_job_and_prints_its_new_status() -> None:
    api = StubApi()
    code, out, err = run("deny", JOB_ID, "5", api=api)
    assert (code, err) == (0, "")
    assert out == "queued\n"
    assert [(r.method, r.url.path) for r in api.requests] == [("POST", f"/jobs/{JOB_ID}/deny")]
    assert json.loads(api.requests[0].content) == {"question": 5}


def test_a_denial_the_api_refuses_exits_with_2_and_shows_why() -> None:
    api = StubApi()
    api.deny_response = httpx2.Response(
        409, json={"detail": "job is running; only a job that needs approval can be denied"}
    )
    code, out, err = run("deny", JOB_ID, "5", api=api)
    assert (code, out) == (2, "")
    assert "409" in err
    assert "only a job that needs approval" in err


def test_a_job_that_waits_without_a_question_in_its_log_says_so(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The question is taken from the stream, then from the steps. Without one
    there is no number to answer with, and no command is printed."""
    monkeypatch.setenv("UV", "/usr/bin/uv")
    api = StubApi(final=job("needs_approval"), end=None)
    api.status = "needs_approval"
    code, out, err = run("logs", JOB_ID, "--follow", api=api)
    assert (code, err) == (3, "")
    assert out.splitlines()[-2:] == [
        "The job waits for a person to decide about a tool call.",
        "Its question is not in the log yet: run `uv run runtime status` again.",
    ]


def test_status_of_a_job_that_waits_names_its_question() -> None:
    api = StubApi(final=job("needs_approval"))
    api.steps = [*STEPS, ASKED]
    code, out, _ = run("status", JOB_ID, api=api)
    assert code == 0
    assert out.splitlines()[-4:] == [
        "  question: 5",
        "  tool:     run_shell",
        f"  input:    {json.dumps(ASKED['payload']['input'])}",
        f"  reason:   {ASKED['payload']['reason']}",
    ]


def test_a_tool_name_or_model_with_control_codes_is_not_printed_raw() -> None:
    """Both come from outside: the model names the tool, the submitter names the model."""
    intent = step(3, "tool_intent", {"tool_use_id": "t", "name": "read\x1b[2Jfile", "input": {}})
    request = step(1, "model_request", {"model": "m\x1b]0;x\x07", "max_tokens": 1, "messages": 1})
    for line in (format_step(intent), format_step(request)):
        assert "\x1b" not in line
        assert "\x07" not in line


# The answer


def answered(*blocks: dict[str, Any], stop_reason: str = "end_turn") -> dict[str, Any]:
    return step(
        9,
        "model_response",
        {
            "id": "msg_2",
            "content": list(blocks),
            "stop_reason": stop_reason,
            "usage": {"input_tokens": 30, "output_tokens": 400},
        },
    )


def test_answer_prints_the_last_model_text_in_full() -> None:
    """Longer than a step line shows, with its line breaks. Earlier model text is not the answer."""
    text = "Summary:\n\n" + "word " * 100 + "\n\t- end of the answer"
    assert len(text) > cli.PREVIEW
    api = StubApi()
    api.steps = [*STEPS, answered({"type": "text", "text": text})]
    code, out, err = run("answer", JOB_ID, api=api)
    assert (code, err) == (0, "")
    assert out == text + "\n"


def test_answer_joins_the_text_blocks_and_leaves_out_the_rest() -> None:
    api = StubApi()
    api.steps = [
        *STEPS,
        answered(
            {"type": "thinking", "thinking": "hidden", "signature": "s"},
            {"type": "text", "text": "first"},
            {"type": "text", "text": "second"},
        ),
    ]
    code, out, _ = run("answer", JOB_ID, api=api)
    assert (code, out) == (0, "first\nsecond\n")


def test_answer_does_not_print_terminal_control_codes() -> None:
    """The model writes the answer, and it can quote a target. A carriage
    return would let it write over a line already printed."""
    api = StubApi()
    api.steps = [*STEPS, answered({"type": "text", "text": f"ok\rfake {HOSTILE}"})]
    code, out, _ = run("answer", JOB_ID, api=api)
    assert code == 0
    assert out == "ok?fake ?[2Kgone?]0;title??1A\nnext\n"


@pytest.mark.parametrize(
    "status", ["queued", "waiting", "running", "needs_approval", "failed", "cancelled"]
)
def test_a_job_that_has_not_succeeded_has_no_answer(status: str) -> None:
    api = StubApi(final=job(status))
    code, out, err = run("answer", JOB_ID, api=api)
    assert (code, out) == (2, "")
    assert err == f"runtime: the job is {status}: only a succeeded job has an answer\n"
    # The steps are not read.
    assert not [r for r in api.requests if r.url.path.endswith("/steps")]


@pytest.mark.parametrize(
    ("steps", "message"),
    [
        ([], "the job's log has no model response"),
        ([answered()], "the job's last model response has no text"),
        ([answered({"type": "text", "text": ""})], "the job's last model response has no text"),
        (
            [step(2, "model_response", {"content": "a string"})],
            "the job's last model response has no text",
        ),
    ],
)
def test_a_log_without_answer_text_says_so(steps: list[dict[str, Any]], message: str) -> None:
    api = StubApi()
    api.steps = steps
    code, out, err = run("answer", JOB_ID, api=api)
    assert (code, out, err) == (2, "", f"runtime: {message}\n")


def test_answer_of_an_unknown_job_exits_with_2() -> None:
    code, out, err = run("answer", "01a1d655-88bd-7468-afc4-000000000000")
    assert (code, out, err) == (2, "", "runtime: job not found\n")


def test_cancel_posts_to_the_job_and_prints_its_new_status() -> None:
    api = StubApi()
    code, out, err = run("cancel", JOB_ID, api=api)
    assert (code, err) == (0, "")
    assert out == "cancelled\n"
    assert [(r.method, r.url.path) for r in api.requests] == [("POST", f"/jobs/{JOB_ID}/cancel")]


def test_cancel_of_a_running_job_says_its_worker_stops_it() -> None:
    api = StubApi()
    api.cancel_response = httpx2.Response(202, json=job("running"))
    code, out, err = run("cancel", JOB_ID, api=api)
    assert (code, err) == (0, "")
    assert out == "running; cancel requested, its worker stops it\n"


def test_a_cancel_the_api_refuses_exits_with_2_and_shows_why() -> None:
    api = StubApi()
    api.cancel_response = httpx2.Response(
        409, json={"detail": "job is succeeded; it cannot be cancelled"}
    )
    code, out, err = run("cancel", JOB_ID, api=api)
    assert (code, out) == (2, "")
    assert "cannot be cancelled" in err


# `runtime verify` reads the database; only its arguments are checked here.
# The integration tests run it against Postgres.


@pytest.mark.parametrize(
    "args",
    [["verify"], ["verify", "--all", JOB_ID], ["verify", "not-an-id"]],
)
def test_verify_takes_job_ids_or_all(args: list[str]) -> None:
    with pytest.raises(SystemExit) as stopped:
        build_parser().parse_args(args)
    assert stopped.value.code == 2


def test_verify_reads_its_database_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RUNTIME_DATABASE_URL", "postgresql://u@db/x")
    args = build_parser().parse_args(["verify", JOB_ID, JOB_ID])
    assert (args.database_url, args.job_ids, args.all) == (
        "postgresql://u@db/x",
        [JOB_ID, JOB_ID],
        False,
    )


def test_verify_defaults_to_the_stacks_app_role(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RUNTIME_DATABASE_URL", raising=False)
    args = build_parser().parse_args(["verify", "--all"])
    assert args.database_url.startswith("postgresql://runtime_app:")
    assert args.all


@pytest.mark.parametrize(
    "url",
    [
        # No host: the password sits where the port goes.
        "postgresql://runtime_app:not-the-password-x9/runtime",
        # A password with "@" and ":" that is not percent-encoded.
        "postgresql://runtime_app:p@ss:not-the-password-x9@127.0.0.1:5432/runtime",
    ],
    ids=["no host", "password not encoded"],
)
def test_verify_prints_no_part_of_a_url_it_cannot_read(url: str) -> None:
    """The library's own error repeats the port text, which can be the password."""
    out, err = io.StringIO(), io.StringIO()
    assert main(["verify", "--database-url", url, "--all"], out=out, err=err) == 2
    assert err.getvalue() == "runtime: cannot check: the database URL cannot be read\n"
    assert "x9" not in out.getvalue() + err.getvalue()


def test_verify_reports_a_url_parameter_the_driver_refuses_as_cannot_check() -> None:
    """Not a traceback, and not exit 1: that status means a mismatch was found."""
    out, err = io.StringIO(), io.StringIO()
    url = "postgresql://runtime_app:not-the-password-x9@127.0.0.1:9/runtime?command_timeout=soon"
    assert main(["verify", "--database-url", url, "--all"], out=out, err=err) == 2
    assert err.getvalue().startswith("runtime: cannot check the database: ")
    assert "x9" not in out.getvalue() + err.getvalue()


# list

OTHER_ID = "01a1d655-88bd-7468-afc4-5ca3a1947905"


def summary(
    job_id: str = JOB_ID,
    status: str = "succeeded",
    question: dict[str, Any] | None = None,
    **fields: Any,
) -> dict[str, Any]:
    return {
        "id": job_id,
        "status": status,
        "kind": "agent",
        "token_budget": 1000,
        "tokens_used": 19,
        "deadline": "2026-11-13T20:00:00Z",
        "error": None,
        "created_at": "2026-11-13T19:00:00Z",
        "question": question,
        **fields,
    }


def test_list_prints_one_line_per_job_in_the_order_the_api_gave() -> None:
    api = StubApi()
    api.jobs = [summary(), summary(OTHER_ID, "failed", tokens_used=0, error="boom")]
    code, out, err = run("list", api=api)
    assert (code, err) == (0, "")
    assert out.splitlines() == [
        f"{JOB_ID}  succeeded       2026-11-13T19:00:00Z  tokens 19/1000  agent",
        f"{OTHER_ID}  failed          2026-11-13T19:00:00Z  tokens 0/1000  agent",
    ]
    (request,) = api.requests
    # The page size is always sent: a full page is how the command knows to say more.
    assert (request.method, request.url.path, dict(request.url.params)) == (
        "GET",
        "/jobs",
        {"limit": "50"},
    )


def test_list_shows_each_job_s_kind() -> None:
    api = StubApi()
    api.jobs = [summary(kind="claude_code", status="queued")]
    code, out, _ = run("list", api=api)
    assert code == 0
    assert out.splitlines() == [
        f"{JOB_ID}  queued          2026-11-13T19:00:00Z  tokens 19/1000  claude_code"
    ]


def test_list_sends_status_limit_and_before() -> None:
    api = StubApi()
    code, _, _ = run(
        "list", "--status", "needs_approval", "--limit", "200", "--before", OTHER_ID, api=api
    )
    assert code == 0
    (request,) = api.requests
    assert dict(request.url.params) == {
        "status": "needs_approval",
        "limit": "200",
        "before": OTHER_ID,
    }


def test_a_waiting_job_is_listed_with_its_question_under_it() -> None:
    api = StubApi()
    question = {"seq": 5, "tool": "run_shell", "reason": "the spec asks before this tool runs"}
    api.jobs = [summary(status="needs_approval", question=question)]
    code, out, _ = run("list", "--status", "needs_approval", api=api)
    assert code == 0
    assert out.splitlines() == [
        f"{JOB_ID}  needs_approval  2026-11-13T19:00:00Z  tokens 19/1000  agent",
        "    question 5: run_shell: the spec asks before this tool runs",
    ]


def test_a_waiting_job_whose_question_is_not_in_the_log_yet_says_so() -> None:
    api = StubApi()
    api.jobs = [summary(status="needs_approval")]
    _, out, _ = run("list", api=api)
    assert out.splitlines()[1] == "    question: not in the log yet"


def test_text_from_the_api_cannot_reach_the_terminal_as_control_codes() -> None:
    hostile = "a\nb\x1b[2J\u202e\x07" + "x" * 300
    api = StubApi()
    api.jobs = [
        summary(
            job_id=hostile,
            status=hostile,
            kind=hostile,
            created_at=hostile,
            error=hostile,
            question={"seq": 5, "tool": hostile, "reason": hostile},
        )
    ]
    code, out, _ = run("list", api=api)
    assert code == 0
    lines = out.splitlines()
    assert len(lines) == 2
    assert all(char.isprintable() for line in lines for char in line)
    # The reason is cut: the list is a glance, `runtime status` reads the job.
    assert len(lines[1]) < 300


def test_a_full_page_says_how_to_read_the_older_jobs() -> None:
    api = StubApi()
    api.jobs = [summary(), summary(OTHER_ID)]
    code, out, err = run("list", "--limit", "2", api=api)
    assert code == 0
    assert len(out.splitlines()) == 2
    # Not a command line to copy: how the CLI is started depends on the install.
    assert err == f"More jobs may be older. Add --before {OTHER_ID} to read them.\n"


def test_a_full_page_whose_last_id_is_not_a_uuid_prints_no_hint() -> None:
    """The hint is text a user pastes into a shell: only a job id goes in it."""
    api = StubApi()
    api.jobs = [summary(), summary(job_id="x; rm -rf ~")]
    code, _, err = run("list", "--limit", "2", api=api)
    assert code == 2
    assert "rm -rf" not in err
    assert err.startswith("runtime: unexpected data: ValueError")


def test_a_page_that_is_not_full_is_the_last_and_says_nothing_more() -> None:
    api = StubApi()
    api.jobs = [summary()]
    assert run("list", "--limit", "2", api=api)[2] == ""
    api.jobs = []
    assert run("list", api=api) == (0, "", "")


# The answer of a `claude_code` job


def claude_code_job(status: str = "succeeded") -> dict[str, Any]:
    return {**job(status), "kind": "claude_code"}


def ended(seq: int, result: Any) -> dict[str, Any]:
    payload = {"container": "c", "ended": "finished", "exit_code": 0, "result": result}
    return step(seq, "container_ended", payload)


def test_a_claude_code_answer_is_the_last_claims_result_not_a_model_response() -> None:
    """Its model responses include side calls, and an error response has no content."""
    api = StubApi(final=claude_code_job())
    api.steps = [
        ended(1, "an earlier claim's text"),
        step(2, "model_response", {"request": 1, "status": 529, "tokens": 0}),
        answered({"type": "text", "text": "a side call's text"}),
        ended(10, "The build passed.\nAll done."),
    ]
    code, out, err = run("answer", JOB_ID, api=api)
    assert (code, err) == (0, "")
    assert out == "The build passed.\nAll done.\n"


@pytest.mark.parametrize("steps", [[], [ended(1, None)], [ended(1, "")]])
def test_a_claude_code_job_without_a_result_says_so(steps: list[dict[str, Any]]) -> None:
    api = StubApi(final=claude_code_job())
    api.steps = steps
    code, out, err = run("answer", JOB_ID, api=api)
    assert (code, out, err) == (2, "", "runtime: the job's log has no result of the coding agent\n")


@pytest.mark.parametrize("field", ["seq", "kind", "messages", "status", "tokens_used"])
def test_follow_fields_are_printed_as_short_single_lines(field: str) -> None:
    value = "a\x07" + "b" * cli.PREVIEW
    expected = "a?" + "b" * (cli.PREVIEW - 5) + "..."
    final = job("succeeded")
    event = step(1, "model_request", {"model": "m", "messages": 1})
    end = "succeeded"
    if field == "status":
        end = value
    elif field == "tokens_used":
        final[field] = value
    elif field == "messages":
        event["payload"][field] = value
    else:
        event[field] = value
    if field in ("status", "tokens_used"):
        api = StubApi(final=final, end=end)
        code, out, err = run("logs", JOB_ID, "--follow", api=api)
        assert (code, err) == (int(field == "status"), "")
    else:
        out = format_step(event)
    assert expected in out
    assert value not in out


def test_follow_displays_a_numeric_end_status() -> None:
    api = StubApi()
    api.end = json.loads("12")
    code, out, err = run("logs", JOB_ID, "--follow", api=api)
    assert (code, err) == (1, "")
    assert out.splitlines()[-1] == "12  tokens_used=19"


def test_waiting_status_without_a_question_prints_only_job_fields() -> None:
    api = StubApi(final=job("needs_approval"))
    code, out, err = run("status", JOB_ID, api=api)
    assert (code, err) == (0, "")
    assert "needs_approval" in out
    assert "question" not in out


def test_waiting_status_json_reads_only_the_job() -> None:
    api = StubApi(final=job("needs_approval"))
    code, out, err = run("status", JOB_ID, "--json", api=api)
    assert (code, err) == (0, "")
    assert json.loads(out) == api.final
    assert [request.url.path for request in api.requests] == [f"/jobs/{JOB_ID}"]
