# agent-runtime

A durable execution runtime for long AI agent jobs, built on Postgres and Docker.
If a worker crashes, another one takes over the job and checks a risky action before trying it again.
A job runs the built-in Python agent loop (`agent`) or [Claude Code](docs/claude-code/claude-code-jobs.md) in a container (`claude_code`).

**Status:** finished at version 0.1.0, with no further development planned. The shipped stack runs `agent` jobs only: `claude_code` jobs ran in the test stacks and [need a worker of their own](docs/limits.md#not-built).

[Quickstart](#quickstart) · [Results](#results) · [How it works](#how-it-works) · [Architecture](docs/architecture.md) · [Documentation](docs/README.md) · [Known limits](docs/limits.md)

![The CLI submits a job through the API. A worker claims it from Postgres, starts Docker containers and calls the model provider directly or through its proxy.](docs/diagrams/runtime-overview.svg)

The default stack uses a local fake provider; the [Claude API](docs/guides/claude-api.md) is the only live provider. [Full-size diagram](docs/diagrams/runtime-overview.svg)

## What it enforces

- **Lease-fenced takeover:** workers hold Postgres leases with monotonic epochs, blocking stale writes and answering stale `claude_code` containers with HTTP 401 ([Durability](docs/components/durability.md)).
- **Intent-logged side effects:** risky calls save an operation ID before running, so a takeover checks the remote system first or parks for a person ([Interrupted calls](docs/tools/interrupted-calls.md)).
- **Sandboxed tools and scope:** shell and directory calls run in per-call Docker containers with seccomp and optional network-namespace guards, mapped to [OWASP APTS](docs/security/apts.md) ([Tools](docs/tools/tool-execution.md)).
- **Tamper-evident step log:** steps are hash-chained in Postgres under split database roles (`owner` and `app`) and checked with `runtime verify` ([Step log chain](docs/components/step-log-chain.md)).
- **Limits and approvals:** token budgets, deadlines, repeat-call stops, cancellations and human approval gates with webhook notifications ([Limits](docs/components/halt.md), [Approval](docs/guides/approval.md)).
- **For `agent` jobs only:** network scope, approvals, repeat-call stops and waiting for a person. A `claude_code` job runs in [one container per claim](docs/claude-code/claude-code-jobs.md#the-network) that reaches only its worker.

## Quickstart

Requires Linux with GNU `stat`, Docker with Compose, Make and [uv](https://docs.astral.sh/uv/). No API key is needed for the default stack.

```sh
git clone https://github.com/sindredg/agent-runtime.git
cd agent-runtime
make up
uv run runtime submit examples/hello.json --follow
```

The [example](examples/hello.json) reads `hello.txt`; look for `Hello from the workspace.` in the tool result and `succeeded` at the end.
[Walk through the six recorded steps](docs/components/agent-loop.md#follow-the-quickstart). Run `make down` to stop the stack and keep the data, or `make clean` to delete its volumes, the lab's Gitea data included.

**Keep the API on localhost.** It [has no authentication](docs/limits.md#api), and workers share one Docker host, one Postgres instance and a workspace volume.

## Example: a worker crashes after opening an issue

A worker holds a job under a lease and keeps renewing it, saving each risky call before running it. Here, Worker 1 opens an issue and crashes before saving the result; once its lease runs out, Worker 2 sees the unfinished call and checks Gitea for its operation ID before retrying.

[![After Worker 1 crashes and its lease expires, Worker 2 finds operation ID abc123 in issue #42 and saves the missing result without opening a second issue.](docs/diagrams/issue-recovery.svg)](docs/diagrams/issue-recovery.svg)

If the check is inconclusive, an `agent` job [waits for a person](docs/tools/interrupted-calls.md) while a [`claude_code` runtime tool](docs/claude-code/runtime-tools.md) returns an error.
[Duplicate writes remain possible](docs/limits.md#the-main-one-fencing-protects-the-database-not-the-outside-world) if a paused worker sends a request after losing its lease.

## Results

Mechanisms are checked under kills, database cuts and escape attempts, with [switched-off runs](docs/results/switched-off.md) showing the tests fail when a guard is disabled. The [recorded runs](docs/results/README.md) do not measure throughput scaling.

| Check | Recorded outcome |
|---|---|
| **On the Claude API** | |
| [App delivery](docs/results/app-delivery.md) · Claude Code | 8 of 9 runs lost one to five workers, built an app and opened exactly one pull request. The other one did not push, and [two runs failed a check](docs/results/app-delivery.md). |
| [Long job](docs/results/long-job-real-model.md) · Sonnet | One 27-minute job passed after 15 summaries and three takeovers. An earlier one on Haiku finished, but missed 2 of 12 violations. |
| [Issue recovery](docs/results/kill-runs.md#the-after_tool_ran-test-on-sonnet) · Sonnet, fake tracker | All 5 jobs recovered after a crash, with one issue per operation ID. |
| [Intent logging switched off](docs/results/kill-runs.md#with-the-intent-write-switched-off) · Haiku, fake tracker | With the record of the call switched off, 5 of 5 jobs opened a duplicate issue. The fake provider gave the same result. |
| [Five of the app deliveries with a restart script](docs/results/without-the-runtime.md), without the runtime · control | All 5 finished on one machine, each with one pull request, so a script can be enough for such jobs. It has no second worker and no durable step log. |
| **On the fake provider or without a model** | The fake provider is a scripted stand-in for the model, so hundreds of kills can be repeated from a seed. |
| [Worker kill recovery](docs/results/README.md#random-kills-at-1235b1d) | All 600 jobs in three random-kill tests succeeded, with 607 kills and 360 takeovers. |
| [Claude Code recovery](docs/results/claude-code-kills.md#a-job-survives-a-worker-stopping) · fake forge | All 30 interrupted builds succeeded, and their file listings in turn 6 matched. [Later changes are not checked](docs/results/claude-code-kills.md#a-job-survives-a-worker-stopping). |
| [Sandbox and network scope](docs/results/sandbox.md) | 23 of 23 escape tests passed, with [limits](docs/tools/tool-execution.md#sandbox-and-scope). |
| [Step log integrity](docs/results/durability.md#the-step-log-cannot-be-changed-without-detection) | `runtime verify` caught 9 of 9 tampering cases and passed 484 unchanged jobs, with [limits](docs/components/step-log-chain.md#what-it-does-not-catch). |

<details>
<summary>Detailed results, test conditions and failure cases</summary>

Runs by commit · [Most suites at `e2e5e97`](docs/results/README.md#the-run) · [`claude_code` at `d024d0f`](docs/results/README.md#the-claude_code-rows) · [Database cuts in PR 552](docs/results/database-cut.md#the-runs)

Rows are for `agent` jobs unless they name Claude Code, except push and pull request (`claude_code`) and lost database (both). A `claude_code` job has [no scope and no approval gate](docs/claude-code/claude-code-jobs.md#one-claim).

| Mechanism | Recorded evidence | Real model |
|---|---|---|
| **Recovery** | What happened when a worker crashed, lost its lease or lost access to Postgres. | |
| Worker recovery | [200 of 200 jobs succeeded](docs/results/durability.md#a-job-survives-a-worker-stopping) | [Kill runs on three models, one test on a fourth](docs/results/kill-runs.md#runs) |
| Interrupted issue creation | [No operation ID produced two issues in 206 runs](docs/results/durability.md#an-unsafe-tool-call-does-not-run-twice-without-approval) | [No duplicate issues per operation ID in the baseline runs](docs/results/kill-runs.md#runs) |
| Push and pull request | [One create request per operation on the fake forge](docs/results/forge-tools.md) with [limits](docs/claude-code/forge-tools.md#limits) | [Exactly one pull request in 8 of 9 runs, none in the other](docs/results/app-delivery.md) |
| Stale worker | [The stale worker wrote no steps after takeover](docs/results/durability.md#a-stale-worker-cannot-corrupt-a-job) | None |
| Lost lease | [The old worker, unpaused, started no model call or container, and its command ended within 0.5 s of the takeover](docs/results/database-cut.md#times) in 4 of 4 runs | None |
| Lost database | [From 5 s into a cut until its end no new model call or container, and work in flight over within 60 s](docs/results/database-cut.md). 13 of 15 runs, then 3 of 3 and 5 of 5 | None |
| Context summaries | [Same requests after 12 planned kills](docs/results/long-job.md) | [Sonnet passed the control, Haiku missed two violations](docs/results/long-job-real-model.md) |
| Claude Code recovery | [30 of 30 interrupted builds passed](docs/results/claude-code-kills.md#a-job-survives-a-worker-stopping), and a stale container's calls [got HTTP 401](docs/results/claude-code-kills.md#a-stale-containers-calls-are-refused-after-a-takeover) in three runs | [9 of 9 jobs went on after a lost worker, 8 delivered, and two runs failed a check](docs/results/app-delivery.md) |
| **Limits and cost** | What happened when a job reached a limit, repeated itself or kept crashing its worker. | |
| Budget, deadline and cancellation | [Agent jobs](docs/results/controls.md#budget-deadline-and-cancel) ended, and [Claude Code containers](docs/results/claude-code-limits.md) were gone, within 5 s of a deadline or cancel. Both kinds stayed inside the budget, with [limits](docs/limits.md#halt-and-budget) | [Two budget tests](docs/results/api.md#the-runs) |
| Repeated tool calls | [Stopped at the fifth identical result](docs/results/controls.md#a-job-that-repeats-itself) | None |
| Repeated worker crashes | [Job failed after five takeovers](docs/results/durability.md#a-job-that-crashes-its-worker-does-not-loop-forever) | None |
| Rate limiting | [One job waited out 60 seconds of HTTP 429 responses](docs/results/controls.md#a-busy-provider-slows-a-job) without a shared rate limit across workers. | None |
| Tool output | [100 MB truncated to 64 KiB](docs/results/controls.md#bad-tool-output) | None |
| **Approval** | Which calls waited for a person. The sandbox and the step log are in the table above. | |
| Approval | [134 issues for 134 approvals](docs/results/controls.md#approval-before-a-tool-call) | [One approved call and one denied](docs/results/api.md#the-runs) |
| Approval notifications | [Every question arrived in three tests of 20 jobs each](docs/results/notify.md) | None |

</details>

## How it works

| Component | Role |
|---|---|
| [Job](docs/components/job-statuses.md) | A task with a prompt, optional files, a token budget and a deadline. |
| [CLI](docs/guides/usage.md) | Submits jobs, follows progress and sends approval decisions to the API. |
| [Runtime API](docs/components/api.md) | Queues jobs in Postgres, streams events and handles approvals and cancellations. |
| [Postgres](docs/components/data-model.md) | Stores the queue, job status, leases and step log. |
| [Worker](docs/components/durability.md) | Claims one job at a time, renews its lease and enforces its limits. |
| [Agent loop](docs/components/agent-loop.md) | Sends context to the model, runs requested tools and feeds the results back. |
| [Model provider](docs/components/model-provider.md) | Answers model requests from the worker, using scripted replies by default. |
| [Model proxy](docs/claude-code/model-proxy.md) | Runs in the worker and forwards coding agent requests with the worker's credentials. |
| [Tools and sandbox](docs/tools/tool-execution.md) | Determine which actions run in the worker and which run in Docker. |
| [Workspace](docs/components/workspace.md) | Preserves files and any saved agent session between claims. |

## Documentation

- **Run jobs** · [CLI and examples](docs/guides/usage.md) · [Claude API](docs/guides/claude-api.md) · [Settings](docs/guides/settings.md)
- **Explore the design** · [Architecture](docs/architecture.md) · [Worker handoff](docs/diagrams/worker-handoff.svg) · [Decisions](docs/adr/README.md)
- **Check the limits** · [Test reports](docs/results/README.md) · [Known limits](docs/limits.md) · [OWASP APTS](docs/security/apts.md)

<details>
<summary>Commands for the lab, testing and backups</summary>

| Command | Purpose |
|---|---|
| `make up-claude` | Start the stack with the worker using the paid Claude API |
| `make lab` | Try this crash on a local Gitea ([demo](docs/guides/lab-demo.md)) |
| `make test` | Run unit tests ([Testing](docs/testing/README.md)) |
| `make backup`, `make restore BACKUP=<file>` | Back up Postgres to `backups/`, or restore into an empty database ([Backup and restore](docs/guides/backup.md)) |

</details>

## Repository layout

```text
agent-runtime/
├── src/runtime/  The runtime: api/, worker/, store/, sandbox/, tools/, provider/, cli.py
├── packages/     Libraries: forge tools, access review generator, host name check
├── services/     Fakes: model provider, issue tracker, code forge, notification receiver
├── images/       Dockerfiles: sandbox, network guard, coding agent
├── skills/       Skills for claude_code jobs, such as app-builder
├── migrations/   Database schema, one Alembic revision per change
├── compose/      Additions to docker-compose.yml: Claude API, lab demo, test runs
├── examples/     Jobs to submit with the CLI
├── tests/        Unit, integration, contract, escape, chaos, kill, lab and long-job tests
├── scripts/      Linters, backup and restore, runs with a mechanism switched off
├── .github/      Workflows: CI, manual runs, check of pinned images
└── docs/         Guides, components, tools, testing, results, security, decisions (adr/)
```

## License

[Apache License 2.0](LICENSE)
