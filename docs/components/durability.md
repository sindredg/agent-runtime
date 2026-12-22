# Durability

Each worker polls Postgres for one eligible job at a time. It renews a
lease while it runs the [Python loop](agent-loop.md) or supervises
[Claude Code](../claude-code/claude-code-jobs.md). If renewals stop, another eligible
worker can claim the job after expiry.

![Example with default timings. Worker A renews at 10 seconds and stalls. Its lease expires at 40 seconds. Worker B claims the job at 41 seconds.](../diagrams/component-worker.svg)

[All components](../../README.md#how-it-works) · [Full-size diagram](../diagrams/component-worker.svg)

An epoch identifies a claim. The next claim changes it, blocking the old
worker's [database writes](#fencing). An external service can still
[receive a late request](../limits.md#the-main-one-fencing-protects-the-database-not-the-outside-world).

## When a worker goes away

```mermaid
sequenceDiagram
    participant W1 as worker 1
    participant D as postgres
    participant W2 as worker 2
    W1->>D: claim (epoch 1), steps, renewals
    Note over W1: killed, paused or cut off
    Note over D: lease_expires_at passes
    W2->>D: claim: running with an expired lease (epoch 2, takeovers + 1)
    W2->>D: read the step log, continue
    Note over W1: wakes up, if it was only paused
    W1->>D: step or renewal under epoch 1
    D-->>W1: no row changed
    Note over W1: drops the job: no write, no tool, workspace untouched
```

What the second worker does depends on where the log ends:

| The log ends with | The worker |
|---|---|
| A `model_request` without a `model_response` | Sends the request again; what arrived of the answer is gone. For `claude_code`, the next claim counts it and the CLI may send its own retry. |
| A complete step | Does what comes next |
| A `tool_intent` without a `tool_result` | Decides by the rules in [Interrupted tool calls](../tools/interrupted-calls.md) |

## Claim

One `UPDATE` in `store/jobs.py` ([ADR 0002](../adr/0002-postgres-as-the-job-queue.md)).

- Its subquery picks the oldest job of a kind the worker runs (`WORKER_KINDS`)
  that is `queued`, `waiting` with `not_before` before the database clock
  ([Backoff](backoff.md)), or `running` with `lease_expires_at` before it. It reads
  past every older queued job of another kind ([issue 372](https://github.com/sindredg/agent-runtime/issues/372)).
- `FOR NO KEY UPDATE SKIP LOCKED` lets many workers claim at once.
- It sets `lease_owner`, sets `lease_expires_at` from the database clock, and
  increments `lease_epoch`.
- Taking a `running` job also increments `takeovers`.
- It reads the database clock at most once. Status, lease, epoch, takeovers
  and error all follow that one reading.

## Lease and heartbeat

- A lease lasts `LEASE_SECONDS`. While a job runs, a task renews it every
  `HEARTBEAT_SECONDS` (`worker/lease.py`).
- The worker also keeps its own deadline on its monotonic clock: the time it
  sent the statement that claimed the job, or the last successful renewal,
  plus the lease length.
- It checks that deadline before it touches the workspace, before each
  `model_request` and `tool_intent` step, and again right before each model
  call, tool run and tool check.
- At the deadline it also ends the work in flight. A renewal that fails
  moves nothing, and no renewal is sent past the deadline
  ([ADR 0057](../adr/0057-end-work-in-flight-at-the-lease-deadline.md)).

## Fencing

```mermaid
flowchart TD
    W[A worker writes to its job] --> U["One UPDATE of the job row:<br/>WHERE status = running<br/>AND lease_epoch = the worker's epoch"]
    U --> Q{A row changed?}
    Q -->|yes| OK[The write is stored and committed]
    Q -->|no| L[LeaseLost: the worker drops the job]
```

- Every write of a worker to its job is one statement in `store/held.py`: a
  step with its token count, a renewal, the move out of `running`, a failure.
- The update locks the job row, so a write and a claim of one job cannot
  overlap.
- The statements are sent in autocommit, outside a transaction block. A pause
  cannot fall between the check and the commit.
- Reasons and the options that were tried:
  [ADR 0004](../adr/0004-fence-writes-with-the-lease-epoch-and-a-row-lock.md).

## Dropping a job

On `LeaseLost`, or when the database cannot be reached, the worker drops the
job. It writes nothing more, starts no tool and no model call, and leaves the
status and the workspace alone.

| In flight when the lease is lost | What happens to it |
|---|---|
| A model call | Cancelled when a heartbeat is refused, or at the worker's deadline. It may still be billed. |
| A sandboxed command | Killed, and its containers removed |
| A tool in the worker process | Runs on in its thread. Its result is dropped. |

Past the deadline an answer is given up even if nobody took the job: the
next claim calls the model again. The job stays as it is until another
worker takes it over.

## Failure

A worker fails its job with one fenced statement: the move to `failed` and
the `error` step together. A worker that stops while it fails a job leaves
both or neither. A job with an `error` step is therefore never `running`.

## A write the database refuses

![A database error on a write is read by its SQLSTATE: refused for good fails the job once, anything else drops it. A refused end step at the claim passes the job over.](../diagrams/refused-write.svg)

- A step or a status change refused for good, such as by a constraint, a limit or an owner's
  trigger, fails the job once. A response whose step was refused is counted.
- A renewal that meets a database error is logged and tried again at the next beat.
- Any other error, an error on a read, and a refused failure drop the job for the next worker. So does a `seq` that is taken
  after a lost answer: that step is the claim's own. A server error of SQLSTATE class 01 or 02 fails the job ([issue 569](https://github.com/sindredg/agent-runtime/issues/569)).
- The claim and `fail_overdue` end each job in a savepoint, at most 50 a
  transaction. A job whose step is refused for good stays as it was, logged
  and passed over for a lease length ([ADR 0055](../adr/0055-read-a-refused-write-by-its-sqlstate.md)).

## Takeover limit

- A takeover of a job whose `takeovers` is already 5 is not made. The same
  statement marks the job `failed`, and the claim appends an `error` step in
  the same transaction.
- A job is therefore taken over at most 5 times. The sixth takeover fails it.
- Claims after a release or an approval are not counted
  ([ADR 0006](../adr/0006-count-takeovers-apart-from-claims.md)).

## Graceful stop

On SIGTERM the worker claims nothing more and hands its job back.

- At the next step boundary it releases the job: `running` to `queued`,
  fenced. The next claim is not a takeover.
- A model call in flight is cancelled at once.
- A running tool is waited for and its result stored.
- A `claude_code` job's container is removed, not waited for. The next claim
  resumes the session ([claude_code jobs](../claude-code/claude-code-jobs.md)).
- A worker told to stop while it looks up a scoped call's names starts no
  call. The job goes back with the call open.
- A sweep pass under way, and the removal of an ended `claude_code` job, are
  cancelled. A later pass takes them up.
- The stack gives the worker `STOP_GRACE_SECONDS` (75) before Docker kills
  it. A whole sandboxed call has to fit in that time: see
  [Sandbox](../tools/sandbox.md#time-bounds).
