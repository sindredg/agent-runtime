"""Back up a database of the stack's Postgres, or restore a backup into an empty database.

`make backup` and `make restore BACKUP=<file>` run it (docs/backup.md). The
database is DATABASE, `runtime` when unset. Every command runs in the
`postgres` container through `docker compose exec -T`, as the owner over the
container's socket: no password or URL in an argument, and no file in the
container. The dump leaves on stdout, and a restore reads the file on stdin.

A backup goes to BACKUP_DIR (default `backups`), named
`runtime-<database>-<UTC time>.dump`, mode 600 in a directory of mode 700.
It is written under a `.part` name, read back with `pg_restore --list`, and
renamed only when both passed. A failed backup leaves no file, and so does
one stopped by SIGINT, SIGTERM or SIGHUP. SIGKILL can leave a `.part`.

A restore goes only into an empty database: no relation in the schema
`public`, no other schema, no default privileges and no other session. It
creates the app role without a login when the server has none, then
restores in one transaction, owners and grants included. It never creates,
drops or empties a database.
"""

import os
import re
import signal
import stat
import subprocess
import sys
from collections.abc import Iterator, Mapping
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path

# A database name, passed to the tools as an argument of its own and never
# through a shell. Without `=`, libpq cannot take it for a connection string.
NAME = re.compile(r"[a-z][a-z0-9_]{0,62}")
# The server's own databases: no restore goes into them. Every database made
# later starts as a copy of template1. A backup of them only reads.
SERVER_DATABASES = frozenset({"postgres", "template0", "template1"})
DEFAULT_DATABASE = "runtime"
DEFAULT_FOLDER = "backups"
# The owner, as the stack's postgres service creates it.
OWNER = "runtime"
# -T: no terminal. One would rewrite bytes of the dump on their way out.
EXEC = ["docker", "compose", "exec", "-T", "postgres"]
# What kill, timeout and a closed terminal send. Each raises Stopped during a
# backup, so its `.part` goes; SIGINT raises KeyboardInterrupt already.
STOPS = (signal.SIGTERM, signal.SIGHUP)

# The relations in `public`; the schemas besides `public` and the system's,
# whose names start with pg_; the default privileges, which would add grants
# to the restored tables; and the sessions on this database other than the
# check's own. Background processes such as autovacuum are not sessions.
TARGET = """
SELECT (SELECT count(*) FROM pg_catalog.pg_class
         WHERE relnamespace = 'public'::pg_catalog.regnamespace),
       (SELECT count(*) FROM pg_catalog.pg_namespace
         WHERE nspname NOT IN ('public', 'information_schema')
           AND nspname !~ '^pg_'),
       (SELECT count(*) FROM pg_catalog.pg_default_acl),
       (SELECT count(*) FROM pg_catalog.pg_stat_activity
         WHERE datname = pg_catalog.current_database()
           AND pid <> pg_catalog.pg_backend_pid()
           AND backend_type = 'client backend')
"""

# The statement of migration 0006. A role belongs to the server, and the
# dump's grants need it. The migrate service sets its login on the next start.
APP_ROLE = """
DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'runtime_app') THEN
        CREATE ROLE runtime_app NOLOGIN;
    END IF;
END
$$
"""


class UsageError(Exception):
    """The command was given something it does not take."""


class Refused(Exception):
    """The command stopped. Nothing was written, or a restore was rolled back."""


class Stopped(BaseException):
    """A signal stopped the backup. Not an Exception, as KeyboardInterrupt is not."""

    def __init__(self, signum: int) -> None:
        super().__init__(signal.Signals(signum).name)
        self.signum = signum


def database(env: Mapping[str, str]) -> str:
    name = env.get("DATABASE", DEFAULT_DATABASE)
    if not NAME.fullmatch(name):
        raise UsageError(
            "DATABASE must be a lower-case letter, then up to 62 lower-case letters,"
            " digits or underscores"
        )
    return name


def backup_folder(env: Mapping[str, str]) -> Path:
    """BACKUP_DIR, made with mode 700 if missing. One that exists is only checked."""
    given = env.get("BACKUP_DIR", DEFAULT_FOLDER)
    if not given:
        raise UsageError("BACKUP_DIR is empty: name a folder, or leave it unset for backups/")
    folder = Path(given)
    # Made here, it is 700 less the umask: never open to others.
    with suppress(FileExistsError):
        folder.mkdir(mode=0o700, parents=True)
    found = folder.lstat()
    if stat.S_ISLNK(found.st_mode):
        raise Refused(f"{folder} is a symbolic link: name the folder itself")
    if not stat.S_ISDIR(found.st_mode):
        raise Refused(f"{folder} is not a folder")
    if found.st_uid != os.geteuid():
        raise Refused(f"{folder} belongs to another user")
    if found.st_mode & 0o077:
        raise Refused(
            f"{folder} is open to its group or others (mode {found.st_mode & 0o777:o}):"
            " make it mode 700, or name another folder"
        )
    return folder


def _stop(signum: int, _frame: object) -> None:
    raise Stopped(signum)


