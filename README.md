# agent-runtime

agent-runtime runs AI agents on long jobs. If a worker crashes, another one can take over the job.
Postgres keeps a log of the steps, and a shared workspace keeps the files.
You set a token budget and a deadline for each job.

[Quickstart](#quickstart) · [Documentation](docs/README.md) · [Architecture](docs/architecture.md) · [Results](#results) · [Known limits](docs/limits.md)

## How it works

![The CLI submits a job through the API. A worker claims it from Postgres, starts Docker containers and calls the model provider directly or through its proxy.](docs/diagrams/runtime-overview.svg)

The default stack uses a local fake provider. The [Claude API](docs/guides/claude-api.md) is the only live
provider. The worker uses the SDK for its default Python loop (`agent`) and its proxy for [Claude Code](docs/claude-code/claude-code-jobs.md) (`claude_code`). [Full-size diagram](docs/diagrams/runtime-overview.svg)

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

## Quickstart

Requires Linux with GNU `stat`, Docker with Compose, Make and [uv](https://docs.astral.sh/uv/).
No API key is needed for the default stack.

```sh
git clone https://github.com/sindredg/agent-runtime.git
cd agent-runtime
make up
uv run runtime submit examples/hello.json --follow
```

The [example](examples/hello.json) reads `hello.txt`. Look for
`Hello from the workspace.` in the tool result and `succeeded` at the end.
[Walk through the six recorded steps](docs/components/agent-loop.md#follow-the-quickstart). Run `make down` to stop the stack and keep the data.

**Keep the API on localhost.** It [has no authentication](docs/limits.md#api). Workers share one Docker host,
one Postgres instance and a workspace volume.

## Example: a worker crashes after opening an issue

A worker holds a job for a limited time, its lease, and keeps renewing it. Before it opens an issue, it
saves what it is about to do. Here, Worker 1 opens the issue and crashes before it saves the result. Its
lease runs out. Worker 2 sees the unfinished call and looks for its operation ID in Gitea before trying again.

[![After Worker 1 crashes and its lease expires, Worker 2 finds operation ID abc123 in issue #42 and saves the missing result without opening a second issue.](docs/diagrams/issue-recovery.svg)](docs/diagrams/issue-recovery.svg)

Run `make lab` to try the [Gitea demo](docs/guides/lab-demo.md) with its own IDs.

If the check is inconclusive, an `agent` job [waits for a person](docs/tools/interrupted-calls.md). A [`claude_code` runtime tool](docs/claude-code/runtime-tools.md) returns an error instead.
[Duplicate writes remain possible](docs/limits.md#the-main-one-fencing-protects-the-database-not-the-outside-world)
if a paused worker sends a request after losing its lease.

## Results

The [recorded runs](docs/results/README.md) do not measure throughput scaling.

| Recorded run | Outcome |
|---|---|
| [Python agent](docs/results/durability.md#a-job-survives-a-worker-stopping) · fake provider | All 200 jobs succeeded across 169 kill signals, with 143 jobs needing a takeover. |
| [Claude Code](docs/results/claude-code-kills.md#a-job-survives-a-worker-stopping) · fake provider and forge | All 30 interrupted builds succeeded, and each build's file listing in turn 6 matched the expected one. [Later changes are not checked](docs/results/claude-code-kills.md#a-job-survives-a-worker-stopping). |
| [Issue recovery](docs/results/kill-runs.md#the-after_tool_ran-test-on-sonnet) · Claude API, fake issue tracker | All five Sonnet jobs recovered with one issue per operation ID. |

<details>
<summary>Detailed results, test conditions and failure cases</summary>

Runs by commit · [Most suites at `e2e5e97`](docs/results/README.md#the-run) · [`claude_code` at `d024d0f`](docs/results/README.md#the-claude_code-rows) · [Database cuts in PR 552](docs/results/database-cut.md#the-runs)

Rows are for `agent` jobs unless they name Claude Code, except push and pull request
(`claude_code`) and lost database (both). A `claude_code` job has
[no scope and no approval gate](docs/claude-code/claude-code-jobs.md#one-claim).

| Mechanism | Recorded evidence | Real model |
|---|---|---|
| **Recovery** | What happened when a worker crashed, lost its lease or lost access to Postgres. | |
| Worker recovery | [200 of 200 jobs succeeded](docs/results/durability.md#a-job-survives-a-worker-stopping) | [Kill runs on three models, one test on a fourth](docs/results/kill-runs.md#runs) |
| Interrupted issue creation | [No operation ID produced two issues in 206 runs](docs/results/durability.md#an-unsafe-tool-call-does-not-run-twice-without-approval) | [No duplicate issues per operation ID in the baseline runs](docs/results/kill-runs.md#runs) |
| Push and pull request | [One create request per operation on the fake forge](docs/results/forge-tools.md) with [limits](docs/claude-code/forge-tools.md#limits) | None |
| Stale worker | [The stale worker wrote no steps after takeover](docs/results/durability.md#a-stale-worker-cannot-corrupt-a-job) | None |
| Lost lease | [The old worker, unpaused, started no model call or container, and its command ended within 0.5 s of the takeover](docs/results/database-cut.md#times) in 4 of 4 runs | None |
| Lost database | [From 5 s into a cut until its end no new model call or container, and work in flight over within 60 s](docs/results/database-cut.md). 13 of 15 runs, then 3 of 3 and 5 of 5 | None |
| Context summaries | [Same requests after 12 planned kills](docs/results/long-job.md) | [Sonnet passed the control, Haiku missed two violations](docs/results/long-job-real-model.md) |
| Claude Code recovery | [30 of 30 interrupted builds passed](docs/results/claude-code-kills.md#a-job-survives-a-worker-stopping) | None |
| **Limits and cost** | What happened when a job reached a limit, repeated itself or kept crashing its worker. | |
| Budget, deadline and cancellation | [Agent jobs](docs/results/controls.md#budget-deadline-and-cancel) ended, and [Claude Code containers](docs/results/claude-code-limits.md) were gone, within 5 s of a deadline or cancel. Both kinds stayed inside the budget, with [limits](docs/limits.md#halt-and-budget) | [Two budget tests](docs/results/api.md#the-runs) |
| Repeated tool calls | [Stopped at the fifth identical result](docs/results/controls.md#a-job-that-repeats-itself) | None |
| Repeated worker crashes | [Job failed after five takeovers](docs/results/durability.md#a-job-that-crashes-its-worker-does-not-loop-forever) | None |
| Rate limiting | [One job waited out 60 seconds of HTTP 429 responses](docs/results/controls.md#a-busy-provider-slows-a-job) without a shared rate limit across workers. | None |
| Tool output | [100 MB truncated to 64 KiB](docs/results/controls.md#bad-tool-output) | None |
| **Security and approval** | What an agent could reach, which calls waited for a person, and which changes to the step log were found. | |
| Sandbox and network scope | [23 of 23 escape tests passed](docs/results/sandbox.md) with [limits](docs/tools/tool-execution.md#sandbox-and-scope) | None |
| Approval | [134 issues for 134 approvals](docs/results/controls.md#approval-before-a-tool-call) | [One approved call and one denied](docs/results/api.md#the-runs) |
| Approval notifications | [Every question arrived in three tests of 20 jobs each](docs/results/notify.md) | None |
| Stale Claude Code container | [Stale calls returned HTTP 401 in three runs](docs/results/claude-code-kills.md#a-stale-containers-calls-are-refused-after-a-takeover) | None |
| Step log integrity | [Verify named each of 9 tampering cases and passed 484 unchanged jobs](docs/results/durability.md#the-step-log-cannot-be-changed-without-detection) with [limits](docs/components/step-log-chain.md#what-it-does-not-catch) | None |

With [intent logging disabled](docs/results/kill-runs.md#with-the-intent-write-switched-off),
every run produced duplicates in five of five jobs, on the fake provider and on Haiku.

</details>

## Documentation

- **Run jobs** · [CLI and examples](docs/guides/usage.md) · [Claude API](docs/guides/claude-api.md) · [Settings](docs/guides/settings.md)
- **Explore the design** · [Architecture](docs/architecture.md) · [Worker handoff](docs/diagrams/worker-handoff.svg) · [Decisions](docs/adr/README.md)
- **Check the limits** · [Test reports](docs/results/README.md) · [Known limits](docs/limits.md) · [OWASP APTS](docs/security/apts.md)

<details>
<summary>Commands for testing, logs, backups and cleanup</summary>

| Command | Purpose |
|---|---|
| `make up-claude` | Start the stack with the worker using the paid Claude API |
| `make logs` | Follow service logs |
| `make test` | Run unit tests ([Testing](docs/testing/README.md)) |
| `make backup` | Back up Postgres to `backups/` ([Backup and restore](docs/guides/backup.md)) |
| `make restore BACKUP=<file>` | Restore a backup into an empty database |
| `make clean` | Delete the stack's volumes, including the lab's Gitea data |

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
