"""No secret, or text typed in the wrong place, is repeated in an error or a repr (issue 129).

Each test puts a marker where a secret could stand and checks that the error
text does not carry it.
"""

import asyncio
import contextlib
import io
from collections.abc import AsyncIterator
from typing import Any

import pytest
from asyncpg import InvalidPasswordError

from runtime.cli import build_parser, main
from runtime.config import ApiConfig, ConfigError, ProviderConfig, WorkerConfig
from runtime.store import migrate, roles
from runtime.store.engine import DatabaseUrlError, create_engine, sqlalchemy_url
from runtime.store.roles import wait_for_app_role
from runtime.tools.trackers import _issue
from runtime.verify import _reason

SECRET = "s3cret-marker"  # noqa: S105 - a marker, not a secret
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


def test_another_type_error_in_the_start_check_is_tried_again(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Only the driver's refusal of a query key ends the check; other faults keep their text."""
    stop = asyncio.Event()

    class Engine:
        @contextlib.asynccontextmanager
        async def connect(self) -> AsyncIterator[None]:
            yield None

    async def broken(conn: Any) -> None:
        stop.set()
        raise TypeError("a fault in the check itself")

    monkeypatch.setattr(roles, "check_app_role", broken)
    started = asyncio.run(wait_for_app_role(Engine(), stop, retry_seconds=0.01))  # type: ignore[arg-type]
    assert started is False
    assert "a fault in the check itself" in caplog.text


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
    """A network error or the server's own refusal names no part of the URL's query."""
    out, err = io.StringIO(), io.StringIO()
    url = "postgresql://runtime:x@127.0.0.1:9/runtime"
    assert main(["verify", "--database-url", url, "--all"], out=out, err=err) == 2
    assert "ConnectionRefusedError: [Errno 111]" in err.getvalue()
    refused = InvalidPasswordError('password authentication failed for user "runtime"')
    assert _reason(refused) == (
        'InvalidPasswordError: password authentication failed for user "runtime"'
    )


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
    worker = WorkerConfig.from_env({**WORKER_ENV, "ANTHROPIC_BASE_URL": base_url})
    assert SECRET not in repr(worker)
