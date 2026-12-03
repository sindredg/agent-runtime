# Job statuses

A job's status says where it stands between its submission and its end.
Who makes each move is in [Jobs and steps](data-model.md#who-moves-a-job).

![Jobs start queued, run under a lease, and can pause for approval or provider backoff. Final states are succeeded, failed and cancelled.](diagrams/job-lifecycle.svg)

New jobs start in `queued`. A takeover changes the lease owner while the
job stays `running`. Any open job can be cancelled or fail at its deadline.
See [Approval](approval.md) and [Backoff](backoff.md) for the two ways a run can pause.
