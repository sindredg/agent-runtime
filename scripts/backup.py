"""Back up a database of the stack's Postgres, or restore a backup into an empty database.

`make backup` and `make restore BACKUP=<file>` run it (docs/guides/backup.md). The
database is DATABASE, `runtime` when unset. Every command runs in the
`postgres` container through `docker compose exec -T`, as the owner over the
container's socket: no password or URL in an argument, and no file in the
container. The dump leaves on stdout, and a restore reads the file on stdin.

A backup goes to BACKUP_DIR (default `backups`), named
`runtime-<database>-<UTC time>.dump`, mode 600 in a directory of mode 700.
It is written under a `.part` name, read back with `pg_restore --list`,
synced to disk, and renamed only when all passed. A backup that fails or is
stopped before the rename leaves no file (Stops); SIGKILL can leave a
`.part`. If the folder cannot be synced after the rename, the whole `.dump`
stays: its path is printed with a warning, and the command exits 1.

A restore reads only a regular file of the user's that nobody else can
write, and goes only into an empty database with no other session. It
creates the app role without a login when the server has none, then
restores in one transaction, owners and grants included. Its commands run
in a session of their own, so a stop sent to the script's process group
reaches the script alone. A stop before the role ends it with nothing
written; a later one waits for the commit or the rollback. After a failed
restore the database is read again: "rolled back" only if it is as empty as
before. It never creates, drops or empties a database.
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
from typing import IO, Any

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

# Ctrl-C, Ctrl-\, a kill and a closed terminal. Any other fatal signal ends the
# script as SIGKILL does.
STOPS = (signal.SIGINT, signal.SIGQUIT, signal.SIGTERM, signal.SIGHUP)
# Seconds a child gets to end after SIGTERM before it is killed.
KILL_AFTER = 10.0

# What makes a database not empty, in the order of TARGET's counts: objects
# in `public`; schemas besides `public` and the system's, whose names start
# with pg_; default privileges and event triggers, which would change what a
# restore makes; and settings made for the database or a role in it. The
# last count is the sessions on this database other than the check's own.
# Background processes such as autovacuum are not sessions.
NOT_EMPTY = (
    "relations in the schema public",
    "functions in the schema public",
    "types in the schema public",
    "schemas besides public",
    "default privileges",
    "event triggers",
    "settings for the database",
)
TARGET = """
SELECT (SELECT count(*) FROM pg_catalog.pg_class
         WHERE relnamespace = 'public'::pg_catalog.regnamespace),
       (SELECT count(*) FROM pg_catalog.pg_proc
         WHERE pronamespace = 'public'::pg_catalog.regnamespace),
       (SELECT count(*) FROM pg_catalog.pg_type
         WHERE typnamespace = 'public'::pg_catalog.regnamespace),
       (SELECT count(*) FROM pg_catalog.pg_namespace
         WHERE nspname NOT IN ('public', 'information_schema')
           AND nspname !~ '^pg_'),
       (SELECT count(*) FROM pg_catalog.pg_default_acl),
       (SELECT count(*) FROM pg_catalog.pg_event_trigger),
       (SELECT count(*) FROM pg_catalog.pg_db_role_setting
         WHERE setdatabase = (SELECT oid FROM pg_catalog.pg_database
                               WHERE datname = pg_catalog.current_database())),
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
    """A stop signal came. Not an Exception, as KeyboardInterrupt is not."""

    def __init__(self, signum: int) -> None:
        super().__init__(signal.Signals(signum).name)
        self.signum = signum


