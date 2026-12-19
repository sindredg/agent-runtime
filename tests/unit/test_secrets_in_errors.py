"""No secret, or text typed in the wrong place, is repeated in an error or a repr (issue 129).

Each test puts a marker where a secret could stand and checks that the error
text does not carry it.
"""

import asyncio
import contextlib
import io
import logging
import socketserver
import struct
import threading
from collections.abc import AsyncIterator, Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from asyncpg import InvalidPasswordError, PostgresError
from asyncpg.exceptions import InterfaceError, InternalClientError, ProtocolError

from runtime import verify as verify_module
from runtime.cli import build_parser, main
from runtime.config import ApiConfig, ConfigError, ProviderConfig, WorkerConfig
from runtime.store import migrate, roles
from runtime.store.engine import DatabaseUrlError, create_engine, sqlalchemy_url
from runtime.store.roles import wait_for_app_role
from runtime.tools.trackers import _issue
from runtime.verify import TEXT_LIMIT, _reason

SECRET = "s3cret-marker"  # noqa: S105 - a marker, not a secret
# ESC, BEL and U+009B: a terminal acts on each.
CONTROL = "\x1b[2J\x07\x9b"
# What a worker needs to start, without a tracker.
WORKER_ENV = {"DATABASE_URL": "x", "MODEL": "m", "ANTHROPIC_API_KEY": "k"}


@pytest.mark.parametrize(
    "value", [f"http://tracker:8000/?token={SECRET}", f"http://tracker:8000/#{SECRET}"]
)
def test_a_refused_tracker_url_is_not_repeated(value: str) -> None:
    with pytest.raises(ConfigError) as refused:
        WorkerConfig.from_env({**WORKER_ENV, "TRACKER_URL": value})
    assert "TRACKER_URL" in str(refused.value)
    assert SECRET not in str(refused.value)


@pytest.mark.parametrize("command", [["status"], ["approve"], ["cancel"]])
def test_a_rejected_job_id_is_not_repeated(
    capsys: pytest.CaptureFixture[str], command: list[str]
) -> None:
    typed = f"postgresql://runtime:{SECRET}@127.0.0.1/runtime"
    extra = ["5"] if command == ["approve"] else []
    with pytest.raises(SystemExit):
        build_parser().parse_args([*command, typed, *extra])
    err = capsys.readouterr().err
    assert "not a job id" in err
    assert SECRET not in err


def test_a_rejected_question_number_is_not_repeated(capsys: pytest.CaptureFixture[str]) -> None:
    job = "01a1d655-88bd-7468-afc4-5ca3a1947906"
    with pytest.raises(SystemExit):
        build_parser().parse_args(["approve", job, SECRET])
    err = capsys.readouterr().err
    assert "not a question number" in err
    assert SECRET not in err


def test_the_configs_leave_the_key_and_the_database_url_out_of_their_repr() -> None:
    provider = ProviderConfig(api_key=SECRET, base_url=None, model="m", max_tokens=1)
    assert SECRET not in repr(provider)
    database_url = f"postgresql://runtime_app:{SECRET}@postgres/runtime"
    worker = WorkerConfig.from_env({**WORKER_ENV, "DATABASE_URL": database_url})
    assert SECRET not in repr(worker)
    api = ApiConfig.from_env({"DATABASE_URL": database_url})
    assert SECRET not in repr(api)


def test_an_engine_can_hide_bound_parameters_from_its_errors() -> None:
    hidden = create_engine("postgresql://u:p@127.0.0.1:9/none", hide_parameters=True)
    shown = create_engine("postgresql://u:p@127.0.0.1:9/none")
    assert hidden.sync_engine.hide_parameters is True
    assert shown.sync_engine.hide_parameters is False


