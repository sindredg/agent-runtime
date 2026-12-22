# Database roles

Two Postgres roles. The owner runs the migrations. The API and the worker
connect as `runtime_app`, which may add steps but not change them. The
reasons are in [ADR 0013](../adr/0013-chain-the-step-log-and-split-the-database-roles.md).

```mermaid
flowchart LR
    M[migrate] -->|as runtime: owner, superuser.<br/>Creates runtime_app, grants its rights,<br/>sets its login| DB[(postgres)]
    A[api] --> C{start check:<br/>is the role limited?}
    W[worker] --> C
    C -->|yes: runs as runtime_app| DB
    C -->|no| X[stops with RoleError]
```

## What each role may do

| Role | Used by | `steps` | `jobs` |
|---|---|---|---|
| `runtime` | `migrate`, [backup and restore](../guides/backup.md), tests that build a database | Everything. It owns the tables and is a superuser. | Everything |
| `runtime_app` | `api`, `worker` | SELECT, INSERT | SELECT, INSERT and UPDATE by column: not the [chain's head](step-log-chain.md), and no UPDATE of `id` or `kind`. No DELETE. |

- `runtime_app` cannot alter a table, add, disable or drop a trigger, create a table in
  the schema `public`, or set `session_replication_role`. It can create a temporary table.
- Its INSERT and UPDATE on `jobs` are granted per column. A column that a
  later migration adds is not writable until that migration grants it.
- Migration 0006 grants the rights. 0007 narrows INSERT to columns and
  takes UPDATE of `id` back. 0013 grants INSERT of `kind`, not UPDATE.
- Migration 0011 grants `notifications`: SELECT, INSERT of three columns,
  UPDATE of four, no DELETE. The start check below does not read these.
  Their downgrades take them back and keep the role: a role belongs to the
  server, not to one database.

## How the role gets its login

```mermaid
sequenceDiagram
    participant M as migrate (as runtime)
    participant D as postgres
    M->>D: alembic upgrade head: create runtime_app without login, grant its rights
    M->>D: ALTER ROLE runtime_app LOGIN PASSWORD (APP_DATABASE_PASSWORD)
    Note over M,D: on every start, so an existing database gets the role
```

`python -m runtime.store.migrate` does both. The password never sits in a
migration. Compose puts it unencoded into the API's and the worker's URL,
so it has to be URL-safe.

A URL that does not parse, or a query key or value the driver refuses
before it connects, stops the service and is not repeated. Three values it
refuses later are retried ([issue 570](https://github.com/sindredg/agent-runtime/issues/570)).

## The start check

The API and the worker read their own role's rights before they do
anything else (`src/runtime/store/roles.py`). They stop with `RoleError` if
the role:

- is a superuser,
- is a member of the role that owns `jobs` or `steps`,
- holds UPDATE, DELETE, TRUNCATE or TRIGGER on `steps`,
- may insert or update `head_seq` or `head_hash` on `jobs`,
- may update `id` or `kind` on `jobs`, granted or inherited,
- may run the chain's trigger function `steps_chain`,
- may create objects in the schema `public`.

Before that, both stop with `SchemaError` when `jobs` has no `kind` column
(below migration 0013): every claim and job route would fail on it.

A worker with `SUMMARY_TRIGGER` set also stops, with `SchemaError`, when the
check on a step's kind does not name `summary` (a database below migration 0012).
One whose kinds include `claude_code` stops the same way when the check does not
name `container_started` and `container_ended` (below migration 0014).

Connected as the owner, both would run, and nothing on the step log would
hold them back. A database that cannot be reached yet is tried again every
2 seconds until the service is stopped. Each failed try is logged by error
type and SQLSTATE, without the error's text.

## What this does not protect

- The owner and any superuser can switch the triggers off and change or
  delete steps. The [chain](step-log-chain.md) finds that, unless every
  later hash and the head are rewritten too.
- `migrate` sends the app role's password to Postgres in clear, inside the
  compose network. A server set to log every statement logs it.
- Both passwords have development defaults, and Postgres is published on
  `127.0.0.1`. See [Known limits](../limits.md#api).
- A change to a job's columns by `runtime_app` is not refused. The fence and
  the gate in the code are what limit it.

The start check trusts the database's administrator. Each case below needs
a grant or a change by the owner or a superuser first, and the stack makes none:

- It counts the rights a role holds or inherits. Any right [the check lists](#the-start-check)
  that the role reaches only through `SET ROLE` passes, superuser included.
  Membership in the owner is refused either way.
- `migrate` creates `runtime_app` only if it is missing, and then sets its login
  and password. A role made beforehand with CREATEROLE, CREATEDB, REPLICATION or
  BYPASSRLS keeps them, and the check reads only SUPERUSER.
- It does not look at membership in `pg_execute_server_program` or
  `pg_write_server_files`, or at `SET` on `session_replication_role`, which
  switches the chain's trigger off for the role's own session.
- `CREATE` on the database passes: a schema named after the role would shadow
  the services' tables, which they name unqualified.
- It reads `current_user`, not `session_user`.
- The summary check and the container step check read the text of `steps_kind_valid`.
  A constraint rewritten to name a kind and refuse it passes. If the kind is `summary`,
  the worker pays for summaries it cannot store.