class Stops:
    """The stop signals of one run.

    The first stop sets all of them to ignored, so a second cannot cut into
    what the first starts, then raises Stopped. While the run defers, it is
    only noted, and `raise_noted` raises it later. Once the run is finished
    it is only noted. A signal ignored at the start, as under nohup, stays
    ignored. The handlers before are put back at the end of a run no stop
    came to; after a stop they stay ignored until the script exits.
    """

    def __init__(self) -> None:
        self.signum: int | None = None
        self.deferring = 0
        self.finished = False
        self._before: dict[int, Any] = {}

    def __enter__(self) -> Stops:
        for signum in STOPS:
            self._before[signum] = signal.getsignal(signum)
            if self._before[signum] is not signal.SIG_IGN:
                signal.signal(signum, self._stop)
        return self

    def __exit__(self, *_: object) -> None:
        if self.signum is not None:
            return
        for signum, before in self._before.items():
            signal.signal(signum, signal.SIG_DFL if before is None else before)

    def _stop(self, signum: int, _frame: object) -> None:
        self.signum = signum
        for each in STOPS:
            signal.signal(each, signal.SIG_IGN)
        if not (self.deferring or self.finished):
            raise Stopped(signum)

    @contextmanager
    def deferred(self) -> Iterator[None]:
        """A stop inside is noted, not raised."""
        self.deferring += 1
        try:
            yield
        finally:
            self.deferring -= 1

    def raise_noted(self) -> None:
        if self.signum is not None:
            raise Stopped(self.signum)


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


def ended(child: subprocess.Popen[bytes]) -> None:
    """Terminate the child, and kill it if it is still there KILL_AFTER seconds later."""
    child.terminate()
    try:
        child.wait(timeout=KILL_AFTER)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait()


def ran(arguments: list[str], stops: Stops, stdin: IO[bytes] | int, stdout: IO[bytes] | int) -> int:
    """Run a command in the container and return its status. A stop ends it first."""
    child = None
    try:
        # Deferred, so that a stop finds the child started and known, or not started.
        with stops.deferred():
            child = subprocess.Popen(  # noqa: S603 - fixed program; a name matched NAME
                [*EXEC, *arguments], stdin=stdin, stdout=stdout
            )
        stops.raise_noted()
        return child.wait()
    finally:
        if child is not None and child.returncode is None:
            with stops.deferred():
                ended(child)


def synced_folder(folder: Path) -> None:
    """Write the folder's entries to disk: the rename of a backup outlives a crash."""
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def psql(name: str, sql: str) -> subprocess.CompletedProcess[str]:
    """Run one statement in the database as the owner. Its rows on stdout, `|` between fields.

    Only a restore runs it. In a session of its own: a stop sent to the
    script's process group does not reach it, and the script decides.
    """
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
        start_new_session=True,
    )


def checked(name: str) -> tuple[list[str], int] | None:
    """What the database holds of NOT_EMPTY, and its other sessions; None if unread."""
    answer = psql(name, TARGET)
    counts = answer.stdout.strip().split("|")
    if (
        answer.returncode != 0
        or len(counts) != len(NOT_EMPTY) + 1
        or not all(count.isdigit() for count in counts)
    ):
        return None
    *found, sessions = (int(count) for count in counts)
    held = [f"{count} {what}" for what, count in zip(NOT_EMPTY, found, strict=True) if count]
    return held, sessions


