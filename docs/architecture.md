# Architecture

[Decision records](adr/) explain the design. [Results](results/README.md) give the evidence.

## Components

![The CLI submits jobs through the API. Workers claim jobs in Postgres, call the model provider and start sandboxed tool containers.](diagrams/job-components.svg)

| Component | Code | What it does |
|---|---|---|
| `api` | `src/runtime/api/` | Accepts jobs, serves jobs, steps and a read-only [status page](components/api.md#status-page), takes cancels and approval answers. Holds no state. |
| `worker` | `src/runtime/worker/` | Runs one job at a time under a lease; any worker can continue any job. Posts parked jobs' questions to `NOTIFY_URL`. |
| `postgres` | `migrations/`, `src/runtime/store/` | Jobs, the step log and the queue. Runs under an init process. |
| `migrate` | `migrations/`, `src/runtime/store/migrate.py` | Runs the migrations as the owner, sets the login of the [app role](components/database-roles.md), and exits. `api` and `worker` start after it. |
| `fake-provider` | `services/fake_provider/` | Answers `POST /v1/messages` from scenario files and logs each request. |
| `fake-tracker`, `fake-forge` | `services/fake_tracker/`, `services/fake_forge/` | A stand-in issue tracker, and a stand-in for Gitea's files and pull request API. Each records its operation ids. |
| `fake-receiver` | `services/fake_receiver/` | A stand-in for the operator's receiver of questions. Logs each POST; can answer an error or hang. |
| Host check | `packages/allowed_hosts/` | Shared by `api` and the fakes: a request must name the service in `Host` ([API](components/api.md)). |
| Access review generator | `packages/access_review/` | Builds a synthetic access-review job from a seed, with its two answer keys and a hash commitment ([Access review generator](testing/access-review.md)). |
| `gitea` | `compose/docker-compose.lab.yml` | A real issue tracker and forge for the [lab demo](guides/lab-demo.md). Not in `make up`. |
| Provider client | `src/runtime/provider/` | The worker's one way to call a model: the official SDK behind a `Provider` interface. |
| Tools | `src/runtime/tools/`, `packages/forge_tools/` | `run_shell` and `list_dir` run in a container per call; `read_file` and `create_issue` in the worker. `push` and `open_pull_request` are [forge tools](claude-code/forge-tools.md). |
| Sandbox | `src/runtime/sandbox/` | Starts, reads and removes the container of each sandboxed call. A scoped call also gets a guard container. |
| Coding agent runner | `src/runtime/worker/claude_code.py` | Runs a [`claude_code` job](claude-code/claude-code-jobs.md) in one container per claim, behind a guard of its own, and removes both at every end. |
| Model proxy | `src/runtime/worker/model_proxy.py`, `runtime_tools.py` | Serves a `claude_code` container's [model calls](claude-code/model-proxy.md), checked and within the budget, and its [runtime tool calls](claude-code/runtime-tools.md). |
| CLI | `src/runtime/cli.py`, `src/runtime/verify.py` | `runtime submit`, `list`, `status`, `logs`, `answer`, `approve`, `deny`, `cancel` talk to the API. `runtime verify` reads the database. |

## How a job runs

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
| The conversation | The step log, table `steps` | A worker, once, when it gets the job |
| Status, lease, token count, deadline, cancel request | The job's row in `jobs` | The claim, the worker's fenced writes and its cancel watcher |
| The files the tools left | `WORKSPACE_ROOT/<job id>` | The tools of whichever worker holds the job |

A worker replays the log into the conversation (`worker/replay.py`) and folds
in each step it writes itself. A job another worker left is read the same way.
Only a tool call with an intent and no result needs more: see
[Interrupted tool calls](tools/interrupted-calls.md).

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

## Pages

| Page | Covers |
|---|---|
| [Running jobs](guides/usage.md) | The examples, job files, the CLI |
| [API](components/api.md) | Routes and the event stream |
| [Job statuses](components/job-statuses.md) | The statuses a job moves through |
| [Jobs and steps](components/data-model.md) | Who moves a job, tables, step kinds |
| [Database roles](components/database-roles.md) | The owner, the app role, and the start check |
| [Hash chain](components/step-log-chain.md) | How the step log is chained, and what a change runs into |
| [Backup and restore](guides/backup.md) | `make backup` and `make restore`: what a backup holds, a restore into an empty database, the limits |
| [Durability](components/durability.md) | Claim, lease, fencing, takeover, graceful stop |
| [Interrupted tool calls](tools/interrupted-calls.md) | When a call runs again, and when a person is asked |
| [Sandbox](tools/sandbox.md) | The container of a tool call and its time bounds |
| [claude_code jobs](claude-code/claude-code-jobs.md) | A coding agent's container per claim, its network, its ends and its cleanup |
| [The model proxy](claude-code/model-proxy.md) | A `claude_code` container's model calls: checks, the budget, steps, refusals |
| [A claude_code job's workspace](claude-code/claude-code-workspace.md) | Its size limits, the session, the worker's writes into it, its removal |
| [The coding agent's image](claude-code/claude-code-image.md) | What it holds, the container's processes, the agent's flags, its measured limits |
| [Skills](claude-code/skills.md) | The skill folders a `claude_code` job names: the volume, the check, the hash, the mount |
| [Runtime tools](claude-code/runtime-tools.md) | A `claude_code` job's outside changes: the CLI, the route, the key, the same call after a takeover. [Forge tools](claude-code/forge-tools.md): push and pull request. |
| [Scope](tools/scope.md) | What a tool can reach on the network |
| [Cancel, deadline and budget](components/halt.md) | How a job is stopped and kept inside its limits |
| [Backoff](components/backoff.md) | How a job waits out a 429, a 529 or an error that may pass |
| [Approval](guides/approval.md) | Asking a person before a tool call runs |
| [Settings](guides/settings.md) | Environment variables |
| [The Claude API](guides/claude-api.md) | The stack and the runs on a real model |
| [Testing](testing/README.md) | Suites, failure switches, commands |
| [The contract test](testing/contract-test.md) | The fake provider against the Claude API, both ways |
| [Long job](testing/long-job.md) | One job longer than the context window, compared request by request with an uninterrupted run |
| [Kill runs](testing/kill-runs.md) | Killed workers judged without a reference run, on the fake provider or a real model |
| [Access review generator](testing/access-review.md) | A synthetic organisation rendered as one job, its two keys and the commitment command |
| [Long-job grader](testing/long-job-grader.md) | That job on the long stack, killed three times and graded by its outcome |
| [Results](results/README.md) | The evidence behind each guarantee |
| [Runs against the Claude API](results/api.md) | Eight jobs with a real model |
| [Known limits](limits.md) | What is accepted and what is not built |
| [OWASP APTS](security/apts.md) | The APTS requirements of the runtime's layer, and the status of each |
| [Framework mapping](security/framework-mapping.md) | OWASP Agentic Top 10, 12-Factor Agents and AWS reliability, item by item |
