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
  digits or underscores. Anything else is refused before Docker runs.
- `BACKUP_DIR` puts the backups somewhere other than `backups/`.
- Exit status 0: done. 1: refused or failed. 2: `DATABASE` outside the pattern, or no `BACKUP` named.
- The stack's `postgres` service has to run. The API and the workers may run during a backup.

## What a backup holds

Everything in the database: every job's spec and every step, so every
prompt, model response and tool result, the hashes of the step log, the
questions waiting for a person, the schema and the grants. Treat a backup
as the database itself.

- The file is created with mode 600, in a folder of mode 700. Git ignores `backups/`.
- `pg_dump` writes Postgres's custom format to stdout through `docker
  compose exec -T`. No terminal, which would change bytes, and no file in the container.
- The file is written under a `.part` name, read back with `pg_restore
  --list`, and only then named `.dump`. A failure removes it.
- The dump is one snapshot, and a step and its job's head are written in one
  transaction: a backup of a running stack holds whole chains. Tested on a quiet database only.

## Restore

A restore goes only into a database with no relation (a table, an index)
in the schema `public`, and no other session. Anything else is refused
before anything is written. Then:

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

1. Start Postgres alone: `DOCKER_GID=$(stat -c %g /var/run/docker.sock)
   docker compose up --detach --wait postgres`. Its image makes an empty `runtime`.
2. `make restore BACKUP=backups/<file>.dump`.
3. `make up`.

Not `make up` first: `migrate` would create the tables, and the restore
would refuse the database.

### A damaged `runtime`

The commands never drop or rename a database. Stop the stack (`make down`),
start `postgres` alone as above, and move the damaged database aside in
`psql` as `runtime`: `ALTER DATABASE runtime RENAME TO runtime_damaged`, then
`CREATE DATABASE runtime`. Restore, then `make up`. These steps are not tested.

## A restore or a rolled-back log

The chain cannot tell them apart. In a restored database every log ends
earlier, and every head matches its log ([what the chain does not catch](step-log-chain.md#what-it-does-not-catch)).

The backup's time can, as it is kept outside the database, in the file's
name. A restore of that file has no step from between that time and the
restore; a log cut back to another point matches no backup. Nothing checks this.

## Limits

- No point-in-time recovery. A restore loses every job and step written after the backup.
- A restore resumes every job that was not final at the backup, from that
  point. A tool call made after the backup can run again, with a new
  operation id. "An unsafe tool call does not run twice" does not hold across a restore.
- A job whose deadline passed by then fails when a worker sees it.
- Postgres only: not the `workspaces` volume, a skills volume or `.env`.
- The same Postgres major version only. A step's hash depends on how Postgres prints `jsonb` ([ADR 0013](adr/0013-chain-the-step-log-and-split-the-database-roles.md#consequences)).
- Tested with the stack's owner `runtime`, a superuser, on both servers. The
  restore keeps the dump's owners, so the target server needs that role.
- The read-back checks the archive's table of contents. A byte changed in a table's rows shows only at a restore.
- The session check is one moment. A session that connects after it is not seen.
- A `runtime_app` created by a restore that then fails stays, without a login.

## Tests

[The integration test](../tests/integration/test_backup.py) backs up a
database the worker code filled. It restores it into an empty database, and
onto a server that never had `runtime_app`, and compares every table, the
schema and the chain. It also checks the refusals and a restore cut short.

[A unit test](../tests/unit/test_backup.py) runs the script against a stand-in
`docker`. The `make` targets are wrappers around the script; no test runs them.