def backup(env: Mapping[str, str], stops: Stops) -> int:
    name = database(env)
    folder = backup_folder(env)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    final = folder / f"runtime-{name}-{stamp}.dump"
    part = folder / f"{final.name}.part"
    if os.path.lexists(final):
        raise Refused(f"{final} exists already: try again in a second")
    made = False
    try:
        try:
            # Deferred, so that a stop finds the file made and known, or not made.
            with stops.deferred():
                # O_EXCL: never a file that exists, nor a link put in its place.
                fd = os.open(part, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                made = True
            stops.raise_noted()
            with os.fdopen(fd, "wb") as out:
                dump = ["pg_dump", "--format=custom", f"--username={OWNER}", f"--dbname={name}"]
                status = ran(dump, stops, subprocess.DEVNULL, out)
                if status == 0:
                    os.fsync(out.fileno())
            if status != 0:
                raise Refused(f"pg_dump of {name} exited {status}: no backup written")
            with part.open("rb") as written:
                listed = ran(["pg_restore", "--list"], stops, written, subprocess.DEVNULL)
            if listed != 0:
                raise Refused(f"the dump of {name} does not read back: no backup written")
            # From the rename on the backup is whole: a stop changes nothing.
            with stops.deferred():
                part.rename(final)
                made = False
                stops.finished = True
        except BaseException:
            with stops.deferred():
                if made:
                    part.unlink(missing_ok=True)
            raise
    except Stopped:
        # A stop that came as the cleanup above began, before its deferral.
        # Every stop is ignored after the first, so this one runs to its end.
        if made:
            part.unlink(missing_ok=True)
        raise
    # The backup is whole and named. A stop from here is only noted.
    try:
        synced_folder(folder)
    except OSError as failed:
        print(final)
        print(
            f"backup: {folder} could not be synced ({failed}):"
            f" {final.name} is whole, but may not outlive a crash of the host",
            file=sys.stderr,
        )
        return 1
    print(final)
    return 0


def opened_backup(source: str) -> IO[bytes]:
    """BACKUP opened: only a regular file of the user's that nobody else can write.

    A restore runs it as a superuser. The checks read the file opened, not its name.
    """
    try:
        # O_NONBLOCK: a FIFO does not hang the open; it is refused below.
        fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as error:
        if os.path.islink(source):
            raise Refused(f"{source} is a symbolic link: name the file itself") from error
        raise
    found = os.fstat(fd)
    problem = None
    if not stat.S_ISREG(found.st_mode):
        problem = "is not a regular file"
    elif found.st_uid != os.geteuid():
        problem = "belongs to another user"
    elif found.st_mode & 0o022:
        problem = f"can be written by its group or others (mode {found.st_mode & 0o777:o})"
    if problem:
        os.close(fd)
        raise Refused(f"{source} {problem}: restore only a file nobody else could change")
    os.set_blocking(fd, True)
    return os.fdopen(fd, "rb")


def restore(env: Mapping[str, str], stops: Stops) -> int:
    name = database(env)
    if name in SERVER_DATABASES:
        raise UsageError(f"{name} is a database of the server itself: restore into another")
    source = env.get("BACKUP", "")
    if not source:
        raise UsageError("name the backup: make restore BACKUP=backups/<file>.dump")
    # Opened first: a file that cannot be read changes nothing. From here a
    # stop waits: before the role or the restore starts it stops the command
    # with nothing written; after, it waits for the commit or the rollback.
    with opened_backup(source) as dump, stops.deferred():
        target = checked(name)
        if target is None:
            raise Refused(f"could not check the database {name}: nothing restored")
        held, sessions = target
        if held:
            raise Refused(
                f"{name} holds {', '.join(held)}: a restore goes only into an empty database"
            )
        if sessions:
            raise Refused(f"{sessions} other sessions are connected to {name}: nothing restored")
        stops.raise_noted()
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
            start_new_session=True,
        ).returncode
        if restored == 0:
            print(f"restored {source} into {name}")
        else:
            # The docker command's status is not the end of the work in the
            # container: say "rolled back" only if the database is as before.
            print(f"restore: pg_restore exited {restored}{after(name)}", file=sys.stderr)
    # A stop that came during the restore is told after its outcome.
    stops.raise_noted()
    return 0 if restored == 0 else 1


def after(name: str) -> str:
    """The end of the line for a failed restore, from the database read again."""
    target = checked(name)
    if target == ([], 0):
        return f": rolled back, {name} is as it was"
    if target is None:
        found = "could not be read again"
    else:
        held, sessions = target
        shown = [*held, f"{sessions} other sessions"] if sessions else held
        found = "now has " + ", ".join(shown)
    return f", and {name} {found}: the outcome is not known, look at {name} before the next step"


def main(arguments: list[str]) -> int:
    commands = {"backup": backup, "restore": restore}
    if len(arguments) != 1 or arguments[0] not in commands:
        print("usage: backup.py backup|restore", file=sys.stderr)
        return 2
    command = arguments[0]
    try:
        with Stops() as stops:
            return commands[command](os.environ, stops)
    except UsageError as error:
        print(f"{command}: {error}", file=sys.stderr)
        return 2
    except (Refused, OSError) as error:
        print(f"{command}: {error}", file=sys.stderr)
        return 1
    except (Stopped, KeyboardInterrupt) as stop:
        signum = stop.signum if isinstance(stop, Stopped) else signal.SIGINT
        print(f"{command}: stopped by {signal.Signals(signum).name}", file=sys.stderr)
        # As a shell reports a command a signal ended.
        return 128 + signum


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
