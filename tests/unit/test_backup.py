"""`scripts/backup.py` and its `make` targets against a stand-in `docker` on PATH.

The stand-in logs each call with its arguments and what it read on stdin.
Its `pg_dump` writes ARCHIVE, or the bytes a test gives it, and notes the
mode of the file it writes to. Given a pause, it writes half, then waits;
it can ignore SIGTERM. Its `pg_restore --list` passes only for ARCHIVE
itself, as the real one fails on an archive whose table of contents was
changed. Its `pg_restore` and its target check can wait too; `pg_restore`
then notes that it ended, and a check after it can answer otherwise. The
stack's own Postgres is used by tests/integration/test_backup.py.
"""

import errno
import importlib.util
import json
import os
import random
import re
import signal
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "backup.py"
MIGRATION = ROOT / "migrations" / "versions" / "0006_app_role.py"
# A custom-format archive starts with these bytes; the rest stands for its
# table of contents and data, line breaks included.
ARCHIVE = b"PGDMP\x01\x10\x00\x04\x08\x08\x01\x01\nCREATE TABLE public.jobs\n\x00\xff"
EXEC = ["compose", "exec", "-T", "postgres"]
DUMP = [*EXEC, "pg_dump", "--format=custom", "--username=runtime", "--dbname=runtime"]
RESTORE = [*EXEC, "pg_restore", "--single-transaction", "--exit-on-error"]
NAMED = re.compile(r"runtime-runtime-\d{8}T\d{6}Z\.dump")
# The name of a backup made at NOON.
NOON = datetime(2026, 12, 18, 12, 0, 0, tzinfo=UTC)
AT_NOON = "runtime-runtime-20261218T120000Z.dump"

DOCKER = f"""#!{sys.executable} -I
import json, os, signal, sys, time
root = os.environ["FAKE_DOCKER"]
args = sys.argv[1:]
data = sys.stdin.buffer.read()
with open(os.path.join(root, "calls.jsonl"), "a") as log:
    log.write(json.dumps({{"args": args, "stdin": data.hex()}}) + "\\n")
def given(name, default):
    path = os.path.join(root, name)
    return open(path).read() if os.path.exists(path) else default
if args[:4] != {EXEC!r}:
    sys.exit(90)
def paused(program):
    pause = float(given(program + "-pause", "0"))
    if pause:
        with open(os.path.join(root, program + "-pid.part"), "w") as noted:
            noted.write(str(os.getpid()))
        os.rename(os.path.join(root, program + "-pid.part"), os.path.join(root, program + "-pid"))
        time.sleep(pause)
if args[4] == "pg_dump":
    if os.path.exists(os.path.join(root, "pg_dump-ignores-term")):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    with open(os.path.join(root, "pg_dump-mode"), "w") as noted:
        noted.write(oct(os.fstat(1).st_mode & 0o777))
    dump = bytes.fromhex(given("dump", {ARCHIVE.hex()!r}))
    sys.stdout.buffer.write(dump[: len(dump) // 2])
    sys.stdout.buffer.flush()
    paused("pg_dump")
    sys.stdout.buffer.write(dump[len(dump) // 2 :])
    sys.exit(int(given("pg_dump-exit", "0")))
if args[4:] == ["pg_restore", "--list"]:
    sys.exit(0 if data == {ARCHIVE!r} else 1)
if args[4] == "pg_restore":
    paused("pg_restore")
    open(os.path.join(root, "pg_restore-ended"), "w").close()
    sys.exit(int(given("pg_restore-exit", "0")))
if args[4] == "psql":
    if "pg_stat_activity" in args[-1]:
        paused("check")
        answer = given("target", "0|0|0|0|0|0|0|0")
        if os.path.exists(os.path.join(root, "pg_restore-ended")):
            answer = given("target-after", answer)
        print(answer)
        sys.exit(int(given("check-exit", "0")))
    sys.exit(int(given("role-exit", "0")))
sys.exit(91)
"""


# The stop signals: Ctrl-C, Ctrl-\, a kill and a closed terminal.
STOPS = (signal.SIGINT, signal.SIGQUIT, signal.SIGTERM, signal.SIGHUP)

# Sets the stop signals to their defaults, or to ignored when named in the
# first argument, then runs the rest as a command.
START = """
import os, signal, sys
signal.pthread_sigmask(signal.SIG_SETMASK, [])
for signum in (signal.SIGINT, signal.SIGQUIT, signal.SIGTERM, signal.SIGHUP):
    ignored = signum.name in sys.argv[1].split(",")
    signal.signal(signum, signal.SIG_IGN if ignored else signal.SIG_DFL)
os.execv(sys.executable, [sys.executable, "-I", *sys.argv[2:]])
"""


