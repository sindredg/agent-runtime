# Failure switches

These exist for the failure suites and the runtime tools' failover test, and do nothing unless switched on.
The suites are on [Testing](README.md).

## How a kill run works

```mermaid
sequenceDiagram
    participant T as test
    participant S as stack (3 workers)
    participant F as fake provider and fake tracker
    T->>S: submit a job
    T->>S: docker kill the worker that holds it, at a time from the seed
    S->>S: another worker takes the job over when the lease runs out
    S->>F: model calls and create_issue
    T->>S: wait for the job to end
    T->>F: read the request log and the list of issues
    Note over T: compare with a job nobody interrupted
```

What happened outside a job is read from records other than the job's step
log. See [Testing](README.md#records-a-test-trusts).

## The switches

| Switch | Effect |
|---|---|
| `FAILPOINT` | Names a point at which the worker ends its own process with exit status 137 |
| `FAILPOINT_TOOL` | Limits the three tool failpoints to calls of one tool |
| `FAILPOINT_SUMMARY=1` | Limits `after_model_request` to a summary request |
| `CHAOS_TOOLS=1` | Offers the `crash_worker` tool, which logs a line and then ends the process |
| `KEEP_OLDER_CONTAINERS=1` | Neither a newer claim nor the sweep removes an older claim's `claude_code` container of a job that is not final ([Cleanup](../claude-code/claude-code-jobs.md#cleanup)) |
| `delay_seconds` in a scenario turn or summary | The fake provider waits that long inside the stream, up to 900 s |

- The seven failpoints: `after_claim`, `after_model_request`, `mid_stream`,
  `after_tool_intent`, `after_tool_ran`, `after_tool_result`, `after_summary`.
  A `claude_code` job passes five: `after_claim`, `after_model_request` in the model proxy
  before upstream, and the three tool points in a [runtime tool](../claude-code/runtime-tools.md) call.
- A failpoint fires only on a job with `takeovers` 0, so the worker that
  takes the job over gets past it. `after_summary` fires at the job's first
  stored summary instead ([Long job](long-job.md#the-two-stops)).

## The chaos stack

`compose/docker-compose.chaos.yml` sets up the chaos stack:

| Setting | Value |
|---|---|
| Workers | Three, restarted when they end themselves |
| Lease | 2 s, renewed every 0.5 s, poll 0.2 s. The failpoint tests use 6 s and 2 s. |
| Sandbox timeout | 10 s, so a takeover during a sandboxed call waits 40 s, not 60 s |
| `CHAOS_LOG_DIR` | `/chaos` in the worker, mounted from `./.chaos` on the host |

The tests that pause or stop a worker use the default 30 s lease, the `cut` tests also a 180 s sandbox timeout.
Each chaos test writes its result to `.chaos/results.jsonl` with a `verdict`: `passed`, `failed`, or `void` when the clock was set.
