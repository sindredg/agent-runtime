# 0056: Back up Postgres as a logical dump, and restore it only into an empty database

Status: accepted, 2026-12-18.

![A logical dump, chosen, returns the database to the dump's snapshot while the stack runs. A base backup with WAL returns it to any archived point. A volume snapshot needs Postgres stopped or a crash-consistent copy.](../diagrams/backup-options.svg)

## Context

Postgres holds every job and the step log, in one Docker volume on one host.
Nothing backed it up. A restore has to bring back the chain's hashes and
heads as stored, the app role's grants, and the triggers that refuse a change
([0013](0013-chain-the-step-log-and-split-the-database-roles.md),
[0015](0015-keep-the-chains-trigger-to-the-owner-and-the-steps-table.md)).

`make up` always migrates. So the database an operator would restore into
most often has every table and no job. Roles belong to the server, not to
the database, so a dump does not hold `runtime_app`.

## Options

| Option | For | Against |
|---|---|---|
| A logical dump: `pg_dump` and `pg_restore` | Tools of the image. One file; runs while the stack runs. | Returns to the dump's moment only |
| A base backup with archived WAL | Point-in-time recovery | An archive to keep, a second process, and a larger design |
| A snapshot of the volume | Copies everything at once | Postgres stopped, or a crash-consistent copy the host must provide |

## Decision

- A logical dump in the custom format, through `docker compose exec -T` in
  the `postgres` container, as the owner over its socket. No password or URL
  in an argument; the dump on stdout, no file in the container.
- The file is created with mode 600 under a temporary name, read back with
  `pg_restore --list`, synced, and renamed only then. A failure or a stop before the rename removes it.
- A restore reads only a file of the user's that nobody else can write,
  into an empty database with no other session. It creates `runtime_app`
  without a login if the server has none, then runs `pg_restore
  --single-transaction` with the dump's owners and grants. A stop waits for its end.
- Never data only, triggers off or a clean first. The restore stops nothing,
  and creates or drops no database.
- A standard-library script behind `make backup` and `make restore`, the
  database name checked against a pattern and passed through the environment.

## Consequences

- No point-in-time recovery. Jobs after the backup are lost, and the jobs
  that were open resume from it: a tool call can run again with a new operation id.
- `pg_restore` creates the triggers after the rows. The chain's trigger never
  fires on them, so the stored hashes and heads arrive unchanged and verify.
- `migrate` sets the role's login on the next `make up`, as on every start.
- The chain cannot tell a restore from a rolled-back log
  ([0013](0013-chain-the-step-log-and-split-the-database-roles.md#consequences)).
  The backup's time, outside the database, can.
- A migrated database is refused. A new volume is restored with `postgres`
  started alone, before `make up`. A damaged `runtime` is moved aside by hand.
- A restore runs the file as the owner, a superuser, and trusts it. A
  changed file can read every database, change anything and run a program in
  the container. So a backup is kept where only the stack's user can write; a
  signature kept beside the file would fall with it.
- All three options need the same Postgres major version: a step's hash is
  over the text Postgres prints for `jsonb`.
- The backup holds Postgres only, not the workspaces or skills.
  [Backup and restore](../guides/backup.md) states the limits.
