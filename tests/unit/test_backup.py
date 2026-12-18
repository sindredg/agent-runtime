"""`scripts/backup.py` and its `make` targets against a stand-in `docker` on PATH.

The stand-in logs each call with its arguments and what it read on stdin.
Its `pg_dump` writes ARCHIVE, or the bytes a test gives it, and notes the
mode of the file it writes to. Given a pause, it writes half, then waits. Its
`pg_restore --list` passes only for ARCHIVE itself, as the real one fails on
an archive whose table of contents was changed. The stack's own Postgres is
used by tests/integration/test_backup.py.
"""

import importlib.util
import json
import os
import re
import signal
import subprocess
import sys
import time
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
import json, os, sys, time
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
if args[4] == "pg_dump":
    with open(os.path.join(root, "pg_dump-mode"), "w") as noted:
        noted.write(oct(os.fstat(1).st_mode & 0o777))
    dump = bytes.fromhex(given("dump", {ARCHIVE.hex()!r}))
    pause = float(given("pg_dump-pause", "0"))
    sys.stdout.buffer.write(dump[: len(dump) // 2])
    sys.stdout.buffer.flush()
    if pause:
        with open(os.path.join(root, "pg_dump-pid.part"), "w") as noted:
            noted.write(str(os.getpid()))
        os.rename(os.path.join(root, "pg_dump-pid.part"), os.path.join(root, "pg_dump-pid"))
        time.sleep(pause)
    sys.stdout.buffer.write(dump[len(dump) // 2 :])
    sys.exit(int(given("pg_dump-exit", "0")))
if args[4:] == ["pg_restore", "--list"]:
    sys.exit(0 if data == {ARCHIVE!r} else 1)
if args[4] == "pg_restore":
    sys.exit(int(given("pg_restore-exit", "0")))
if args[4] == "psql":
    if "pg_stat_activity" in args[-1]:
        print(given("target", "0|0|0|0"))
        sys.exit(int(given("check-exit", "0")))
    sys.exit(int(given("role-exit", "0")))
sys.exit(91)
"""


# Sets SIGINT, SIGTERM and SIGHUP to their defaults, or to ignored when named in
# the first argument, then runs the rest as a command.
START = """
import os, signal, sys
signal.pthread_sigmask(signal.SIG_SETMASK, [])
for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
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
        self, command: str, *, umask: int = 0o022, **env: str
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
            timeout=30,
        )

    def start(self, command: str, *, ignored: str = "") -> subprocess.Popen[bytes]:
        """The script started as a shell starts it, with the signals named in `ignored` ignored.

        The others get their default action, whatever this test run started with.
        Its output goes to files, not pipes: a child it leaves cannot hold up the wait.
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
                },
                cwd=self.root,
            )

    def dumping(self) -> int:
        """The pid of the stand-in's pg_dump, once it has written half and waits."""
        noted = self.root / "pg_dump-pid"
        deadline = time.monotonic() + 20
        while not noted.exists():
            assert time.monotonic() < deadline, "pg_dump did not start"
            time.sleep(0.05)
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


@pytest.mark.parametrize(
    "stop", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP], ids=["SIGINT", "SIGTERM", "SIGHUP"]
)
def test_a_backup_stopped_while_it_dumps_leaves_no_file_and_no_child(
    docker: Docker, stop: signal.Signals
) -> None:
    """Ctrl-C, a kill or a closed terminal while pg_dump writes.

    The stand-in's pause outlasts the wait, so a child left running is still there.
    """
    docker.given("pg_dump-pause", "120")
    started = docker.start("backup")
    child = docker.dumping()
    assert [path.suffix for path in docker.folder.iterdir()] == [".part"]

    started.send_signal(stop)
    status = started.wait(timeout=30)

    assert status != 0
    if stop != signal.SIGINT:
        assert status == 128 + stop
        assert f"backup: stopped by {stop.name}" in docker.noted("script.err")
    assert docker.files() == []
    assert not running(child)


def test_a_backup_started_with_hangups_ignored_goes_on_after_one(docker: Docker) -> None:
    """As under nohup: a closed terminal does not stop it."""
    docker.given("pg_dump-pause", "2")
    started = docker.start("backup", ignored="SIGHUP")
    docker.dumping()

    started.send_signal(signal.SIGHUP)

    assert started.wait(timeout=30) == 0, docker.noted("script.err")
    assert NAMED.fullmatch(docker.files()[0])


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
        ("3|0|0|0", "runtime holds 3 relations in the schema public"),
        ("1|1|1|2", "runtime holds 1 relations in the schema public"),
        ("0|1|0|0", "runtime holds 1 schemas besides public"),
        ("0|0|2|0", "runtime sets 2 default privileges"),
        ("0|0|0|1", "1 other sessions are connected to runtime: nothing restored"),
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
        ("target", "x|0|0|0"),
        ("target", "0|0|0"),
        ("target", "0|0|0|0|0"),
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
    docker.given("pg_restore-exit", "1")

    done = docker.run("restore", BACKUP=str(archive))

    assert done.returncode == 1
    assert "pg_restore exited 1: rolled back, runtime is as it was" in done.stderr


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
