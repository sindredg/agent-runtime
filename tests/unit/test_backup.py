"""`scripts/backup.py` against a stand-in `docker` on PATH.

The stand-in logs each call with its arguments and what it read on stdin.
Its `pg_dump` writes ARCHIVE, or the bytes a test gives it. Its
`pg_restore --list` passes only for ARCHIVE itself, as the real one fails on
an archive whose table of contents was changed. The stack's own Postgres is
used by tests/integration/test_backup.py.
"""

import importlib.util
import json
import re
import subprocess
import sys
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

DOCKER = f"""#!{sys.executable} -I
import json, os, sys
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
    sys.stdout.buffer.write(bytes.fromhex(given("dump", {ARCHIVE.hex()!r})))
    sys.exit(int(given("pg_dump-exit", "0")))
if args[4:] == ["pg_restore", "--list"]:
    sys.exit(0 if data == {ARCHIVE!r} else 1)
if args[4] == "pg_restore":
    sys.exit(int(given("pg_restore-exit", "0")))
if args[4] == "psql":
    if "pg_stat_activity" in args[-1]:
        print(given("target", "0|0"))
        sys.exit(int(given("check-exit", "0")))
    sys.exit(int(given("role-exit", "0")))
sys.exit(91)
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
    assert mode(docker.folder) == 0o700
    dumped, listed = docker.calls()
    assert dumped == {"args": DUMP, "stdin": ""}
    assert listed == {"args": [*EXEC, "pg_restore", "--list"], "stdin": ARCHIVE.hex()}


def test_a_folder_that_exists_is_given_mode_700(docker: Docker) -> None:
    docker.folder.mkdir(mode=0o755)
    docker.folder.chmod(0o755)

    assert docker.run("backup").returncode == 0
    assert mode(docker.folder) == 0o700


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
        ("3|0", "runtime holds 3 relations in the schema public"),
        ("1|2", "runtime holds 1 relations in the schema public"),
        ("0|1", "1 other sessions are connected to runtime: nothing restored"),
    ],
)
def test_a_target_with_a_relation_or_another_session_is_refused_after_the_check(
    docker: Docker, archive: Path, target: str, said: str
) -> None:
    docker.given("target", target)

    done = docker.run("restore", BACKUP=str(archive))

    assert done.returncode == 1
    assert said in done.stderr
    assert docker.commands() == ["psql check"]


@pytest.mark.parametrize(
    ("setting", "value"),
    [("check-exit", "2"), ("target", ""), ("target", "0"), ("target", "x|0"), ("target", "0|0|0")],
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
