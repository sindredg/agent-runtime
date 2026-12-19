# 0057: End work in flight at the lease's deadline

Status: accepted, 2026-12-18.

![Every renewal fails: at the deadline, 30 s after the last renewal that succeeded, the wait on the lease returns and the model call or command ends, inside the 60 s line. One renewal fails and the next succeeds: the deadline moves, and nothing ends.](../diagrams/lease-deadline.svg)

## Context

`race` ends a model call, a sandboxed command or a `claude_code` container
when the job is halted or its lease is lost ([0010](0010-one-halt-path-and-a-budget-bound.md)).
The lease counted as lost only when the database refused a write. With
Postgres paused or stopped nothing is refused: each renewal fails.

Work in flight then ran until the database was back. With a 90 s cut, a held
model call and a command ended 90 to 99 s after the loss. A halt on a lost
control plane asks for 60 s. The worker's own deadline
([0004](0004-fence-writes-with-the-lease-epoch-and-a-row-lock.md)) only kept new calls from starting.

## Options

| Option | For | Against |
|---|---|---|
| A. The wait on the lease also ends at its deadline | Inside `Lease`, through `race`. Ends work a lease after the last renewal that succeeded. | An answer that would still have been stored is given up |
| B. The heartbeat marks the lease lost when a renewal fails past the deadline | `mark_lost` stays the only signal | Seen when that renewal fails: up to 50 s after the loss, close to 60 |

## Decision

Option A. `Lease.wait_lost` returns when the database refused a write, or
when the deadline passed. A renewal that succeeds before the deadline moves
it, and the wait follows; a passed deadline is final. A failed or timed-out
one moves nothing: one failure does not end a job while two beats fit in the
lease ([#553](https://github.com/sindredg/agent-runtime/issues/553)).

The heartbeat keeps its pace after a renewal that hung, and sends none past
the deadline.

`renew_lease` stays as it is: it renews a lease the database counts as over
while the epoch matches. A renewal is sent only before the worker's deadline,
which comes before the database's, and a takeover moves the epoch.

## Consequences

- Work in flight ends one lease after the last renewal that succeeded, plus
  the removal of its containers.
- A database back before anyone claims the job still loses the call or the
  command. The next claim calls the model again, or treats the command as
  interrupted ([0005](0005-rerun-an-interrupted-tool-call-only-when-it-is-safe.md)).
- An outage across two renewals in a row, which can be as short as one
  heartbeat (10 s at the defaults), costs each running job one takeover,
  counted against the limit of 5.
