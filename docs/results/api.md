# Runs against the Claude API

Eight single jobs ran with the worker on the Claude API instead of the fake
provider. They show that the runtime works with a real model. They are not
the evidence for a guarantee: that is in [Results](README.md).

The last job of the table, drawn:

```mermaid
sequenceDiagram
    participant W1 as worker
    participant D as postgres
    participant A as Claude API
    participant W2 as worker, started again
    W1->>A: request 1
    A-->>W1: thinking, text, tool_use
    W1->>D: steps 2 to 4: the response, the tool call, its result
    W1->>A: request 2
    Note over W1: killed
    W2->>D: takes the job over and reads the steps
    W2->>A: request 2 again, with the thinking block from the log
    A-->>W2: the answer
    W2->>D: job succeeded, 1 takeover
```

## The runs

| Job | Pass line | Result |
|---|---|---|
| Read one file (`examples/hello.json`) | Succeeds with one `read_file` call | Succeeded, 1,974 tokens |
| List, read with a shell command, write a note | Succeeds with sandboxed calls | Succeeded, 3,710 tokens. One response held two tool calls. |
| Read a CI log and open an issue | Succeeds with one `create_issue` call | Succeeded. One issue in the fake tracker. |
| Work out an answer, then read the file it names | The API accepts its own `thinking` block back | Succeeded. Response 1 held `thinking`, `text` and `tool_use`. |
| A hard question with a budget of 3,200 tokens | `tokens_used` stays inside the budget | Failed at 2,077 tokens. The budget had lowered `max_tokens` to 10. |
| Read one file with a budget of 1,500 tokens | `tokens_used` stays inside the budget | Refused before the first call, 0 tokens. The input bound was 2,508. |
| The shell job with `run_shell` behind approval | No gated call runs before its answer. A denied call never runs. | Question 5 approved and run, question 11 denied and not run. Succeeded. |
| The fourth job, worker killed in the second model call | Succeeds after one takeover | Succeeded, 1 takeover. The request was sent again. |

## How they ran

| Field | Value |
|---|---|
| Commit | `a27b0f8` |
| Date | 2026-11-17 |
| Model | `claude-haiku-5-5` |
| Stack | `make up`, one worker, the fake issue tracker |
| Runs | each job once, by hand, on one machine. Its platform was not recorded. |

Each pass line was fixed before its run. The first job failed twice before
it passed, at the first model call, on a wrong API key.

## Kill runs on the API

After these eight, the kill runs passed on three models, 33 jobs each, with
workers killed at random times and at two failpoints:
[Kill run results](kill-runs.md#runs).

## What these eight runs do not show

- No run with a mechanism switched off. Two such runs on the API:
  [stored signature changed](kill-runs.md#with-the-stored-signature-changed) (entry `thinking-signature-changed`),
  [intent write off](kill-runs.md#with-the-intent-write-switched-off) (entry `intent-write-off-kills-claude`).
- One model, and each job once. A real model does not give the same answer
  twice.
- No refusal by the model and no rate limit was met.
- The kill was at one point, in a model call.
- Their output was not kept. The job files are not in the repository,
  except `examples/hello.json`.
