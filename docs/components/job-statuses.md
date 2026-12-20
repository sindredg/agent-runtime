# Job statuses

A job is the task you submit. Its ID stays the same across worker changes.
The [job file](../guides/usage.md#job-files) supplies a prompt and optional settings.
The API fills in defaults and saves the job in [Postgres](data-model.md).

![The API stores the job spec. A worker claims the job, updates its state and records steps under the same job ID.](../diagrams/component-job.svg)

[All components](../../README.md#how-it-works) · [Full-size diagram](../diagrams/component-job.svg)

## What changes during a run

- **Input.** The prompt and any seed files describe the work. The job kind selects the Python loop or Claude Code.
- **Progress.** A [worker](durability.md) holds a temporary lease. Each claim that hands out the job increments its lease epoch.
- **Output.** The CLI can follow the steps and retrieve a successful job's final [answer](../guides/usage.md#commands).

## State transitions

See [who moves a job](data-model.md#who-moves-a-job) for the conditions on each change.

![Jobs start queued, run under a lease, and can pause for approval or provider backoff. Final states are succeeded, failed and cancelled.](../diagrams/job-lifecycle.svg)

New jobs start in `queued`. A takeover changes the lease owner while the
job stays `running`. Any open job can be cancelled or fail at its deadline.
See [Approval](../guides/approval.md) and [Backoff](backoff.md) for the two ways a run can pause.
