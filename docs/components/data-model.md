# Jobs and steps

Postgres holds the queue and the execution history. The API and the
[worker](durability.md) share these tables. Working files live in the
[workspace](workspace.md). See `migrations/` for the schema.

![A job has zero or more steps. An approval question step can have one delivery record in notifications. The workspace is on the workspace volume.](../diagrams/component-postgres.svg)

[All components](../../README.md#how-it-works) · [Full-size diagram](../diagrams/component-postgres.svg)

## Who moves a job

The statuses and the diagram of their moves are in [Job statuses](job-statuses.md).

| Who | Moves | How |
|---|---|---|
| A claim, of a kind the worker runs | `queued`, or `waiting` past its `not_before`, to `running`. A `running` job whose lease is over stays `running` under the new worker. | One `UPDATE` in `store/jobs.py` |
| The worker that holds the job | `running` to anything else | A fenced write in `store/held.py` |
| A claim, instead of handing the job out | To `cancelled` if a cancel was requested. To `failed` past the deadline or at the takeover limit. | The same `UPDATE` |
| A cancel | A job no worker holds, to `cancelled` | `cancel_job` |
| The deadline check | A job no worker holds, to `failed` | `fail_overdue`, run by every worker each second |
| An approval or denial | `needs_approval` to `queued` | The API, with the answer step |

- A job becomes `running` only through a claim.
- A `running` job under a live lease is moved only by its worker.
- "No worker holds it" means `queued`, `waiting`, `needs_approval`, or
  `running` with its lease over.
- A park in `needs_approval` or a move to `waiting` becomes `cancelled`
  instead if a cancel was requested.

## Tables

```mermaid
erDiagram
    jobs ||--o{ steps : has
    steps ||--o| notifications : "question of"
    jobs {
        uuid id PK "uuidv7"
        text status
        text kind "agent or claude_code"
        jsonb spec
        bigint token_budget
        bigint tokens_used
        timestamptz deadline
        timestamptz not_before "earliest retry claim"
        text lease_owner
        timestamptz lease_expires_at
        int lease_epoch
        int takeovers
        bool cancel_requested
        text error
        timestamptz created_at
        int head_seq "last step, by trigger"
        bytea head_hash "its hash, by trigger"
    }
    steps {
        uuid job_id PK
        int seq PK "starts at 1"
        text kind
        jsonb payload
        int lease_epoch
        timestamptz created_at
        bytea hash "by trigger"
    }
    notifications {
        uuid job_id PK
        int question PK "seq of the question"
        text reason "before_run or interrupted"
        int attempts
        timestamptz next_try
        timestamptz delivered_at "a 2xx"
        timestamptz closed_at "sent or no longer needed"
    }
```

- Lease owner and expiry are set together or not at all. Counters are not
  negative.
- `kind` picks the runner: `agent`, the default and every job stored before
  the column, or `claude_code`. A worker claims only its `WORKER_KINDS`, and
  its claim ends no job of another kind. The app role cannot change a kind.
- A job that has steps cannot be deleted.
- Steps are append-only and chained by a hash. `seq` has no gaps. See
  [The step log's hash chain](step-log-chain.md).
- `lease_epoch` counts every claim that handed the job out. `takeovers`
  counts only claims of a `running` job whose lease had expired
  ([ADR 0006](../adr/0006-count-takeovers-apart-from-claims.md)).
- Index `jobs_claim_order` on (`created_at`, `id`), of `queued`, `waiting` and `running` jobs, serves the claim.
- Index `jobs_open_deadline` on (`deadline`), of jobs not final, serves the deadline check.
- Index `jobs_status_id` on (`status`, `id`) serves the job list's status filter.
- The statement that parks a job writes its `notifications` row, for the
  job's last question. A park that turns into a cancel writes none
  ([ADR 0029](../adr/0029-notify-from-a-row-the-park-writes.md)). Every
  worker with `NOTIFY_URL` set sends them, one row per claim.

`src/runtime/store/schema.py` mirrors the tables. A test fails when they differ. It does not
compare the CHECK constraints or the WHERE clauses of the partial indexes.

## Step kinds

| Kind | Written | Main fields |
|---|---|---|
| `model_request` | Before each model call | `model`, `max_tokens`, `messages` (a count), `input_bound`, `tokens_used`, `summary_trigger`, `tools` (names). [For `claude_code`](../claude-code/model-proxy.md#the-steps). |
| `model_response` | After each model call, with the `tokens_used` update | `id`, `content`, `stop_reason`, `usage`, and `refusal` for a refused call. [For `claude_code`](../claude-code/model-proxy.md#the-steps). |
| `summary` | After a summary request, with the `tokens_used` update ([ADR 0033](../adr/0033-summarise-a-long-conversation-as-a-step.md)) | As `model_response`, plus `message`: the user message the next window starts from |
| `tool_intent` | Before every run of a tool. A call that runs again gets a new one. | `tool_use_id`, `name`, `input`. A [runtime tool's](../claude-code/runtime-tools.md#the-steps) has `operation_id` for `tool_use_id`. |
| `tool_result` | After a tool ran, could not run, or was denied | `tool_use_id`, `content`, `is_error`. A runtime tool's has `operation_id` for `tool_use_id`. |
| `approval_requested` | When a person has to decide about a call | `tool_use_id`, `name`, `input`, `operation_id`, `reason` |
| `approval_given` | By `POST /jobs/{id}/approve` | `tool_use_id`, `operation_id`, `question` |
| `approval_denied` | By `POST /jobs/{id}/deny` | `tool_use_id`, `operation_id`, `question` |
| `error` | When the job fails, whoever fails it. A worker's failure can add a refused response's tokens to `tokens_used`. | `message` |
| `status_changed` | With a cancel, a park for approval and a wait for the provider, in the same statement or transaction | `from`, `to`, `cause` (`cancel_requested`, `approval_requested`, `provider_busy` or `provider_error`). A wait adds [its details](backoff.md#the-step). |
| `notification_sent` | When the receiver answered 2xx and the job still waits on that question. Once per question. | `question` |
| `container_started` | Before a [`claude_code` job's](../claude-code/claude-code-jobs.md) guard and container are created | `container`, `guard`, `epoch`, `image`, `session_id`, `resume`, `skills` (name to [hash](../claude-code/skills.md#the-hash)) |
| `container_ended` | After that container is removed, while the lease is held | `container`, `ended` (why), `exit_code`, `oom_killed`, `is_error`, `result` (cut), `lines_skipped` |

A new kind needs a migration: the kinds are a CHECK constraint.

Fields that are present only in some steps:

| Field | On | Means |
|---|---|---|
| `summary` | `model_request` | The call asks for a summary, with `tool_choice: none` |
| `problem` | `model_response`, `summary` | The response cannot be used. A `summary` with one has no `message`. |
| `content_dropped` | `model_response`, `summary` | When content cannot be stored, the reference agent saves `[]`. The [proxy](../claude-code/model-proxy.md#the-steps) omits `content`. |
| `refusal` | `model_response`, `summary` | Why the model declined: `category` and `explanation`, each null when not sent or not usable |
| `usage.thinking_tokens` | `model_response`, `summary` | Output tokens spent on thinking, when reported. Already inside `output_tokens`. |
| `needs_approval` | `tool_intent` | The run has a person's approval behind it |
| `ends_within` | `tool_intent` | Seconds by which a sandboxed call's container has ended, or a tool's own request |
| `scope` | `tool_intent` | Each target of a scoped call, with its resolved addresses and ports |
| `recovered` | `tool_result` | The result came from the tool's check. The tool did not run again. |
| `truncated` | `tool_result` | The output was cut to fit 64 KiB |
| `dropped_packets` | `tool_result` | What the guard of a scoped call dropped |
| `denied` | `tool_result` | A person refused the call |
| `question` | `approval_given`, `approval_denied` | The `seq` of the `approval_requested` step it answers |

A refusal's `explanation` stays in its step, and the step routes return it. The job's
error, `runtime logs`, the status page and the worker's log name only the category.

## What a payload can hold

`spec` and `payload` are `jsonb`.

- It cannot hold the NUL character, unpaired surrogates, NaN or infinity. The store refuses
  those before the insert with `InvalidPayload`, also more than 100 levels or an integer over 4,300 digits.
- Object keys must be strings.
- Numbers have no int or float type. A float written without a fraction,
  such as `1e22`, is read back as an int.
- A second step with the same (`job_id`, `seq`) is refused. In a fenced
  write the refusal undoes the token count with it. A step whose `seq` is
  not the next one is refused by the chain's trigger.
