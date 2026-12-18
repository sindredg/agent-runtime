"""Back up a database of the stack's Postgres, or restore a backup into an empty database.

`make backup` and `make restore BACKUP=<file>` run it (docs/backup.md). The
database is DATABASE, `runtime` when unset. Every command runs in the
`postgres` container through `docker compose exec -T`, as the owner over the
container's socket: no password or URL in an argument, and no file in the
container. The dump leaves on stdout, and a restore reads the file on stdin.

A backup goes to BACKUP_DIR (default `backups`), named
`runtime-<database>-<UTC time>.dump`, mode 600 in a directory of mode 700.
It is written under a `.part` name, read back with `pg_restore --list`, and
renamed only when both passed. A failed backup leaves no file.

A restore goes only into a database with no relation in the schema `public`
and no other session. It creates the app role without a login when the
server has none, then restores in one transaction, owners and grants
included. It never creates, drops or empties a database.
"""

import os
import re
import subprocess
import sys
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path

# A database name, passed to the tools as an argument of its own and never
# through a shell. Without `=`, libpq cannot take it for a connection string.
NAME = re.compile(r"[a-z][a-z0-9_]{0,62}")
DEFAULT_DATABASE = "runtime"
DEFAULT_FOLDER = "backups"
# The owner, as the stack's postgres service creates it.
OWNER = "runtime"
# -T: no terminal. One would rewrite bytes of the dump on their way out.
EXEC = ["docker", "compose", "exec", "-T", "postgres"]

# The relations in `public`, and the sessions on this database other than
# the check's own. Background processes such as autovacuum are not sessions.
TARGET = """
SELECT (SELECT count(*) FROM pg_catalog.pg_class
         WHERE relnamespace = 'public'::pg_catalog.regnamespace),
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


def database(env: Mapping[str, str]) -> str:
    name = env.get("DATABASE", DEFAULT_DATABASE)
    if not NAME.fullmatch(name):
        raise UsageError(
            "DATABASE must be a lower-case letter, then up to 62 lower-case letters,"
            " digits or underscores"
        )
    return name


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
    folder = Path(env.get("BACKUP_DIR", DEFAULT_FOLDER))
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    # mkdir leaves a directory that exists as it was.
    folder.chmod(0o700)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    final = folder / f"runtime-{name}-{stamp}.dump"
    part = folder / f"{final.name}.part"
    if final.exists():
        raise Refused(f"{final} exists already: try again in a second")
    # O_EXCL: never a file that exists, nor a link put in its place.
    fd = os.open(part, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(fd, "wb") as out:
            dumped = subprocess.run(  # noqa: S603 - fixed program; the name matched NAME
                [*EXEC, "pg_dump", "--format=custom", f"--username={OWNER}", f"--dbname={name}"],
                stdin=subprocess.DEVNULL,
                stdout=out,
                check=False,
            )
        if dumped.returncode != 0:
            raise Refused(f"pg_dump of {name} exited {dumped.returncode}: no backup written")
        with part.open("rb") as dump:
            listed = subprocess.run(  # noqa: S603 - fixed program
                [*EXEC, "pg_restore", "--list"], stdin=dump, stdout=subprocess.DEVNULL, check=False
            )
        if listed.returncode != 0:
            raise Refused(f"the dump of {name} does not read back: no backup written")
        part.rename(final)
    except BaseException:
        part.unlink(missing_ok=True)
        raise
    print(final)
    return 0


def restore(env: Mapping[str, str]) -> int:
    name = database(env)
    source = env.get("BACKUP", "")
    if not source:
        raise UsageError("name the backup: make restore BACKUP=backups/<file>.dump")
    # Opened first: a file that cannot be read changes nothing.
    with Path(source).open("rb") as dump:
        checked = psql(name, TARGET)
        counts = checked.stdout.strip().split("|")
        if checked.returncode != 0 or len(counts) != 2 or not all(c.isdigit() for c in counts):
            raise Refused(f"could not check the database {name}: nothing restored")
        relations, sessions = (int(count) for count in counts)
        if relations:
            raise Refused(
                f"{name} holds {relations} relations in the schema public:"
                " a restore goes only into an empty database"
            )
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


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