@pytest.mark.parametrize(
    "password", [f"a@{SECRET}:x", f"{SECRET}@x:y", f"x:{SECRET}@y:1z"], ids=["1", "2", "3"]
)
def test_a_database_url_that_does_not_parse_is_not_repeated(password: str) -> None:
    url = f"postgresql://runtime:{password}@postgres:5432/runtime"
    with pytest.raises(DatabaseUrlError) as refused:
        sqlalchemy_url(url)
    assert SECRET not in str(refused.value)
    assert refused.value.__cause__ is None
    assert refused.value.__suppress_context__ is True


@pytest.mark.parametrize("key", ["port", "prepared_statement_cache_size"])
def test_a_query_value_the_engine_cannot_read_is_not_repeated(key: str) -> None:
    """The password `x@127.0.0.1:9?<key>=<marker>` was not URL-encoded: its tail is the value."""
    url = f"postgresql://runtime:x@127.0.0.1:9?{key}={SECRET}@127.0.0.1:9/runtime"
    with pytest.raises(DatabaseUrlError) as refused:
        create_engine(url)
    assert "query value" in str(refused.value)
    assert SECRET not in str(refused.value)
    assert refused.value.__cause__ is None
    assert refused.value.__suppress_context__ is True


def test_a_query_key_the_driver_refuses_ends_the_start_check(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A password such as `x@y?name=v` parses, and asyncpg refuses the key `name`."""
    engine = create_engine(f"postgresql://runtime:x@127.0.0.1:9/runtime?{SECRET}=1")

    async def check() -> Any:
        # Without the fix the check tries again forever: the bound makes that a failure.
        return await asyncio.wait_for(
            wait_for_app_role(engine, asyncio.Event(), retry_seconds=0.01), 5
        )

    with pytest.raises(DatabaseUrlError) as refused:
        asyncio.run(check())
    assert SECRET not in str(refused.value)
    assert SECRET not in caplog.text


def test_a_created_issue_needs_no_title_in_the_trackers_answer() -> None:
    assert _issue({"number": 7}, "number").number == 7


def test_migrate_hides_the_password_it_binds(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    class Stop(Exception):
        pass

    def engine(url: str, **options: Any) -> Any:
        seen.update(options)
        raise Stop

    monkeypatch.setattr(migrate, "create_engine", engine)
    with pytest.raises(Stop):
        asyncio.run(migrate._allow_login("postgresql://owner:x@postgres/runtime", SECRET))
    assert seen == {"hide_parameters": True}


@pytest.mark.parametrize(
    "argv",
    [
        ["verify", "--all", f"--database_url=postgresql://runtime:{SECRET}@h/runtime"],
        ["--database-url", f"postgresql://runtime:{SECRET}@h/runtime", "verify", "--all"],
        [f"postgresql://runtime:{SECRET}@h/runtime"],
        ["status", "01a1d655-88bd-7468-afc4-5ca3a1947906", SECRET],
        ["status", "01a1d655-88bd-7468-afc4-5ca3a1947906", f"--json={SECRET}"],
    ],
    ids=["unknown-option", "option-before-command", "url-as-command", "extra-argument", "flag"],
)
def test_a_refused_argument_is_not_repeated(
    capsys: pytest.CaptureFixture[str], argv: list[str]
) -> None:
    with pytest.raises(SystemExit) as stopped:
        build_parser().parse_args(argv)
    assert stopped.value.code == 2
    err = capsys.readouterr().err
    assert "usage:" in err
    assert SECRET not in err


@pytest.mark.parametrize("kind", [TypeError, ValueError])
def test_an_error_of_the_start_checks_queries_is_tried_again_and_named(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, kind: type[Exception]
) -> None:
    """Only the driver's refusal of the URL, before it connects, ends the check."""
    stop = asyncio.Event()

    class Engine:
        @contextlib.asynccontextmanager
        async def connect(self) -> AsyncIterator[None]:
            yield None

    async def broken(conn: Any) -> None:
        stop.set()
        raise kind(f"unexpected keyword argument {SECRET}")

    monkeypatch.setattr(roles, "check_app_role", broken)
    started = asyncio.run(wait_for_app_role(Engine(), stop, retry_seconds=0.01))  # type: ignore[arg-type]
    assert started is False
    (record,) = [r for r in caplog.records if "trying again" in r.getMessage()]
    assert record.__dict__["error"] == kind.__name__
    assert record.exc_info is None
    assert SECRET not in caplog.text


def test_a_query_value_the_driver_refuses_ends_the_start_check(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The password `x@127.0.0.1:9?command_timeout=<marker>` was not URL-encoded."""
    url = f"postgresql://runtime:x@127.0.0.1:9?command_timeout={SECRET}@127.0.0.1:9/runtime"
    engine = create_engine(url)

    async def check() -> Any:
        # Without the fix the check tries again forever: the bound makes that a failure.
        return await asyncio.wait_for(
            wait_for_app_role(engine, asyncio.Event(), retry_seconds=0.01), 5
        )

    with pytest.raises(DatabaseUrlError) as refused:
        asyncio.run(check())
    assert "query value" in str(refused.value)
    assert SECRET not in str(refused.value)
    assert refused.value.__suppress_context__ is True
    assert SECRET not in caplog.text


class StopAt(logging.Handler):
    """Sets `stop` at the first record it is handed."""

    def __init__(self, stop: asyncio.Event) -> None:
        super().__init__()
        self.stop = stop

    def emit(self, record: logging.LogRecord) -> None:
        self.stop.set()


def test_the_start_check_names_a_refused_login_without_the_servers_text(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The server's refusal names the user, here the marker, and is tried again."""
    stop = asyncio.Event()
    stopper = StopAt(stop)
    logging.getLogger(roles.__name__).addHandler(stopper)
    try:
        with refusing_server("28P01") as (port, users):
            engine = create_engine(f"postgresql://{SECRET}:x@127.0.0.1:{port}/runtime")

            async def check() -> bool:
                try:
                    return await asyncio.wait_for(wait_for_app_role(engine, stop, 0.01), 5)
                finally:
                    await engine.dispose()

            started = asyncio.run(check())
    finally:
        logging.getLogger(roles.__name__).removeHandler(stopper)
    assert started is False
    assert users == [SECRET]
    (record,) = [r for r in caplog.records if "trying again" in r.getMessage()]
    assert record.exc_info is None
    assert record.__dict__["error"].endswith("SQLSTATE 28P01")
    assert SECRET not in caplog.text


@pytest.mark.parametrize("quote", ["'", '"'])
@pytest.mark.parametrize(
    "argv",
    [
        ["--database-url", "postgresql://u:{secret}@h/db", "verify", "--all"],
        ["verify", "--all=postgresql://u:{secret}@h/db"],
        ["status", "--json={secret}", "01a1d655-88bd-7468-afc4-5ca3a1947906"],
    ],
    ids=["option-before-command", "flag-with-value", "status-flag"],
)
def test_a_refused_argument_with_a_quote_in_it_is_not_repeated(
    capsys: pytest.CaptureFixture[str], argv: list[str], quote: str
) -> None:
    """repr() quotes a value that holds a single quote with double quotes."""
    secret = f"{SECRET}{quote}tail"
    with pytest.raises(SystemExit):
        build_parser().parse_args([part.format(secret=secret) for part in argv])
    assert SECRET not in capsys.readouterr().err


def test_verify_does_not_name_a_query_key_the_driver_refuses() -> None:
    out, err = io.StringIO(), io.StringIO()
    url = f"postgresql://runtime:x@127.0.0.1:9/runtime?{SECRET}=tail"
    assert main(["verify", "--database-url", url, "--all"], out=out, err=err) == 2
    assert err.getvalue().startswith("runtime: cannot check the database: TypeError")
    assert SECRET not in out.getvalue() + err.getvalue()


@pytest.mark.parametrize(
    "key", ["command_timeout", "target_session_attrs", "gsslib", "record_class"]
)
def test_verify_does_not_repeat_a_query_value_the_driver_refuses(key: str) -> None:
    """The password `x@127.0.0.1:9?<key>=<marker>` was not URL-encoded: its tail is the value."""
    out, err = io.StringIO(), io.StringIO()
    url = f"postgresql://runtime:x@127.0.0.1:9?{key}={SECRET}@127.0.0.1:9/runtime"
    assert main(["verify", "--database-url", url, "--all"], out=out, err=err) == 2
    assert err.getvalue().startswith("runtime: cannot check the database: ")
    assert err.getvalue().endswith(": its text is not shown, as it can repeat a part of the URL\n")
    assert SECRET not in out.getvalue() + err.getvalue()


def test_verify_reports_a_loop_parameter_as_cannot_check() -> None:
    """asyncpg takes `loop=` as its event loop and fails with AttributeError."""
    out, err = io.StringIO(), io.StringIO()
    url = f"postgresql://runtime:x@127.0.0.1:9?loop={SECRET}@127.0.0.1:9/runtime"
    assert main(["verify", "--database-url", url, "--all"], out=out, err=err) == 2
    assert err.getvalue() == (
        "runtime: cannot check the database:"
        " DatabaseUrlError: the URL has a query parameter the driver cannot use\n"
    )
    assert SECRET not in out.getvalue()


def test_verify_still_says_why_it_cannot_connect() -> None:
    """A network error keeps its text, an error the server sent its class and SQLSTATE."""
    out, err = io.StringIO(), io.StringIO()
    url = "postgresql://runtime:x@127.0.0.1:9/runtime"
    assert main(["verify", "--database-url", url, "--all"], out=out, err=err) == 2
    # The class only: the errno and its text differ from one system to another.
    assert "ConnectionRefusedError" in err.getvalue()
    refused = InvalidPasswordError('password authentication failed for user "runtime"')
    assert _reason(refused) == "InvalidPasswordError (28P01)"


@pytest.mark.parametrize("kind", [ConnectionRefusedError, DatabaseUrlError])
def test_verify_shows_the_text_it_keeps_on_one_short_line(kind: type[Exception]) -> None:
    """A network error and the URL check's own error keep their text, filtered and cut."""
    line = _reason(kind(f"refused{CONTROL}1A {'A' * 5000}"))
    assert line.startswith(f"{kind.__name__}: refused?[2J??1A AAA")
    assert line.endswith("...")
    assert len(line) == len(f"{kind.__name__}: ") + TEXT_LIMIT
    assert line.isprintable()


def test_verify_shows_no_text_of_an_error_the_server_sent() -> None:
    """Built as the driver builds it from the server's fields: each one is the server's text."""
    refused = PostgresError.new(
        {
            "S": "FATAL",
            "C": "28P01",
            "M": f'password authentication failed for user "{SECRET}"{CONTROL}{"A" * 5000}',
            "D": f"{SECRET}{CONTROL}",
            "H": f"{SECRET}{CONTROL}",
        }
    )
    assert _reason(refused) == "InvalidPasswordError (28P01)"


# The requests for TLS and for GSS encryption that a client sends before its login.
ENCRYPTION_REQUESTS = {80877103, 80877104}


@contextlib.contextmanager
def refusing_server(state: str) -> Iterator[tuple[int, list[str]]]:
    """A stand-in for Postgres on a loopback port that refuses every login with `state`.

    As Postgres does, its refusal names the user of the login, here followed
    by control codes and 5 kB. It answers no to TLS and GSS, so the client
    goes on in plain text. Yields the port and the users it was sent.
    """
    users: list[str] = []

    class Refuse(socketserver.StreamRequestHandler):
        def handle(self) -> None:
            while len(head := self.rfile.read(8)) == 8:
                length, code = struct.unpack("!II", head)
                body = self.rfile.read(length - 8)
                if code in ENCRYPTION_REQUESTS:
                    self.wfile.write(b"N")
                    continue
                words = body.split(b"\0")
                login = dict(zip(words[::2], words[1::2], strict=False))
                users.append(login.get(b"user", b"").decode())
                message = f'password authentication failed for user "{users[-1]}"'
                fields = [("S", "FATAL"), ("C", state), ("M", f"{message}{CONTROL}{'A' * 5000}")]
                answer = b"".join(f"{key}{value}\0".encode() for key, value in fields) + b"\0"
                self.wfile.write(b"E" + struct.pack("!I", len(answer) + 4) + answer)
                return

    with socketserver.TCPServer(("127.0.0.1", 0), Refuse) as server:
        thread = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )
        thread.start()
        try:
            yield server.server_address[1], users
        finally:
            server.shutdown()
            thread.join(timeout=5)


@pytest.mark.parametrize(
    ("state", "shown"),
    [
        ("28P01", "InvalidPasswordError (28P01)"),
        # Class 01 is a warning, which asyncpg does not build as a PostgresError.
        ("01000", "PostgresWarning (01000)"),
        (f"{CONTROL}{'A' * 5000}", "UnknownPostgresError"),
    ],
    ids=["a SQLSTATE", "a warning's SQLSTATE", "not a SQLSTATE"],
)
def test_verify_prints_no_text_of_a_refused_login(state: str, shown: str) -> None:
    """The password `x@127.0.0.1:<port>?user=<marker>` was not URL-encoded: its tail is the user."""
    out, err = io.StringIO(), io.StringIO()
    with refusing_server(state) as (port, users):
        url = f"postgresql://runtime:x@127.0.0.1:{port}?user={SECRET}@127.0.0.1:{port}/runtime"
        assert main(["verify", "--database-url", url, "--all"], out=out, err=err) == 2
    # The server was sent the marker as the user, and named it.
    assert users
    assert all(SECRET in user for user in users)
    assert out.getvalue() == ""
    assert err.getvalue() == f"runtime: cannot check the database: {shown}\n"


@pytest.mark.parametrize(
    "url",
    # The fullwidth sign is a `#` after NFKC normalization, which urlsplit refuses.
    [f"http://tracker\N{FULLWIDTH NUMBER SIGN}{SECRET}:8000", f"http://tracker:{SECRET}"],
    ids=["not NFKC", "port not a number"],
)
def test_a_tracker_url_that_does_not_parse_is_not_repeated(url: str) -> None:
    with pytest.raises(ConfigError) as refused:
        WorkerConfig.from_env({**WORKER_ENV, "TRACKER_URL": url})
    assert str(refused.value) == "TRACKER_URL is not a URL"
    assert refused.value.__cause__ is None
    assert refused.value.__suppress_context__ is True


def test_the_provider_config_leaves_the_base_url_out_of_its_repr() -> None:
    """A login written into ANTHROPIC_BASE_URL would show if the object were logged."""
    base_url = f"https://user:{SECRET}@provider.example"
    provider = ProviderConfig(api_key="k", base_url=base_url, model="m", max_tokens=1)
    assert SECRET not in repr(provider)
    path = f"https://provider.example/{SECRET}"
    worker = WorkerConfig.from_env({**WORKER_ENV, "ANTHROPIC_BASE_URL": path})
    assert SECRET not in repr(worker)


@pytest.mark.parametrize(
    "value",
    [
        # A password that was not URL-encoded: httpx reads its tail as the port.
        f"http://user:{SECRET}/x@provider:8000",
        f"http://provider:{SECRET}",
        f"http://provider:8000/?key={SECRET}",
        f"ftp://provider/{SECRET}",
    ],
    ids=["login", "port not a number", "query", "not http"],
)
def test_a_refused_provider_url_is_not_repeated(value: str) -> None:
    with pytest.raises(ConfigError) as refused:
        WorkerConfig.from_env({**WORKER_ENV, "ANTHROPIC_BASE_URL": value})
    assert str(refused.value).startswith("ANTHROPIC_BASE_URL ")
    assert SECRET not in str(refused.value)
    assert refused.value.__cause__ is None


# What `runtime verify` prints of what an open connection answers

VERIFIED_JOB = "01a1d655-88bd-7468-afc4-5ca3a1947906"


class AnsweringConnection:
    """Stands for a database that let the login through: the log query answers
    `rows`, then fails with `error` while they are read, as a server or the
    driver can."""

    def __init__(self, rows: list[Any], error: Exception | None) -> None:
        self.rows, self.error = rows, error

    async def execute(self, *_: Any) -> None:
        return None

    async def stream(self, *_: Any) -> AsyncIterator[Any]:
        return self._read()

    async def _read(self) -> AsyncIterator[Any]:
        for row in self.rows:
            yield row
        if self.error is not None:
            raise self.error

    async def rollback(self) -> None:
        return None

    async def close(self) -> None:
        return None


def verify_against(
    monkeypatch: pytest.MonkeyPatch, rows: list[Any], error: Exception | None = None
) -> tuple[int, str, str]:
    """The exit status, the output and the errors of `runtime verify <job>`."""
    answering = AnsweringConnection(rows, error)

    async def connect(engine: Any) -> AnsweringConnection:
        return answering

    monkeypatch.setattr(verify_module, "_connect", connect)
    out, err = io.StringIO(), io.StringIO()
    url = "postgresql://runtime:x@127.0.0.1:9/runtime"
    status = main(["verify", "--database-url", url, VERIFIED_JOB], out=out, err=err)
    return status, out.getvalue(), err.getvalue()


def head_row(head_seq: Any) -> SimpleNamespace:
    """The log query's one row for a job without steps."""
    return SimpleNamespace(head_seq=head_seq, head_hash=None, seq=None)


@pytest.mark.parametrize(
    "head_seq",
    [f"{SECRET}{CONTROL}{'A' * 5000}", 1.5, None, True],
    ids=["text", "float", "null", "bool"],
)
def test_verify_prints_no_part_of_a_head_that_is_not_a_step_number(
    monkeypatch: pytest.MonkeyPatch, head_seq: Any
) -> None:
    status, out, err = verify_against(monkeypatch, [head_row(head_seq)])

    assert status == 1
    assert out == (
        f"{VERIFIED_JOB}: head: head is not a step number\n1 jobs checked, 1 with a mismatch\n"
    )
    assert err == ""


def test_verify_still_names_a_head_that_is_another_step(monkeypatch: pytest.MonkeyPatch) -> None:
    status, out, _ = verify_against(monkeypatch, [head_row(3)])

    assert status == 1
    assert out.startswith(f"{VERIFIED_JOB}: head: head is step 3, the log ends at 0\n")


DRIVER_ERRORS = {
    "interface": (InterfaceError(f"{SECRET}{CONTROL}"), "InterfaceError: its text is not shown"),
    "internal": (InternalClientError(f"{SECRET}{CONTROL}"), "InternalClientError: its text"),
    "protocol": (ProtocolError(f"{SECRET}{CONTROL}"), "ProtocolError: its text is not shown"),
    "server": (
        PostgresError.new({"S": "ERROR", "C": "57014", "M": f"{SECRET}{CONTROL}"}),
        "QueryCanceledError (57014)",
    ),
}


@pytest.mark.parametrize(("error", "shown"), DRIVER_ERRORS.values(), ids=DRIVER_ERRORS.keys())
def test_verify_ends_a_driver_error_while_reading_the_log_in_one_line(
    monkeypatch: pytest.MonkeyPatch, error: Exception, shown: str
) -> None:
    """Read from a streamed query, asyncpg's own errors come without SQLAlchemy's wrapper."""
    status, out, err = verify_against(monkeypatch, [], error)

    assert status == 2
    assert out == ""
    assert err.startswith(f"runtime: cannot check the database: {shown}")
    assert err.count("\n") == 1
    assert SECRET not in err
