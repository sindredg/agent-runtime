# 0055: Read a refused write by its SQLSTATE

Status: accepted, 2026-12-18.

![A worker's write refused for good fails the job once and counts the response's tokens; any other error drops the job. A step that ends a job at the claim or in fail_overdue, refused for good, is rolled back to its savepoint and the job passed over for a lease length.](../diagrams/refused-write.svg)

## Context

A worker read every database error but an `IntegrityError` as a store it
could not reach, and dropped the job. A refusal that comes back on every
retry, such as a limit, cost each takeover the same paid model call.

A refused step that ends a job at the claim rolled the whole claim back, so
that one job blocked every claim.

## Options

| Option | For | Against |
|---|---|---|
| By the error's type, as before | No change | asyncpg sends most classes as one plain `DBAPIError` |
| By the SQLSTATE's class | The class says whether a retry can pass | A misconfigured database fails jobs it would have retried |
| Fail once on every database error | Never pays twice | A lost connection or a deadlock fails a job for good |
| At the claim: end the job without its step | The job ends | A failed job with no `error` step, against [0006](0006-count-takeovers-apart-from-claims.md) and [0010](0010-one-halt-path-and-a-budget-bound.md) |
| At the claim: pass the job over and log it | Every job keeps its end step | A job whose step is always refused never ends |

## Decision

- Refused for good: any `IntegrityError`, and SQLSTATE classes 21, 22, 23,
  42 but 42P05, 44, 54 and P0 (`store/errors.py`). Everything else, and an
  error with no SQLSTATE, may pass.
- asyncpg's own `DataError` for a value it cannot send carries 22000. It is
  raised before anything is sent, and the same value fails again: for good.
- A worker's write refused for good fails the job once, with the tokens of a
  response whose step was refused added by the failing statement. Refused
  with them, the failure is sent once more without them. A read drops the
  job on any error, and so does a refused failure itself.
- The claim and `fail_overdue` write each job's end in a savepoint. One
  refused for good is rolled back: the job stays as it was, is logged once
  by type and SQLSTATE, and is passed over by that worker for a lease length.
  Any other error fails the whole claim, as before.
- A worker passes over at most 10,000 jobs, sent as one array parameter. A
  claim passes over every job it met until it returns. The lease counts from
  the statement that claimed the job.
- A claim ends or passes over at most 50 jobs, and a `fail_overdue` pass
  fails at most 50. Each is a savepoint, and Postgres keeps 64
  subtransactions per transaction in memory.

## Consequences

- Classes 42 and P0 fail a job on a misconfigured or changed database, such
  as a missing grant or an owner's trigger, instead of retrying it. What is
  lost is 5 takeovers of patience, about 2.5 minutes at a 30 s lease.
- A job whose end step is always refused stays as it was: each worker logs
  it once per lease length and nobody ends it ([Known limits](../limits.md#durability)).
- Each claim is one savepoint more, and `fail_overdue` fails one job per
  statement. The step log keeps an `error` step for every failed job.
- A claim that met 50 jobs returns none, and the worker claims again after
  its poll interval. A job behind more refused jobs than the claims reach in
  a lease length waits as long as they are refused ([Known limits](../limits.md#durability)).
- The cancel route still answers 500 when the database refuses its step
  ([issue 528](https://github.com/sindredg/agent-runtime/issues/528)).