@contextmanager
def stopping() -> Iterator[None]:
    """SIGTERM and SIGHUP raise Stopped inside. One ignored, as under nohup, stays ignored."""
    before = {signum: signal.getsignal(signum) for signum in STOPS}
    try:
        for signum, old in before.items():
            if old is not signal.SIG_IGN:
                signal.signal(signum, _stop)
        yield
    finally:
        for signum, old in before.items():
            signal.signal(signum, signal.SIG_DFL if old is None else old)


@contextmanager
def held() -> Iterator[None]:
    """SIGINT, SIGTERM and SIGHUP wait inside, and arrive at its end."""
    before = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT, *STOPS})
    try:
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, before)


def dumped(name: str, out: int) -> int:
    """pg_dump's exit status. A child still running when this is left is ended first."""
    child = subprocess.Popen(  # noqa: S603 - fixed program; the name matched NAME
        [*EXEC, "pg_dump", "--format=custom", f"--username={OWNER}", f"--dbname={name}"],
        stdin=subprocess.DEVNULL,
        stdout=out,
    )
    try:
        return child.wait()
    finally:
        if child.returncode is None:
            child.terminate()
            try:
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()


def psql(name: str, sql: str) -> subprocess.CompletedProcess[str]:
    """Run one statement in the database as the owner. Its rows on stdout, `|` between fields."""
    return subprocess.run(  # noqa: S603 - fixed program; the name matched NAME
        [
            *EXEC,
            "psql",
            "--no-psqlrc",
            "--quiet",
            "--tuples-only",
            "--no-align",
            "--set=ON_ERROR_STOP=1",
            f"--username={OWNER}",
            f"--dbname={name}",
            f"--command={sql}",
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        text=True,
        check=False,
    )


def backup(env: Mapping[str, str]) -> int:
    name = database(env)
    folder = backup_folder(env)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    final = folder / f"runtime-{name}-{stamp}.dump"
    part = folder / f"{final.name}.part"
    if os.path.lexists(final):
        raise Refused(f"{final} exists already: try again in a second")
    made = False
    with stopping():
        try:
            # Held, so that a stop finds the file made and known, or not made.
            with held():
                # O_EXCL: never a file that exists, nor a link put in its place.
                fd = os.open(part, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                made = True
            with os.fdopen(fd, "wb") as out:
                status = dumped(name, out.fileno())
            if status != 0:
                raise Refused(f"pg_dump of {name} exited {status}: no backup written")
            with part.open("rb") as dump:
                listed = subprocess.run(  # noqa: S603 - fixed program
                    [*EXEC, "pg_restore", "--list"],
                    stdin=dump,
                    stdout=subprocess.DEVNULL,
                    check=False,
                )
            if listed.returncode != 0:
                raise Refused(f"the dump of {name} does not read back: no backup written")
            part.rename(final)
        except BaseException:
            if made:
                part.unlink(missing_ok=True)
            raise
    print(final)
    return 0


def restore(env: Mapping[str, str]) -> int:
    name = database(env)
    if name in SERVER_DATABASES:
        raise UsageError(f"{name} is a database of the server itself: restore into another")
    source = env.get("BACKUP", "")
    if not source:
        raise UsageError("name the backup: make restore BACKUP=backups/<file>.dump")
    # Opened first: a file that cannot be read changes nothing.
    with Path(source).open("rb") as dump:
        checked = psql(name, TARGET)
        counts = checked.stdout.strip().split("|")
        if checked.returncode != 0 or len(counts) != 4 or not all(c.isdigit() for c in counts):
            raise Refused(f"could not check the database {name}: nothing restored")
        relations, schemas, defaults, sessions = (int(count) for count in counts)
        empty_only = "a restore goes only into an empty database"
        if relations:
            raise Refused(f"{name} holds {relations} relations in the schema public: {empty_only}")
        if schemas:
            raise Refused(f"{name} holds {schemas} schemas besides public: {empty_only}")
        if defaults:
            raise Refused(f"{name} sets {defaults} default privileges: {empty_only}")
        if sessions:
            raise Refused(f"{sessions} other sessions are connected to {name}: nothing restored")
        if psql(name, APP_ROLE).returncode != 0:
            raise Refused("could not create the role runtime_app: nothing restored")
        restored = subprocess.run(  # noqa: S603 - fixed program; the name matched NAME
            [
                *EXEC,
                "pg_restore",
                "--single-transaction",
                "--exit-on-error",
                f"--username={OWNER}",
                f"--dbname={name}",
            ],
            stdin=dump,
            check=False,
        )
    if restored.returncode != 0:
        raise Refused(f"pg_restore exited {restored.returncode}: rolled back, {name} is as it was")
    print(f"restored {source} into {name}")
    return 0


def main(arguments: list[str]) -> int:
    commands = {"backup": backup, "restore": restore}
    if len(arguments) != 1 or arguments[0] not in commands:
        print("usage: backup.py backup|restore", file=sys.stderr)
        return 2
    command = arguments[0]
    try:
        return commands[command](os.environ)
    except UsageError as error:
        print(f"{command}: {error}", file=sys.stderr)
        return 2
    except (Refused, OSError) as error:
        print(f"{command}: {error}", file=sys.stderr)
        return 1
    except Stopped as stopped:
        print(f"{command}: stopped by {stopped}", file=sys.stderr)
        # As a shell reports a command a signal ended.
        return 128 + stopped.signum


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