class Docker:
    """The stand-in, and the script run with it first on PATH."""

    def __init__(self, root: Path) -> None:
        self.root = root
        (root / "bin").mkdir()
        docker = root / "bin" / "docker"
        docker.write_text(DOCKER)
        docker.chmod(0o755)
        self.folder = root / "backups"

    def given(self, name: str, value: str) -> None:
        (self.root / name).write_text(value)

    def run(
        self, command: str, *, umask: int = 0o022, timeout: float = 30, **env: str
    ) -> subprocess.CompletedProcess[str]:
        environment = {
            "PATH": f"{self.root / 'bin'}:/usr/bin:/bin",
            "FAKE_DOCKER": str(self.root),
            "BACKUP_DIR": str(self.folder),
            **env,
        }
        return subprocess.run(  # noqa: S603 - fixed program and script
            [sys.executable, "-I", str(SCRIPT), command],
            capture_output=True,
            text=True,
            env=environment,
            cwd=self.root,
            umask=umask,
            check=False,
            timeout=timeout,
        )

    def start(self, command: str, *, ignored: str = "", **env: str) -> subprocess.Popen[bytes]:
        """The script started as a shell starts a job, with the signals named in `ignored` ignored.

        The others get their default action, whatever this test run started with.
        It leads a process group of its own, as a job does: `os.killpg` stops it
        as Ctrl-C does. Its output goes to files, not pipes: a child it leaves
        cannot hold up the wait.
        """
        with (
            (self.root / "script.out").open("wb") as out,
            (self.root / "script.err").open("wb") as err,
        ):
            return subprocess.Popen(  # noqa: S603 - fixed program and script
                [sys.executable, "-I", "-c", START, ignored, str(SCRIPT), command],
                stdout=out,
                stderr=err,
                env={
                    "PATH": f"{self.root / 'bin'}:/usr/bin:/bin",
                    "FAKE_DOCKER": str(self.root),
                    "BACKUP_DIR": str(self.folder),
                    **env,
                },
                cwd=self.root,
                start_new_session=True,
            )

    def waiting(self, program: str = "pg_dump") -> int:
        """The pid of the stand-in's pg_dump, pg_restore or check, once it waits.

        pg_dump has written half the dump by then.
        """
        noted = self.root / f"{program}-pid"
        deadline = time.monotonic() + 20
        while not noted.exists():
            assert time.monotonic() < deadline, f"{program} did not start"
            time.sleep(0.01)
        return int(noted.read_text())

    def noted(self, name: str) -> str:
        return (self.root / name).read_text()

    def calls(self) -> list[dict[str, Any]]:
        log = self.root / "calls.jsonl"
        if not log.exists():
            return []
        return [json.loads(line) for line in log.read_text().splitlines()]

    def commands(self) -> list[str]:
        """Each call's program, and for psql which statement it ran."""
        named = []
        for call in self.calls():
            program = call["args"][4]
            if program == "psql":
                program = "psql check" if "pg_stat_activity" in call["args"][-1] else "psql role"
            elif call["args"][4:] == ["pg_restore", "--list"]:
                program = "pg_restore --list"
            named.append(program)
        return named

    def files(self) -> list[str]:
        return sorted(path.name for path in self.folder.iterdir())


@pytest.fixture
def docker(tmp_path: Path) -> Docker:
    return Docker(tmp_path)


