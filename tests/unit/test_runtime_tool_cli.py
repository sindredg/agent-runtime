"""The CLI of the runtime tools (`skills/runtime-tools/runtime-tool.pl`), against a stand-in.

The stand-in is an HTTP server in a thread of the test that records each
request and gives a set answer. The CLI runs under the host's perl, as the
coding agent's image runs it under perl-base.
"""

import json
import subprocess
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

CLI = Path(__file__).resolve().parents[2] / "skills" / "runtime-tools" / "runtime-tool.pl"
TOKEN = "a-claims-token"  # noqa: S105 - made up


@dataclass
class Seen:
    method: str
    path: str
    headers: dict[str, str]
    body: bytes


@dataclass
class Stand:
    """The stand-in: the answer it gives, and the requests it got."""

    status: int = 200
    answer: bytes = b'{"content": "done", "is_error": false}'
    # Set: the server holds its answer until the test ends.
    hang: threading.Event | None = None
    # Bytes the content-length claims beyond the answer sent: a cut answer.
    missing: int = 0
    seen: list[Seen] = field(default_factory=list)
    url: str = ""


@pytest.fixture
def stand() -> Iterator[Stand]:
    found = Stand()

    class Handler(BaseHTTPRequestHandler):
        def _serve(self) -> None:
            length = int(self.headers.get("content-length") or 0)
            body = self.rfile.read(length)
            headers = {name.lower(): value for name, value in self.headers.items()}
            found.seen.append(Seen(self.command, self.path, headers, body))
            if found.hang is not None:
                # The CLI has given up by the time this ends: nothing is sent.
                found.hang.wait(10)
                return
            self.send_response(found.status)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(found.answer) + found.missing))
            self.end_headers()
            self.wfile.write(found.answer)

        do_GET = _serve
        do_POST = _serve

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    serving = threading.Thread(target=server.serve_forever, daemon=True)
    serving.start()
    found.url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        yield found
    finally:
        if found.hang is not None:
            found.hang.set()
        server.shutdown()
        server.server_close()


def cli(
    stand: Stand,
    *args: str,
    stdin: bytes = b"",
    env: dict[str, str] | None = None,
    path: Path = CLI,
) -> subprocess.CompletedProcess[bytes]:
    environment = {"ANTHROPIC_BASE_URL": stand.url, "ANTHROPIC_API_KEY": TOKEN}
    return subprocess.run(  # noqa: S603 - a fixed program and the test's own arguments
        ["perl", str(path), *args],  # noqa: S607 - perl from PATH, as in the image
        input=stdin,
        capture_output=True,
        env=environment if env is None else env,
        timeout=30,
        check=False,
    )


def test_a_call_posts_the_input_as_its_bytes_and_prints_the_result(stand: Stand) -> None:
    sent = '{"title": "Build fails é漢", "body": "line\\nline"}'.encode()
    stand.answer = json.dumps({"content": "created é漢 \U0001f600\nok", "is_error": False}).encode()

    ran = cli(stand, "create_issue", stdin=sent)

    assert ran.returncode == 0, ran.stderr
    assert ran.stdout.decode("utf-8") == "created é漢 \U0001f600\nok\n"
    (seen,) = stand.seen
    assert (seen.method, seen.path, seen.body) == ("POST", "/v1/runtime/tools/create_issue", sent)
    assert seen.headers["authorization"] == f"Bearer {TOKEN}"
    assert seen.headers["content-length"] == str(len(sent))


def test_an_error_result_exits_1_with_its_text(stand: Stand) -> None:
    stand.answer = json.dumps({"content": "the tool failed", "is_error": True}).encode()

    ran = cli(stand, "create_issue", stdin=b"{}")

    assert (ran.returncode, ran.stdout) == (1, b"the tool failed\n")


def test_a_refusal_exits_2_with_its_status_and_message(stand: Stand) -> None:
    stand.status = 401
    stand.answer = (
        b'{"type": "error", "error": {"type": "authentication_error", "message": "unknown key"}}'
    )

    ran = cli(stand, "create_issue", stdin=b"{}")

    assert ran.returncode == 2
    assert ran.stdout == b""
    assert ran.stderr == b"runtime-tool: status 401: unknown key\n"


def test_list_gets_the_tools_and_prints_them(stand: Stand) -> None:
    stand.answer = b'[{"name": "create_issue"}]'

    ran = cli(stand, "list")

    assert (ran.returncode, ran.stdout) == (0, b'[{"name": "create_issue"}]\n')
    (seen,) = stand.seen
    assert (seen.method, seen.path) == ("GET", "/v1/runtime/tools")


@pytest.mark.parametrize("args", [(), ("Bad-Name",), ("a b",), ("note", "more")])
def test_a_bad_command_line_exits_2_and_sends_nothing(stand: Stand, args: tuple[str, ...]) -> None:
    ran = cli(stand, *args, stdin=b"{}")

    assert ran.returncode == 2
    assert stand.seen == []


@pytest.mark.parametrize(
    "env",
    [{}, {"ANTHROPIC_BASE_URL": "https://worker:8081", "ANTHROPIC_API_KEY": TOKEN}],
)
def test_without_the_workers_address_or_token_it_exits_2(stand: Stand, env: dict[str, str]) -> None:
    ran = cli(stand, "note", stdin=b"{}", env=env)

    assert ran.returncode == 2
    assert stand.seen == []


def test_an_answer_that_is_not_a_result_exits_2(stand: Stand) -> None:
    stand.answer = b"not a result"

    ran = cli(stand, "note", stdin=b"{}")

    assert (ran.returncode, ran.stderr) == (2, b"runtime-tool: the answer is not a result\n")


def test_it_gives_up_at_its_limit(stand: Stand, tmp_path: Path) -> None:
    """The limit of a copy set to 1 s: the 110 s of the real one is too long for a test."""
    text = CLI.read_text()
    assert "my $LIMIT = 110;" in text
    short = tmp_path / "runtime-tool.pl"
    short.write_text(text.replace("my $LIMIT = 110;", "my $LIMIT = 1;"))
    stand.hang = threading.Event()

    ran = cli(stand, "note", stdin=b"{}", path=short)

    assert (ran.returncode, ran.stderr) == (2, b"runtime-tool: no answer within 1 s\n")


def test_an_answer_shorter_than_its_length_exits_2(stand: Stand) -> None:
    stand.answer = b'[{"name": "create_issue"}]'
    stand.missing = 50

    ran = cli(stand, "list")

    assert (ran.returncode, ran.stdout) == (2, b"")
    assert ran.stderr == b"runtime-tool: the answer was cut short\n"


def test_an_input_over_64_kib_is_not_sent(stand: Stand) -> None:
    ran = cli(stand, "note", stdin=b"x" * (64 * 1024 + 1))

    assert ran.returncode == 2
    assert ran.stderr == b"runtime-tool: the input is over 64 KiB (65536 bytes): not sent\n"
    assert stand.seen == []


def test_an_input_of_64_kib_is_sent(stand: Stand) -> None:
    sent = b"x" * (64 * 1024)

    ran = cli(stand, "note", stdin=sent)

    assert ran.returncode == 0, ran.stderr
    (seen,) = stand.seen
    assert seen.body == sent
