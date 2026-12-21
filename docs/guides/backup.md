# Backup and restore

`make backup` writes a database of the stack's Postgres to a file. `make
restore` loads such a file into an empty database. Both run
`scripts/backup.py`, which runs each step in the `postgres` container as the
owner, over the container's socket. The reasons are in [ADR 0056](../adr/0056-back-up-postgres-as-a-logical-dump-and-restore-only-into-an-empty-database.md).

![Backup: pg_dump in the container, a new file of mode 600, read back, then named .dump. Restore: check the target, create runtime_app if missing, restore in one transaction, then make up.](../diagrams/backup-restore.svg)

## Commands

| Command | What it does |
|---|---|
| `make backup` | Dumps `runtime` to `backups/runtime-runtime-<UTC time>.dump` and prints the path |
| `make backup DATABASE=<name>` | The same for another database of the server |
| `make restore BACKUP=<file>` | Restores the file into `runtime`, if it is empty and nobody else is connected |
| `make restore BACKUP=<file> DATABASE=<name>` | The same into another empty database |

- `DATABASE` is a lower-case letter, then up to 62 lower-case letters, digits or underscores.
  A restore also refuses the server's own `postgres`, `template0` and `template1`.
- `BACKUP_DIR` puts the backups in another folder. Keep it outside the
  checkout: git ignores `backups/` only, and a folder under `src/` would go
  into the image. A folder it makes gets mode 700. One that exists has to be
  the user's own, mode 700 and not a link, or the backup is refused and the folder left as it was.
- `BACKUP` has to be a regular file of the user's that nobody else can
  write, not a link. The checks read the folder and the file, not the folders above them.
- The stack's `postgres` service has to run. The API and the workers may run during a backup.

`scripts/backup.py` exits 0 when done and 1 when refused or failed. It exits 2 for a `DATABASE`
it does not take, an empty `BACKUP_DIR` or no `BACKUP`, and 128 plus the signal's number when
a stop ended it. `make` reports every failure as 2. The reason is on stderr.

## What a backup holds

Everything in the database: every job's spec and step, so every prompt,
model response and tool result, the chain's hashes, the schema and the
grants. Treat a backup as the database itself.

- `pg_dump` writes Postgres's custom format to stdout through `docker
  compose exec -T`. No terminal, which would change bytes, and no file in the container.
- The file is created with mode 600 under a `.part` name, read back with
  `pg_restore --list`, synced to disk, and only then named `.dump`. If the folder
  cannot be synced after, the path is printed with a warning and the exit status is 1.
- A failure removes the `.part`, and so does a stop before the rename:
  Ctrl-C, `Ctrl-\`, SIGTERM or SIGHUP. A stop from the rename on keeps the
  whole `.dump`, prints its path and exits 0. SIGKILL, and any other signal
  that ends a process, can leave a `.part`, never a cut `.dump`.
- The dump is one snapshot, and a step and its job's head are written in one
  transaction: a backup of a running stack holds whole chains. Tested on a quiet database only.
- Not in it: the roles, and the grants and settings of the database itself.

## Restore

A restore goes only into an empty database with no other session. Empty:
no relation (a table, an index), function or type in the schema `public`,
no other schema, and no default privileges, event trigger or settings made
for the database. Anything else is refused before anything is written. Then:

1. `runtime_app` is created without a login, if the server has none. It is
   the statement of migration 0006; the dump's grants need the role.
2. `pg_restore --single-transaction` loads the schema, the rows, then the
   indexes, triggers, keys and grants, with the dump's owners. A failure
   rolls all of it back.
3. `make up` runs `migrate`. It finds the schema at its revision, changes
   nothing, and sets the login of `runtime_app`.

The chain's insert trigger is created after the rows, so the restored hashes
and heads are the dumped ones. `runtime verify --all` checks them on the copy.

A restore cannot be stopped midway: Ctrl-C or a closed terminal reaches the script
alone. A stop before the role is created ends it with nothing written. A later one
waits for the commit or the rollback, says which, and exits 128 plus its number. Until then
it prints nothing, also when the restore hangs ([issue 547](https://github.com/sindredg/agent-runtime/issues/547)).

A failed `pg_restore` is followed by one check: "rolled back" if the target is as empty as
before, else what it holds and that the outcome is not known. It misses a `pg_restore` that
has not connected yet and can still commit ([issue 549](https://github.com/sindredg/agent-runtime/issues/549)).
A fatal signal such as SIGKILL leaves the restore to end in the container.

### Onto a new volume (a new host, or after `make clean`)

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

Neither command drops or renames a database. Stop the stack (`make down`)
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

The chain cannot tell them apart: in a restored database every log ends
earlier, and every head matches it ([what the chain does not catch](../components/step-log-chain.md#what-it-does-not-catch)).
The backup's time is in the file's name, outside the database: a restore has
no step from after it. Nothing checks this, and a renamed file loses it.

## Limits

- No point-in-time recovery. A restore loses every job and step written after the backup.
- A restore resumes every job that was not final at the backup, from that
  point. A tool call made after the backup can run again, with a new
  operation id: "An unsafe tool call does not run twice without approval" does not hold across a restore.
- Tokens spent and a cancel made after the backup are forgotten: a job can spend the rest of
  its budget again, and a cancelled one runs on. One whose deadline passed fails when a worker sees it.
- A restore runs the file as the owner, a superuser. A changed or foreign
  file can read every database of the server, change anything on it, and run
  a program in the container. Restore only a file this tool made and nobody
  else could write: who can write a backup can change the database.
- Nothing runs `make backup` on a schedule or removes old files. A backup is
  not encrypted, and stays on the stack's host until someone copies it away.
- Postgres only: not the `workspaces` volume, a skills volume or `.env`.
- The same Postgres major version only. A step's hash depends on how Postgres prints `jsonb` ([ADR 0013](../adr/0013-chain-the-step-log-and-split-the-database-roles.md#consequences)).
- Tested with the stack's owner `runtime`, a superuser, on both servers. The
  restore keeps the dump's owners, so the target server needs that role.
- The read-back reads the archive's table of contents only. A changed byte or
  a dump cut short in its rows passes it; the restore finds it and rolls back.
- A stop ends the `docker` command, not `pg_dump` in the container. A `pg_dump` that
  waits for a lock stays in the container until it gets it, then ends. Checked by hand, not by a test.
- The session check is one moment. A session that connects after it is not seen. The stack's own
  health check counts, so a restore can be refused by chance ([issue 548](https://github.com/sindredg/agent-runtime/issues/548)).
- A `runtime_app` that exists keeps its attributes: the restore checks its
  name only ([what the roles do not protect](../components/database-roles.md#what-this-does-not-protect)).
- A `runtime_app` created by a restore that then fails stays, without a login.

## Tests

[The integration test](../../tests/integration/test_backup.py) restores a filled database into an empty one and onto a
new server, and checks the refusals. [A unit test](../../tests/unit/test_backup.py) runs the script against a stand-in `docker`.
