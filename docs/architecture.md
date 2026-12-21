# Architecture

[Decision records](adr/) explain the design. [Results](results/README.md) give the evidence.
The [index](README.md) lists the other pages.

## Components

![The CLI submits jobs through the API. Workers claim jobs in Postgres, call the model provider and start sandboxed tool containers.](diagrams/job-components.svg)

| Component | Code | What it does |
|---|---|---|
| `api` | `src/runtime/api/` | Accepts jobs, serves jobs, steps and a read-only [status page](components/api.md#status-page), takes cancels and approval answers. Holds no state. |
| `worker` | `src/runtime/worker/` | Runs one job at a time under a lease; any worker that claims the job's kind can continue it. Posts parked jobs' questions to `NOTIFY_URL`. |
| `postgres` | `migrations/`, `src/runtime/store/` | Jobs, the step log and the queue. Runs under an init process. |
| `migrate` | `migrations/`, `src/runtime/store/migrate.py` | Runs the migrations as the owner, sets the login of the [app role](components/database-roles.md), and exits. `api` and `worker` start after it. |
| `fake-provider` | `services/fake_provider/` | Answers `POST /v1/messages` from scenario files and logs each request. |
| `fake-tracker`, `fake-forge` | `services/fake_tracker/`, `services/fake_forge/` | A stand-in issue tracker, and a stand-in for Gitea's files and pull request API. Each records its operation ids. |
| `fake-receiver` | `services/fake_receiver/` | A stand-in for the operator's receiver of questions. Logs each POST; can answer an error or hang. |
| Host check | `packages/allowed_hosts/` | Shared by `api` and the fakes: a request must name the service in `Host` ([API](components/api.md)). |
| Access review generator | `packages/access_review/` | Builds a synthetic access-review job from a seed, with its two answer keys and a hash commitment ([Access review generator](testing/access-review.md)). |
| `gitea` | `compose/docker-compose.lab.yml` | A real issue tracker and forge for the [lab demo](guides/lab-demo.md). Not in `make up`. |
| Provider client | `src/runtime/provider/` | Calls the model for `agent` jobs: the official SDK behind a `Provider` interface. |
| Tools | `src/runtime/tools/`, `packages/forge_tools/` | `run_shell` and `list_dir` run in a container per call; `read_file` and `create_issue` in the worker. `push` and `open_pull_request` are [forge tools](claude-code/forge-tools.md). |
| Sandbox | `src/runtime/sandbox/` | Starts, reads and removes the container of each sandboxed call. A scoped call also gets a guard container. |
| Coding agent runner | `src/runtime/worker/claude_code.py` | Runs a [`claude_code` job](claude-code/claude-code-jobs.md) in one container per claim, behind a guard of its own. It tries to remove both at the end ([Cleanup](claude-code/claude-code-jobs.md#cleanup)). |
| Model proxy | `src/runtime/worker/model_proxy.py`, `runtime_tools.py` | Serves a `claude_code` container's [model calls](claude-code/model-proxy.md), checked and within the budget, and its [runtime tool calls](claude-code/runtime-tools.md). |
| CLI | `src/runtime/cli.py`, `src/runtime/verify.py` | `runtime submit`, `list`, `status`, `logs`, `answer`, `approve`, `deny`, `cancel` talk to the API. `runtime verify` reads the database. |

## How an `agent` job runs

In a `claude_code` job the coding agent runs its own loop in a container:
[One claim](claude-code/claude-code-jobs.md#one-claim).

```mermaid
sequenceDiagram
    participant C as CLI
    participant A as api
    participant D as postgres
    participant W as worker
    participant P as provider
    C->>A: POST /jobs
    A->>D: insert job (queued)
    C->>A: GET /jobs/{id}/events
    W->>D: claim (running, lease_epoch + 1)
    W->>D: read the step log and the time to the deadline, once
    par every HEARTBEAT_SECONDS
        W->>D: renew the lease (fenced)
    and every second
        W->>D: read cancel_requested
    and until the job ends, parks, is released or is halted
        W->>D: step model_request (fenced)
        W->>P: POST /v1/messages (stream)
        P-->>W: assistant message
        W->>D: step model_response with tokens_used (fenced)
        opt the message calls tools, one at a time
            W->>D: step tool_intent (fenced)
            W->>W: run the tool, in the worker or in a container
            W->>D: step tool_result (fenced)
        end
    end
    W->>D: leave running (to waiting if the provider was busy or failed),<br/>or fail with the error step (fenced)
    A-->>C: one event per step, then end
```

The loop ends when the model ends its turn, when a call needs a person, when
the provider is busy or failed, when the worker is told to stop, when the job
is halted, or when it [repeats one call](components/halt.md#a-job-that-repeats-itself)
with the same result five times.

With `SUMMARY_TRIGGER` set, a response at the trigger is followed by a summary
request instead. Its answer is a `summary` step, and the next context window
starts from it alone ([ADR 0033](adr/0033-summarise-a-long-conversation-as-a-step.md)).

Rules of one turn:

- A response is checked before any of its tools run. Every tool call needs an
  id, a name and an object input, and no id may repeat one the job has seen.
- A response that fails the check fails the job.
- The calls of one response run one after another.
- With a trigger, every request but a summary asks for at most one tool call,
  and a response with more fails the job ([ADR 0037](adr/0037-ask-for-one-tool-call-per-response-in-a-job-that-summarises.md)).
- A failed tool call is an error result for the model, and the job goes on.
- A 429, a 529 or, up to a cap, an error that may pass makes
  the job wait in `waiting` ([Backoff](components/backoff.md)). Any other failed model
  call fails the job with an `error` step.

## Where a job's state lives

| State | Where | Who reads it |
|---|---|---|
| An `agent` job's conversation | The step log, table `steps` | A worker, once, when it gets the job |
| A `claude_code` job's conversation | The coding agent's [session file](claude-code/claude-code-workspace.md#the-session) in the workspace | The coding agent, when a claim resumes it |
| Status, lease, token count, deadline, cancel request | The job's row in `jobs` | The claim, the worker's fenced writes and its cancel watcher |
| The files the tools left | `WORKSPACE_ROOT/<job id>` | The tools of whichever worker holds the job |

For an `agent` job a worker replays the log into the conversation
(`worker/replay.py`) and folds in each step it writes itself. A job another
worker left is read the same way. Only a tool call with an intent and no
result needs more: see [Interrupted tool calls](tools/interrupted-calls.md).

## Workspace

- A claim that finds no workspace, normally the first, makes it from the spec's `files`.
- It is written under a staging name of its own claim and renamed into place,
  so it appears whole or not at all, also beside a worker paused past its lease.
- A claim that finds one leaves it exactly as the tools left it.
- In the stack every worker mounts the same volume.
- The worker that makes a job final removes its workspace. A job the API
  cancels or the deadline check fails has none: its workspace waits for the sweep.
- Every worker sweeps its root every `SWEEP_INTERVAL_SECONDS`
  (`worker/sweep.py`). It removes the directories of jobs that are final or
  that the database does not know, and leaves those of open jobs.
- A `claude_code` job's workspace goes only once its containers are gone.
  Workers of the kind sweep those first; other workers keep such workspaces
  ([Cleanup](claude-code/claude-code-jobs.md#cleanup)).
- `read_file` refuses absolute paths, `..`, and symlinks that lead out.