@pytest.fixture
def backup() -> ModuleType:
    spec = importlib.util.spec_from_file_location("backup_script", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def mode(path: Path) -> int:
    return path.stat().st_mode & 0o777


def running(pid: int) -> bool:
    """Whether the process runs. One that ended and waits to be reaped does not."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except FileNotFoundError:
        return False
    return stat.rsplit(")", 1)[1].split()[0] != "Z"


# Backup


@pytest.mark.parametrize("umask", [0o000, 0o022, 0o077])
def test_a_backup_is_the_dump_read_back_in_a_file_of_mode_600_in_a_folder_of_mode_700(
    docker: Docker, umask: int
) -> None:
    done = docker.run("backup", umask=umask)

    assert done.returncode == 0, done.stderr
    [name] = docker.files()
    assert NAMED.fullmatch(name)
    assert done.stdout == f"{docker.folder / name}\n"
    assert (docker.folder / name).read_bytes() == ARCHIVE
    assert mode(docker.folder / name) == 0o600
    assert docker.noted("pg_dump-mode") == "0o600", "the mode while pg_dump writes"
    assert mode(docker.folder) == 0o700
    dumped, listed = docker.calls()
    assert dumped == {"args": DUMP, "stdin": ""}
    assert listed == {"args": [*EXEC, "pg_restore", "--list"], "stdin": ARCHIVE.hex()}


def test_a_folder_of_mode_700_that_exists_is_used(docker: Docker) -> None:
    docker.folder.mkdir()
    docker.folder.chmod(0o700)

    assert docker.run("backup").returncode == 0
    assert NAMED.fullmatch(docker.files()[0])


@pytest.mark.parametrize("folder_mode", [0o750, 0o705, 0o755, 0o770, 0o777], ids=oct)
def test_a_folder_open_to_its_group_or_others_is_refused_and_left_as_it_was(
    docker: Docker, folder_mode: int
) -> None:
    docker.folder.mkdir()
    docker.folder.chmod(folder_mode)

    done = docker.run("backup")

    assert done.returncode == 1
    assert f"is open to its group or others (mode {folder_mode:o})" in done.stderr
    assert mode(docker.folder) == folder_mode
    assert docker.files() == []
    assert docker.calls() == []


def test_a_folder_named_through_a_symbolic_link_is_refused(docker: Docker) -> None:
    real = docker.root / "real"
    real.mkdir()
    real.chmod(0o700)
    docker.folder.symlink_to(real)

    done = docker.run("backup")

    assert done.returncode == 1
    assert "is a symbolic link: name the folder itself" in done.stderr
    assert list(real.iterdir()) == []
    assert docker.calls() == []


def test_a_backup_dir_that_is_a_file_is_refused(docker: Docker) -> None:
    docker.folder.write_bytes(b"kept")

    done = docker.run("backup")

    assert done.returncode == 1
    assert "is not a folder" in done.stderr
    assert docker.folder.read_bytes() == b"kept"
    assert docker.calls() == []


def test_an_empty_backup_dir_is_refused_before_anything_runs(docker: Docker) -> None:
    """Not read as the working directory, which git does not ignore."""
    before = sorted(path.name for path in docker.root.iterdir()), mode(docker.root)

    done = docker.run("backup", BACKUP_DIR="")

    assert done.returncode == 2
    assert "BACKUP_DIR is empty" in done.stderr
    assert (sorted(path.name for path in docker.root.iterdir()), mode(docker.root)) == before
    assert docker.calls() == []


def test_the_default_folder_is_backups_in_the_working_directory(docker: Docker) -> None:
    done = subprocess.run(  # noqa: S603 - fixed program and script
        [sys.executable, "-I", str(SCRIPT), "backup"],
        capture_output=True,
        text=True,
        env={"PATH": f"{docker.root / 'bin'}:/usr/bin:/bin", "FAKE_DOCKER": str(docker.root)},
        cwd=docker.root,
        check=False,
        timeout=30,
    )

    assert done.returncode == 0, done.stderr
    assert done.stdout.startswith("backups/runtime-runtime-")
    assert NAMED.fullmatch(docker.files()[0])


def test_a_dump_that_fails_leaves_no_file(docker: Docker) -> None:
    docker.given("pg_dump-exit", "1")

    done = docker.run("backup")

    assert done.returncode == 1
    assert "pg_dump of runtime exited 1: no backup written" in done.stderr
    assert docker.files() == []
    assert docker.commands() == ["pg_dump"]


def test_a_dump_that_does_not_read_back_leaves_no_file(docker: Docker) -> None:
    """As a terminal between the container and the file would: a CR before each line break."""
    docker.given("dump", ARCHIVE.replace(b"\n", b"\r\n").hex())

    done = docker.run("backup")

    assert done.returncode == 1
    assert "the dump of runtime does not read back: no backup written" in done.stderr
    assert docker.files() == []
    assert docker.commands() == ["pg_dump", "pg_restore --list"]


@pytest.fixture
def at_noon(docker: Docker, backup: ModuleType, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """The script imported, its clock at NOON, with the stand-in and a folder of mode 700."""

    class Clock:
        @staticmethod
        def now(tz: Any = None) -> datetime:
            return NOON

    monkeypatch.setattr(backup, "datetime", Clock)
    monkeypatch.setenv("PATH", f"{docker.root / 'bin'}:/usr/bin:/bin")
    monkeypatch.setenv("FAKE_DOCKER", str(docker.root))
    monkeypatch.setenv("BACKUP_DIR", str(docker.folder))
    monkeypatch.delenv("DATABASE", raising=False)
    docker.folder.mkdir()
    docker.folder.chmod(0o700)
    return backup


def test_the_clock_names_the_backup(at_noon: ModuleType, docker: Docker) -> None:
    assert at_noon.main(["backup"]) == 0
    assert docker.files() == [AT_NOON]


@pytest.mark.parametrize("planted", ["file", "link"])
def test_a_file_or_link_at_the_part_name_is_neither_followed_nor_changed(
    at_noon: ModuleType, docker: Docker, capsys: pytest.CaptureFixture[str], planted: str
) -> None:
    target = docker.root / "target"
    target.write_bytes(b"kept")
    part = docker.folder / f"{AT_NOON}.part"
    if planted == "link":
        part.symlink_to(target)
    else:
        part.write_bytes(b"kept")

    assert at_noon.main(["backup"]) == 1

    assert "File exists" in capsys.readouterr().err
    assert target.read_bytes() == b"kept"
    assert part.is_symlink() if planted == "link" else part.read_bytes() == b"kept"
    assert docker.files() == [f"{AT_NOON}.part"]
    assert docker.calls() == []


def test_a_dump_of_the_same_name_is_refused_and_left_as_it_was(
    at_noon: ModuleType, docker: Docker, capsys: pytest.CaptureFixture[str]
) -> None:
    (docker.folder / AT_NOON).write_bytes(b"kept")

    assert at_noon.main(["backup"]) == 1

    assert "exists already: try again in a second" in capsys.readouterr().err
    assert (docker.folder / AT_NOON).read_bytes() == b"kept"
    assert docker.files() == [AT_NOON]
    assert docker.calls() == []


def test_a_folder_of_another_user_is_refused(
    at_noon: ModuleType,
    docker: Docker,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    someone = os.geteuid() + 1
    monkeypatch.setattr(os, "geteuid", lambda: someone)

    assert at_noon.main(["backup"]) == 1

    assert "belongs to another user" in capsys.readouterr().err
    assert docker.files() == []
    assert docker.calls() == []


@pytest.mark.parametrize("stop", STOPS, ids=lambda stop: stop.name)
def test_a_backup_stopped_while_it_dumps_leaves_no_file_and_no_child(
    docker: Docker, stop: signal.Signals
) -> None:
    """Ctrl-C, Ctrl-\\, a kill or a closed terminal while pg_dump writes.

    The stand-in's pause outlasts the wait, so a child left running is still there.
    """
    docker.given("pg_dump-pause", "120")
    started = docker.start("backup")
    child = docker.waiting()
    assert [path.suffix for path in docker.folder.iterdir()] == [".part"]

    started.send_signal(stop)
    status = started.wait(timeout=30)

    err = docker.noted("script.err")
    assert status == 128 + stop
    assert err == f"backup: stopped by {stop.name}\n"
    assert docker.files() == []
    assert not running(child)


def test_two_stops_close_together_leave_no_file_and_no_child(tmp_path: Path) -> None:
    """Two stop signals 0 to 10 ms apart, 200 times: the second cannot cut into the first's end."""
    plans = random.Random(178)  # noqa: S311 - timing for a test, not a secret
    runs = [
        (tmp_path / str(run), plans.choice(STOPS), plans.choice(STOPS), plans.uniform(0, 0.010))
        for run in range(200)
    ]

    def stopped_twice(
        root: Path, first: signal.Signals, second: signal.Signals, gap: float
    ) -> tuple[Any, ...] | None:
        root.mkdir()
        docker = Docker(root)
        docker.given("pg_dump-pause", "120")
        started = docker.start("backup")
        child = docker.waiting()
        started.send_signal(first)
        time.sleep(gap)
        started.send_signal(second)
        status = started.wait(timeout=30)
        left = (status, docker.files(), running(child))
        if status in (128 + first, 128 + second) and left[1:] == ([], False):
            return None
        return (first.name, second.name, gap, *left)

    with ThreadPoolExecutor(max_workers=8) as pool:
        wrong = [found for found in pool.map(lambda run: stopped_twice(*run), runs) if found]

    assert wrong == []


def test_a_backup_started_with_hangups_ignored_goes_on_after_one(docker: Docker) -> None:
    """As under nohup: a closed terminal does not stop it."""
    docker.given("pg_dump-pause", "2")
    started = docker.start("backup", ignored="SIGHUP")
    docker.waiting()

    started.send_signal(signal.SIGHUP)

    assert started.wait(timeout=30) == 0, docker.noted("script.err")
    assert NAMED.fullmatch(docker.files()[0])


# Stops inside the test's own process, at a chosen point


@pytest.fixture
def in_process(
    docker: Docker, backup: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> Iterator[ModuleType]:
    """The script imported, with the stand-in on PATH.

    A stop leaves the stop signals ignored, as the script then exits: they are
    put back after the test, and any child a test records is killed.
    """
    monkeypatch.setenv("PATH", f"{docker.root / 'bin'}:/usr/bin:/bin")
    monkeypatch.setenv("FAKE_DOCKER", str(docker.root))
    monkeypatch.setenv("BACKUP_DIR", str(docker.folder))
    monkeypatch.delenv("DATABASE", raising=False)
    handlers = {stop: signal.getsignal(stop) for stop in STOPS}
    yield backup
    for stop, handler in handlers.items():
        signal.signal(stop, handler)
    for pid in STARTED:
        if running(pid):
            os.kill(pid, signal.SIGKILL)
    STARTED.clear()


# The pids of the children a patched Popen started.
STARTED: list[int] = []


def stopping_popen(
    monkeypatch: pytest.MonkeyPatch,
    *,
    in_constructor: signal.Signals | None = None,
    in_terminate: signal.Signals | None = None,
) -> list[dict[int, Any]]:
    """Patch Popen to send this process a stop inside its constructor, or in terminate().

    Returns where the stop handlers each terminate() found are noted.
    """
    found: list[dict[int, Any]] = []
    real = subprocess.Popen

    class Stopping(real):  # type: ignore[valid-type,misc]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            STARTED.append(self.pid)
            if in_constructor:
                os.kill(os.getpid(), in_constructor)

        def terminate(self) -> None:
            found.append({stop: signal.getsignal(stop) for stop in STOPS})
            if in_terminate:
                os.kill(os.getpid(), in_terminate)
            super().terminate()

    monkeypatch.setattr(subprocess, "Popen", Stopping)
    return found


def test_a_stop_while_the_child_starts_ends_the_child(
    in_process: ModuleType,
    docker: Docker,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    docker.given("pg_dump-pause", "120")
    stopping_popen(monkeypatch, in_constructor=signal.SIGTERM)

    assert in_process.main(["backup"]) == 128 + signal.SIGTERM

    assert capsys.readouterr().err == "backup: stopped by SIGTERM\n"
    assert docker.files() == []
    assert not running(STARTED[0])


def test_a_stop_as_a_failed_dump_starts_its_cleanup_leaves_no_file(
    in_process: ModuleType,
    docker: Docker,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A stop that lands as the cleanup of a failed dump begins, before its deferral."""
    docker.given("pg_dump-exit", "1")
    real = in_process.Stops.deferred
    sent: list[int] = []

    @contextmanager
    def deferred(self: Any) -> Iterator[None]:
        # Only the cleanup defers while a failure is being handled.
        if sys.exc_info()[0] is in_process.Refused and not sent:
            sent.append(signal.SIGTERM)
            os.kill(os.getpid(), signal.SIGTERM)
        with real(self):
            yield

    monkeypatch.setattr(in_process.Stops, "deferred", deferred)

    assert in_process.main(["backup"]) == 128 + signal.SIGTERM

    assert sent == [signal.SIGTERM]
    assert capsys.readouterr().err == "backup: stopped by SIGTERM\n"
    assert docker.files() == []


def test_after_the_first_stop_every_stop_is_ignored(
    in_process: ModuleType,
    docker: Docker,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A second stop, sent while the child is ended, changes nothing."""
    docker.given("pg_dump-pause", "120")
    found = stopping_popen(monkeypatch, in_constructor=signal.SIGTERM, in_terminate=signal.SIGHUP)

    assert in_process.main(["backup"]) == 128 + signal.SIGTERM

    assert found == [dict.fromkeys(STOPS, signal.SIG_IGN)]
    assert capsys.readouterr().err == "backup: stopped by SIGTERM\n"
    assert docker.files() == []
    assert not running(STARTED[0])


def stop_when(ready: Callable[[], bool], stop: signal.Signals) -> threading.Thread:
    """A thread that sends this process `stop` once `ready()` holds."""

    def send() -> None:
        deadline = time.monotonic() + 20
        while not ready() and time.monotonic() < deadline:
            time.sleep(0.01)
        if ready():
            os.kill(os.getpid(), stop)

    thread = threading.Thread(target=send, daemon=True)
    thread.start()
    return thread


def test_a_child_that_ignores_sigterm_is_killed_after_the_bound(
    in_process: ModuleType, docker: Docker, monkeypatch: pytest.MonkeyPatch
) -> None:
    docker.given("pg_dump-pause", "5")
    docker.given("pg_dump-ignores-term", "")
    monkeypatch.setattr(in_process, "KILL_AFTER", 0.3)
    stopping_popen(monkeypatch)
    stop_when((docker.root / "pg_dump-pid").exists, signal.SIGTERM)
    began = time.monotonic()

    assert in_process.main(["backup"]) == 128 + signal.SIGTERM

    assert time.monotonic() - began < 3, "killed after the bound, not at the end of the pause"
    assert docker.files() == []
    assert not running(STARTED[0])


def test_a_stop_as_the_part_is_opened_leaves_no_file(
    in_process: ModuleType,
    docker: Docker,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The stop lands as os.open returns the new .part, before the script notes it made one."""
    real = os.open

    def opened(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        fd = real(path, flags, *args, **kwargs)
        if str(path).endswith(".part"):
            os.kill(os.getpid(), signal.SIGTERM)
        return fd

    monkeypatch.setattr(os, "open", opened)

    assert in_process.main(["backup"]) == 128 + signal.SIGTERM

    assert capsys.readouterr().err == "backup: stopped by SIGTERM\n"
    assert docker.files() == []
    assert docker.calls() == []


def test_a_folder_that_cannot_be_synced_keeps_the_whole_dump_and_says_so(
    in_process: ModuleType,
    docker: Docker,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """After the rename the backup is whole: its path, a warning, and exit 1."""
    fsync = os.fsync

    def refused_for_folders(fd: int) -> None:
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError(errno.EINVAL, "Invalid argument")
        fsync(fd)

    monkeypatch.setattr(os, "fsync", refused_for_folders)

    assert in_process.main(["backup"]) == 1

    [name] = docker.files()
    assert NAMED.fullmatch(name)
    assert (docker.folder / name).read_bytes() == ARCHIVE
    out, err = capsys.readouterr()
    assert out == f"{docker.folder / name}\n"
    assert err == (
        f"backup: {docker.folder} could not be synced ([Errno 22] Invalid argument):"
        f" {name} is whole, but may not outlive a crash of the host\n"
    )


def test_a_ctrl_c_before_the_handlers_are_in_place_ends_in_one_line(
    in_process: ModuleType,
    docker: Docker,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Python's own handler raises KeyboardInterrupt then: no traceback, and 130 as a shell says."""
    enter = in_process.Stops.__enter__

    def interrupted(stops: Any) -> Any:
        os.kill(os.getpid(), signal.SIGINT)
        return enter(stops)

    monkeypatch.setattr(in_process.Stops, "__enter__", interrupted)
    try:
        status = in_process.main(["backup"])
    except KeyboardInterrupt:
        pytest.fail("a KeyboardInterrupt left main")

    assert status == 128 + signal.SIGINT
    assert capsys.readouterr().err == "backup: stopped by SIGINT\n"
    assert docker.calls() == []


def test_the_stop_handlers_are_put_back_after_a_backup(in_process: ModuleType) -> None:
    before = {stop: signal.getsignal(stop) for stop in STOPS}

    assert in_process.main(["backup"]) == 0

    assert {stop: signal.getsignal(stop) for stop in STOPS} == before


@pytest.mark.parametrize("when", ["in the rename", "after the rename"])
def test_a_stop_from_the_rename_on_keeps_the_whole_dump(
    in_process: ModuleType,
    docker: Docker,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    when: str,
) -> None:
    """The backup is whole once renamed: the path is printed and it exits 0."""
    if when == "in the rename":
        rename = Path.rename

        def renamed(path: Path, target: Any) -> Path:
            done = rename(path, target)
            os.kill(os.getpid(), signal.SIGTERM)
            return done

        monkeypatch.setattr(Path, "rename", renamed)
    else:
        synced = in_process.synced_folder

        def stopped_then_synced(folder: Path) -> None:
            os.kill(os.getpid(), signal.SIGTERM)
            synced(folder)

        monkeypatch.setattr(in_process, "synced_folder", stopped_then_synced)

    assert in_process.main(["backup"]) == 0

    [name] = docker.files()
    assert NAMED.fullmatch(name)
    assert (docker.folder / name).read_bytes() == ARCHIVE
    assert capsys.readouterr().out == f"{docker.folder / name}\n"


def test_the_dump_and_then_its_folder_are_synced_to_disk(
    in_process: ModuleType, docker: Docker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The .part before the rename, the folder after: the backup outlives a crash."""
    events: list[tuple[str, str]] = []
    fsync, rename = os.fsync, Path.rename

    def synced(fd: int) -> None:
        events.append(("fsync", os.readlink(f"/proc/self/fd/{fd}")))
        fsync(fd)

    def renamed(path: Path, target: Any) -> Path:
        events.append(("rename", path.name))
        return rename(path, target)

    monkeypatch.setattr(os, "fsync", synced)
    monkeypatch.setattr(Path, "rename", renamed)

    assert in_process.main(["backup"]) == 0

    [name] = docker.files()
    assert events == [
        ("fsync", str(docker.folder / f"{name}.part")),
        ("rename", f"{name}.part"),
        ("fsync", str(docker.folder)),
    ]


@pytest.mark.parametrize(("status", "said"), [("0", "committed"), ("1", "rolled back")])
def test_a_stop_during_a_restore_waits_for_its_end_and_tells_it(
    docker: Docker, archive: Path, status: str, said: str
) -> None:
    """The restore runs to its commit or rollback; the script says which, then that it stopped."""
    docker.given("pg_restore-pause", "1")
    docker.given("pg_restore-exit", status)
    started = docker.start("restore", BACKUP=str(archive))
    docker.waiting("pg_restore")

    started.send_signal(signal.SIGTERM)

    assert started.wait(timeout=30) == 128 + signal.SIGTERM
    assert (docker.root / "pg_restore-ended").exists()
    out, err = docker.noted("script.out"), docker.noted("script.err")
    if said == "committed":
        assert out == f"restored {archive} into runtime\n"
        assert err == "restore: stopped by SIGTERM\n"
    else:
        assert out == ""
        assert err == (
            "restore: pg_restore exited 1: rolled back, runtime is as it was\n"
            "restore: stopped by SIGTERM\n"
        )


@pytest.mark.parametrize("stop", STOPS, ids=lambda stop: stop.name)
def test_a_stop_sent_to_the_group_during_a_restore_reaches_the_script_alone(
    docker: Docker, archive: Path, stop: signal.Signals
) -> None:
    """As Ctrl-C, a closed terminal or `timeout` send it: the restore runs to its end."""
    docker.given("pg_restore-pause", "1")
    started = docker.start("restore", BACKUP=str(archive))
    docker.waiting("pg_restore")

    os.killpg(started.pid, stop)

    assert started.wait(timeout=30) == 128 + stop
    assert (docker.root / "pg_restore-ended").exists()
    assert docker.noted("script.out") == f"restored {archive} into runtime\n"
    assert docker.noted("script.err") == f"restore: stopped by {stop.name}\n"


def test_a_stop_during_the_target_check_writes_nothing(docker: Docker, archive: Path) -> None:
    """Ctrl-C to the group as the check runs: the check ends, then the command, before the role."""
    docker.given("check-pause", "1")
    started = docker.start("restore", BACKUP=str(archive))
    docker.waiting("check")

    os.killpg(started.pid, signal.SIGINT)

    assert started.wait(timeout=30) == 128 + signal.SIGINT
    assert docker.noted("script.err") == "restore: stopped by SIGINT\n"
    assert docker.commands() == ["psql check"]


def test_the_database_name_reaches_each_tool_as_one_argument(docker: Docker) -> None:
    assert docker.run("backup", DATABASE="test_ab12").returncode == 0
    archive = docker.folder / docker.files()[0]
    assert docker.run("restore", DATABASE="test_ab12", BACKUP=str(archive)).returncode == 0

    assert docker.files()[0].startswith("runtime-test_ab12-")
    for call in docker.calls():
        if call["args"][4:] != ["pg_restore", "--list"]:
            assert "--dbname=test_ab12" in call["args"]
            assert "--username=runtime" in call["args"]


@pytest.mark.parametrize(
    "name",
    [
        "",
        "Runtime",
        "1runtime",
        "_runtime",
        "run-time",
        "run time",
        "runtime;",
        "runtime\n",
        "dbname=runtime",
        "host=x",
        "-d",
        "røntime",
        "a" * 64,
    ],
)
@pytest.mark.parametrize("command", ["backup", "restore"])
def test_a_database_name_outside_the_pattern_is_refused_before_anything_runs(
    docker: Docker, command: str, name: str
) -> None:
    archive = docker.root / "given.dump"
    archive.write_bytes(ARCHIVE)

    done = docker.run(command, DATABASE=name, BACKUP=str(archive))

    assert done.returncode == 2
    assert "DATABASE must be a lower-case letter" in done.stderr
    assert docker.calls() == []
    assert not docker.folder.exists()


def test_the_longest_name_the_pattern_takes_is_63_characters(docker: Docker) -> None:
    assert docker.run("backup", DATABASE="a" * 63).returncode == 0


@pytest.mark.parametrize("name", ["postgres", "template0", "template1"])
def test_a_restore_into_a_database_of_the_server_itself_is_refused(
    docker: Docker, name: str
) -> None:
    archive = docker.root / "given.dump"
    archive.write_bytes(ARCHIVE)

    done = docker.run("restore", DATABASE=name, BACKUP=str(archive))

    assert done.returncode == 2
    assert f"{name} is a database of the server itself" in done.stderr
    assert docker.calls() == []


def test_a_backup_of_the_maintenance_database_only_reads(docker: Docker) -> None:
    assert docker.run("backup", DATABASE="postgres").returncode == 0
    assert docker.commands() == ["pg_dump", "pg_restore --list"]


# Restore


@pytest.fixture
def archive(tmp_path: Path) -> Path:
    path = tmp_path / "given.dump"
    path.write_bytes(ARCHIVE)
    path.chmod(0o600)
    return path


def test_a_restore_checks_the_target_creates_the_role_and_restores_in_one_transaction(
    docker: Docker, archive: Path, backup: ModuleType
) -> None:
    done = docker.run("restore", BACKUP=str(archive))

    assert done.returncode == 0, done.stderr
    assert done.stdout == f"restored {archive} into runtime\n"
    check, role, restored = docker.calls()
    psql = [*EXEC, "psql", "--no-psqlrc", "--quiet", "--tuples-only", "--no-align"]
    owner = ["--set=ON_ERROR_STOP=1", "--username=runtime", "--dbname=runtime"]
    assert check == {"args": [*psql, *owner, f"--command={backup.TARGET}"], "stdin": ""}
    assert role == {"args": [*psql, *owner, f"--command={backup.APP_ROLE}"], "stdin": ""}
    # Owners and grants kept; never data only, triggers off, or a clean first.
    assert restored == {
        "args": [*RESTORE, "--username=runtime", "--dbname=runtime"],
        "stdin": ARCHIVE.hex(),
    }


@pytest.mark.parametrize(
    ("target", "said"),
    [
        ("3|0|0|0|0|0|0|0", "runtime holds 3 relations in the schema public"),
        ("0|1|0|0|0|0|0|0", "runtime holds 1 functions in the schema public"),
        ("0|0|2|0|0|0|0|0", "runtime holds 2 types in the schema public"),
        ("0|0|0|1|0|0|0|0", "runtime holds 1 schemas besides public"),
        ("0|0|0|0|2|0|0|0", "runtime holds 2 default privileges"),
        ("0|0|0|0|0|1|0|0", "runtime holds 1 event triggers"),
        ("0|0|0|0|0|0|1|0", "runtime holds 1 settings for the database"),
        (
            "1|1|1|1|1|1|1|2",
            "runtime holds 1 relations in the schema public, 1 functions in the schema public,"
            " 1 types in the schema public, 1 schemas besides public, 1 default privileges,"
            " 1 event triggers, 1 settings for the database: a restore goes only",
        ),
        ("0|0|0|0|0|0|0|1", "1 other sessions are connected to runtime: nothing restored"),
    ],
)
def test_a_target_that_is_not_empty_or_has_another_session_is_refused_after_the_check(
    docker: Docker, archive: Path, target: str, said: str
) -> None:
    docker.given("target", target)

    done = docker.run("restore", BACKUP=str(archive))

    assert done.returncode == 1
    assert said in done.stderr
    assert docker.commands() == ["psql check"]


@pytest.mark.parametrize(
    ("setting", "value"),
    [
        ("check-exit", "2"),
        ("target", ""),
        ("target", "0"),
        ("target", "x|0|0|0|0|0|0|0"),
        ("target", "0|0|0|0|0|0|0"),
        ("target", "0|0|0|0|0|0|0|0|0"),
    ],
)
def test_a_check_that_fails_or_answers_otherwise_restores_nothing(
    docker: Docker, archive: Path, setting: str, value: str
) -> None:
    docker.given(setting, value)

    done = docker.run("restore", BACKUP=str(archive))

    assert done.returncode == 1
    assert "could not check the database runtime: nothing restored" in done.stderr
    assert docker.commands() == ["psql check"]


def test_a_role_that_cannot_be_created_restores_nothing(docker: Docker, archive: Path) -> None:
    docker.given("role-exit", "1")

    done = docker.run("restore", BACKUP=str(archive))

    assert done.returncode == 1
    assert "could not create the role runtime_app" in done.stderr
    assert docker.commands() == ["psql check", "psql role"]


def test_a_restore_that_fails_fails_the_command(docker: Docker, archive: Path) -> None:
    """The target is read again, and is as empty as before: rolled back."""
    docker.given("pg_restore-exit", "1")

    done = docker.run("restore", BACKUP=str(archive))

    assert done.returncode == 1
    assert done.stderr == "restore: pg_restore exited 1: rolled back, runtime is as it was\n"
    assert docker.commands() == ["psql check", "psql role", "pg_restore", "psql check"]


@pytest.mark.parametrize(
    ("after", "said"),
    [
        ("5|0|0|0|0|0|0|0", "runtime now has 5 relations in the schema public"),
        ("0|0|0|0|0|0|0|1", "runtime now has 1 other sessions"),
        ("2|0|1|0|0|0|0|1", "runtime now has 2 relations in the schema public, 1 types in"),
        ("x", "runtime could not be read again"),
    ],
)
def test_a_failed_restore_with_a_target_not_as_before_does_not_say_rolled_back(
    docker: Docker, archive: Path, after: str, said: str
) -> None:
    """The docker command's status is not the end of the work in the container."""
    docker.given("pg_restore-exit", "1")
    docker.given("target-after", after)

    done = docker.run("restore", BACKUP=str(archive))

    assert done.returncode == 1
    assert "rolled back" not in done.stderr
    assert f"pg_restore exited 1, and {said}" in done.stderr
    assert "the outcome is not known, look at runtime before the next step" in done.stderr


@pytest.mark.parametrize("file_mode", [0o600, 0o644, 0o400])
def test_a_backup_only_its_owner_can_write_is_restored(
    docker: Docker, archive: Path, file_mode: int
) -> None:
    archive.chmod(file_mode)

    assert docker.run("restore", BACKUP=str(archive)).returncode == 0


@pytest.mark.parametrize("file_mode", [0o620, 0o602, 0o666], ids=oct)
def test_a_backup_others_can_write_is_refused(
    docker: Docker, archive: Path, file_mode: int
) -> None:
    archive.chmod(file_mode)

    done = docker.run("restore", BACKUP=str(archive))

    assert done.returncode == 1
    assert f"can be written by its group or others (mode {file_mode:o})" in done.stderr
    assert docker.calls() == []


@pytest.mark.parametrize("kind", ["link", "folder"])
def test_a_backup_that_is_a_link_or_not_a_file_is_refused(
    docker: Docker, archive: Path, kind: str
) -> None:
    named = docker.root / "named.dump"
    if kind == "link":
        named.symlink_to(archive)
    else:
        named.mkdir()

    done = docker.run("restore", BACKUP=str(named))

    assert done.returncode == 1
    said = "is a symbolic link" if kind == "link" else "is not a regular file"
    assert said in done.stderr
    assert docker.calls() == []


def test_a_fifo_named_as_backup_is_refused_at_once(docker: Docker) -> None:
    """Opened without waiting for a writer, then refused: not a hung command."""
    fifo = docker.root / "named.dump"
    os.mkfifo(fifo, 0o600)

    done = docker.run("restore", BACKUP=str(fifo), timeout=5)

    assert done.returncode == 1
    assert "is not a regular file" in done.stderr
    assert docker.calls() == []


def test_a_backup_of_another_user_is_refused(
    in_process: ModuleType,
    docker: Docker,
    archive: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    someone = os.geteuid() + 1
    monkeypatch.setattr(os, "geteuid", lambda: someone)
    monkeypatch.setenv("BACKUP", str(archive))

    assert in_process.main(["restore"]) == 1

    assert "belongs to another user" in capsys.readouterr().err
    assert docker.calls() == []


def test_a_restore_with_no_backup_named_or_one_that_cannot_be_read_runs_nothing(
    docker: Docker, tmp_path: Path
) -> None:
    unnamed = docker.run("restore")
    missing = docker.run("restore", BACKUP=str(tmp_path / "no.dump"))

    assert unnamed.returncode == 2
    assert "name the backup: make restore BACKUP=" in unnamed.stderr
    assert missing.returncode == 1
    assert "No such file or directory" in missing.stderr
    assert docker.calls() == []


@pytest.mark.parametrize("arguments", [[], ["dump"], ["backup", "restore"]])
def test_a_command_it_does_not_have_is_refused(docker: Docker, arguments: list[str]) -> None:
    done = subprocess.run(  # noqa: S603 - fixed program and script
        [sys.executable, "-I", str(SCRIPT), *arguments],
        capture_output=True,
        text=True,
        env={"PATH": f"{docker.root / 'bin'}:/usr/bin:/bin", "FAKE_DOCKER": str(docker.root)},
        check=False,
        timeout=30,
    )
    assert (done.returncode, done.stderr) == (2, "usage: backup.py backup|restore\n")
    assert docker.calls() == []


def test_the_role_is_created_with_the_statement_of_migration_0006(
    backup: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec = importlib.util.spec_from_file_location("migration_0006", MIGRATION)
    assert spec is not None and spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    statements: list[str] = []

    class Op:
        def execute(self, statement: str) -> None:
            statements.append(statement)

    monkeypatch.setattr(migration, "op", Op())
    migration.upgrade()

    assert statements[0].split() == backup.APP_ROLE.split()


@pytest.mark.parametrize("path", ["backups/x.dump", "backups/runtime-runtime-x.dump.part"])
def test_backups_are_ignored_by_git(path: str) -> None:
    done = subprocess.run(  # noqa: S603 - fixed program, paths from the test
        ["git", "check-ignore", "-q", path],  # noqa: S607 - git from PATH
        cwd=ROOT,
        check=False,
        timeout=30,
    )
    assert done.returncode == 0


# make


UV = f"""#!{sys.executable} -I
import json, os, sys
root = os.environ["FAKE_DOCKER"]
seen = {{name: os.environ.get(name) for name in ("DATABASE", "BACKUP", "BACKUP_DIR")}}
with open(os.path.join(root, "uv.jsonl"), "a") as log:
    log.write(json.dumps({{"args": sys.argv[1:], "env": seen}}) + "\\n")
if sys.argv[1:4] != ["run", "--frozen", "python"]:
    sys.exit(92)
os.execv(sys.executable, [sys.executable, "-I", *sys.argv[4:]])
"""


def make(docker: Docker, *arguments: str, **env: str) -> subprocess.CompletedProcess[str]:
    """`make` in the repository, with a stand-in `uv` that runs the script with this Python."""
    uv = docker.root / "bin" / "uv"
    if not uv.exists():
        uv.write_text(UV)
        uv.chmod(0o755)
    return subprocess.run(  # noqa: S603 - fixed program, the values are the input under test
        ["make", "--no-print-directory", *arguments],  # noqa: S607 - make from PATH
        cwd=ROOT,
        env={
            "PATH": f"{docker.root / 'bin'}:{os.environ['PATH']}",
            "FAKE_DOCKER": str(docker.root),
            "DOCKER_GID": "0",
            **env,
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )


def uv_runs(docker: Docker) -> list[dict[str, Any]]:
    log = docker.root / "uv.jsonl"
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


def test_make_backup_runs_the_script(docker: Docker) -> None:
    done = make(docker, "backup", f"BACKUP_DIR={docker.folder}")

    assert done.returncode == 0, done.stderr
    assert uv_runs(docker) == [
        {
            "args": ["run", "--frozen", "python", "scripts/backup.py", "backup"],
            "env": {"DATABASE": None, "BACKUP": None, "BACKUP_DIR": str(docker.folder)},
        }
    ]
    assert NAMED.fullmatch(docker.files()[0])
    assert docker.commands() == ["pg_dump", "pg_restore --list"]


def test_make_restore_runs_the_script(docker: Docker, archive: Path) -> None:
    done = make(docker, "restore", f"BACKUP={archive}", "DATABASE=test_ab12")

    assert done.returncode == 0, done.stderr
    assert uv_runs(docker) == [
        {
            "args": ["run", "--frozen", "python", "scripts/backup.py", "restore"],
            "env": {"DATABASE": "test_ab12", "BACKUP": str(archive), "BACKUP_DIR": None},
        }
    ]
    assert docker.commands() == ["psql check", "psql role", "pg_restore"]


@pytest.mark.parametrize("given", ["command-line", "environment"])
@pytest.mark.parametrize(
    "value",
    ["x$(shell touch {tmp}/injected)", "x; touch {tmp}/injected"],
    ids=["make-function", "shell"],
)
@pytest.mark.parametrize(
    ("variable", "target"),
    [("DATABASE", "backup"), ("BACKUP", "restore"), ("BACKUP_DIR", "backup")],
)
def test_make_passes_each_variable_to_the_script_as_text(
    docker: Docker, variable: str, target: str, value: str, given: str
) -> None:
    """make neither expands its own functions in the value nor gives it to a shell."""
    text = value.format(tmp=docker.root)
    if variable != "DATABASE":
        # A path, kept out of the repository.
        text = f"{docker.root}/{text}"
    # A backup goes to the test's folder even if the value were cut short.
    env = {} if variable == "BACKUP_DIR" else {"BACKUP_DIR": str(docker.folder)}
    if given == "environment":
        done = make(docker, target, **env, **{variable: text})
    else:
        done = make(docker, target, f"{variable}={text}", **env)

    assert not (docker.root / "injected").exists()
    [run] = uv_runs(docker)
    assert run["env"][variable] == text, done.stderr
