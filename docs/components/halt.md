# Cancel, deadline and budget

A job can be cancelled, is failed at its deadline, and stays inside its token
budget. A cancel and the deadline stop a job through one path, also in the
middle of a model call or a tool command
([ADR 0010](../adr/0010-one-halt-path-and-a-budget-bound.md)).

## One halt path

![A cancel ends an open job at once if no live lease holds it. Otherwise, and at the deadline, its worker gives up what is in flight (a tool in its process runs on) and ends the job. If the worker loses or releases it, a claim or deadline pass that reaches it does. A job may finish first, and the database may refuse.](../diagrams/halt-path.svg)

[Full-size diagram](../diagrams/halt-path.svg)

The code is `worker/halt.py`.

- Right after the claim the worker reads the time left before the deadline
  from the database clock, and keeps a timer.
- On a halt the worker checks once more right before a tool's intent, so no
  new call starts.
- To stop a sandboxed command the worker asks Docker to kill and remove its
  containers. It stops a `claude_code` job's container the same way.
- A summary request is a model call, and a halt gives it up the same way.
- A tool in the worker process runs on in its thread. Its result is dropped.

## A lost lease

The same path ends the work in flight when the worker can no longer rely on
its lease: the database refused a renewal, or a whole lease went by without
one that succeeded ([ADR 0057](../adr/0057-end-work-in-flight-at-the-lease-deadline.md)).

The job is not halted. The worker drops it without a write, and another
worker takes it over ([Durability](durability.md#dropping-a-job)).

With the database cut, work in flight that the worker ended took 26 to 54 s
from the loss ([results](../results/database-cut.md)).

## A job no worker holds

"No worker holds it" means `queued`, `waiting`, `needs_approval`, or
`running` with its lease over.

| What | Who ends the job | How fast |
|---|---|---|
| A cancel | The cancel route. One `UPDATE` checks the lease and cancels, and its step goes into the same transaction. | At once |
| The deadline | `fail_overdue`, on every worker | At the next pass that reaches the job: up to 50 jobs a pass, and a second's wait between two |
| Either, found by a claim | The claim ends the job instead of handing it out | When a claim picks the job |

- `fail_overdue` appends an `error` step to each job it fails, at most 50
  a pass. It skips rows another worker has locked.
- The claim cancels a `running` job whose lease ran out with a cancel
  requested, and one a stopping worker released to `queued` with it.
- When the database refuses for good the step that the claim or
  `fail_overdue` ends a job with, the job stays as it was and is passed over ([durability](durability.md#a-write-the-database-refuses)).
- The cancel reads the database clock at most once. A reading taken before
  it waits for the row is kept, so a lease that runs out during the wait can
  count as live: the cancel sets `cancel_requested`, and a claim or deadline
  pass that reaches the job ends it.
- A job that waits for a person is failed at its deadline the same way: no
  answer is a no.

## What the cancel route answers

| Answer | When |
|---|---|
| 200, the job `cancelled` | No worker held it, or it was cancelled already |
| 202, the job still `running` | Its worker normally stops it within seconds, unless the job ends first. If the worker loses or releases the job, the rules for [a job no worker holds](#a-job-no-worker-holds) apply. |
| 409 | The job succeeded or failed, or the database [refused the cancel step](../adr/0060-explain-a-refused-cancel.md) |
| 404 | No such job |

A cancel writes a `status_changed` step with the status before it, whoever
makes it: the API, the claim, or the job's worker. The step does not say which
([issue 94](https://github.com/sindredg/agent-runtime/issues/94)). A deadline failure has its `error` step.

## Token budget

This section is about `agent` jobs. A `claude_code` job's calls are bounded and counted
by [its proxy](../claude-code/model-proxy.md#the-budget).

The provider counts a call's input, and the count arrives with the answer.
So the worker bounds the input before it sends the call (`worker/budget.py`).

![In an agent job, if the tokens used and the bound of the next input leave room in the budget, the call is sent with max_tokens of at most what is left. If they do not, the job fails without the call.](../diagrams/token-budget.svg)

[Full-size diagram](../diagrams/token-budget.svg)

The bound is the sum of:

- The input and output tokens of the previous response.
- The bytes of the messages added since, a token for each byte.
- 1024, for what the provider adds around messages and tool definitions.

For the first call it is the bytes of the whole request plus 1024. So it is
for the first call after a [summary step](../adr/0033-summarise-a-long-conversation-as-a-step.md),
and a summary request counts its instruction.

- `tokens_used` counts the usage of each response that was received in full.
- A call that fails or is given up part way is not counted. It may still be
  billed.
- `MAX_TOKENS` is the most a call asks for. A call asks for less when the
  budget has less left.

A job with large tool results stops well before its budget is spent: the
bound counts each byte of a result as a token.

## A job that repeats itself

An `agent` job fails when it makes the same tool call and gets the same result
5 times in a row: the model got nothing new four times
([ADR 0031](../adr/0031-stop-a-job-that-repeats-one-call-with-the-same-result.md)).
The check comes before each model call, so the call after the fifth is not sent.

- Same call: the tool name and the input, as canonical JSON. Same result:
  the content and `is_error`. A response in between does not reset the count.
- Replay counts it from the step log, so a worker that takes over continues it.
- The `error` step names the limit, and the tool when the worker offers it,
  for example "the job repeated the same call to read_file with the same
  result 5 times in a row".
- A call a person refused five times in a row counts too: each refusal is
  the same result.
- What it does not see is in [ADR 0031](../adr/0031-stop-a-job-that-repeats-one-call-with-the-same-result.md#consequences).
