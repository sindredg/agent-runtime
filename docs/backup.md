# Backup and restore

`make backup` writes a database of the stack's Postgres to a file. `make
restore` loads such a file into an empty database. Both run
`scripts/backup.py`, which runs each step in the `postgres` container as the
owner, over the container's socket. The reasons are in [ADR 0056](adr/0056-back-up-postgres-as-a-logical-dump-and-restore-only-into-an-empty-database.md).

![Backup: pg_dump in the container, a new file of mode 600, read back, then named .dump. Restore: check the target, create runtime_app if missing, restore in one transaction, then make up.](diagrams/backup-restore.svg)

## Commands

| Command | What it does |
|---|---|
| `make backup` | Dumps `runtime` to `backups/runtime-runtime-<UTC time>.dump` and prints the path |
| `make backup DATABASE=<name>` | The same for another database of the server |
| `make restore BACKUP=<file>` | Restores the file into `runtime`, if it is empty and nobody else is connected |
| `make restore BACKUP=<file> DATABASE=<name>` | The same into another empty database |

- `DATABASE` is a lower-case letter, then up to 62 lower-case letters,
  digits or underscores. Anything else is refused before Docker runs. A
  restore also refuses the server's own `postgres`, `template0` and `template1`.
- `BACKUP_DIR` puts the backups in another folder. Keep it outside the
  checkout: git and the image build leave out `backups/` only. A folder it
  makes gets mode 700. One that exists has to be the user's own, mode 700 and
  not a link, or the backup is refused and the folder left as it was.
- The stack's `postgres` service has to run. The API and the workers may run during a backup.

`scripts/backup.py` exits 0 when done and 1 when refused or failed. It exits
2 for a `DATABASE` or `BACKUP_DIR` it does not take, or no `BACKUP`, and 128
plus the signal's number when a signal stopped it. `make` reports every
failure as 2. The reason is on stderr.

## What a backup holds

Everything in the database: every job's spec and every step, so every
prompt, model response and tool result, the hashes of the step log, the
questions waiting for a person, the schema and the grants. Treat a backup
as the database itself.

- The file is created with mode 600, in a folder of mode 700. Git ignores `backups/`.
- `pg_dump` writes Postgres's custom format to stdout through `docker
  compose exec -T`. No terminal, which would change bytes, and no file in the container.
- The file is written under a `.part` name, read back with `pg_restore
  --list`, and only then named `.dump`. A failure removes it, and so does
  Ctrl-C, SIGTERM or SIGHUP. SIGKILL can leave a `.part`, never a `.dump`.
- The dump is one snapshot, and a step and its job's head are written in one
  transaction: a backup of a running stack holds whole chains. Tested on a quiet database only.
- Not in it: the roles, and the grants and settings of the database itself.

## Restore

A restore goes only into an empty database: no relation (a table, an index)
in the schema `public`, no other schema, no default privileges, and no other
session. Anything else is refused before anything is written. Then:

1. `runtime_app` is created without a login, if the server has none. It is
   the statement of migration 0006; the dump's grants need the role.
2. `pg_restore --single-transaction` loads the schema, the rows, then the
   indexes, triggers, keys and grants, with the dump's owners. A failure
   rolls all of it back.
3. `make up` runs `migrate`. It finds the schema at its revision, changes
   nothing, and sets the login of `runtime_app`.

The chain's insert trigger is created after the rows, so the restored hashes
and heads are the dumped ones. `runtime verify --all` checks them on the copy.

### Onto a new volume

On a new host, or after `make clean` deleted the volume:

1. Start Postgres alone, and wait until it answers over TCP. On a new volume
   the image first runs a set-up server on the socket only, then stops it.

   ```sh
   export DOCKER_GID=$(stat -c %g /var/run/docker.sock)
   docker compose up --detach --wait postgres
   until docker compose exec -T postgres pg_isready --host=127.0.0.1 --quiet; do sleep 1; done
   ```

2. `make restore BACKUP=backups/<file>.dump`.
3. `make up`.

Not `make up` first: `migrate` would create the tables, and the restore
would refuse the database.

### A damaged `runtime`

The commands never drop or rename a database. Stop the stack (`make down`)
and start `postgres` alone as above. Then move the damaged database aside
from the database `postgres`, as Postgres renames no database a session is
connected to:

```sh
docker compose exec -T postgres psql --username=runtime --dbname=postgres \
  --command='ALTER DATABASE runtime RENAME TO runtime_damaged' \
  --command='CREATE DATABASE runtime'
```

Restore, then `make up`. These steps were run once by hand; no test runs them yet ([issue 544](https://github.com/sindredg/agent-runtime/issues/544)).

## A restore or a rolled-back log

The chain cannot tell them apart. In a restored database every log ends
earlier, and every head matches its log ([what the chain does not catch](step-log-chain.md#what-it-does-not-catch)).

The backup's time is in the file's name, which stays with the file and
outside the database. A restore of that file has no step from between that
time and the restore. Nothing checks this, and a renamed file loses it.

## Limits

- No point-in-time recovery. A restore loses every job and step written after the backup.
- A restore resumes every job that was not final at the backup, from that
  point. A tool call made after the backup can run again, with a new
  operation id: "An unsafe tool call does not run twice without approval" does not hold across a restore.
- A job whose deadline passed by then fails when a worker sees it.
- A restore runs the file as the owner, a superuser. A changed or foreign
  file can change anything on the server. Restore only a file this tool
  made and nobody else could write: who can write a backup can change the database.
- Nothing runs `make backup` on a schedule or removes old files. A backup is
  not encrypted, and stays on the stack's host until someone copies it away.
- Postgres only: not the `workspaces` volume, a skills volume or `.env`.
- The same Postgres major version only. A step's hash depends on how Postgres prints `jsonb` ([ADR 0013](adr/0013-chain-the-step-log-and-split-the-database-roles.md#consequences)).
- Tested with the stack's owner `runtime`, a superuser, on both servers. The
  restore keeps the dump's owners, so the target server needs that role.
- The read-back reads the archive's table of contents only. A changed byte or
  a dump cut short in its rows passes it; the restore finds it and rolls back.
- A stop ends the `docker` command, not `pg_dump` in the container. One that
  waited on a lock waited on, and ended once it had it. Checked by hand, not by a test.
- The session check is one moment. A session that connects after it is not seen.
- A `runtime_app` that exists keeps its attributes: the restore checks its
  name only ([what the roles do not protect](database-roles.md#what-this-does-not-protect)).
- A `runtime_app` created by a restore that then fails stays, without a login.

## Tests

[The integration test](../tests/integration/test_backup.py) backs up a
database the worker code filled. It restores it into an empty database, and
onto a server that never had `runtime_app`, and compares every table, the
schema and the chain. It also checks the refusals and a restore cut short.

[A unit test](../tests/unit/test_backup.py) runs the script against a stand-in
`docker`: the file and folder bounds, a stop by each signal, and `make
backup` and `make restore` with values that hold make or shell code.
