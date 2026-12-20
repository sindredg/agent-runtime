# 0060: Explain a refused immediate cancel

Status: accepted, 2026-12-20.

![Postgres refuses a cancellation step. The API rolls back the job update before answering 409.](../diagrams/cancel-refused.svg)

[Full-size diagram](../diagrams/cancel-refused.svg)

## Context

An immediate cancel updates the job and appends a status change in one
transaction. A database constraint can refuse that step. The server's
error text can contain job data.

## Options

A generic server error hides the reason. Returning database text exposes
row values. A conflict with a validated SQLSTATE identifies the refusal
without quoting the row.

## Decision

Answer 409 when the database permanently refuses the immediate cancel's
step and supplies a valid SQLSTATE. Use the classification in
[0055](0055-read-a-refused-write-by-its-sqlstate.md). Roll back the job update.

## Consequences

The caller can distinguish a conflict from a database outage. Transient
errors and refusals without a valid code follow the existing error path.
