# agent-runtime

A Python runtime for long-running AI agent jobs. If a worker stops, another
can take over the job when its lease expires. Postgres keeps the step log
and the shared workspace keeps the files.

[Quickstart](#quickstart) · [Architecture](docs/architecture.md) · [Results](#results) · [Known limits](docs/limits.md)

## How it works

![The CLI submits a job through the API. A worker claims it from Postgres, uses the model provider and workspace, and runs either the Python agent loop or Claude Code.](docs/diagrams/runtime-overview.svg)

| Component | Role |
|---|---|
| [Job](docs/job-statuses.md) | A task with a prompt, optional files, a token budget and a deadline. |
| [CLI](docs/usage.md) | Submits jobs, follows progress and sends approval decisions to the API. |
| [Runtime API](docs/api.md) | Queues jobs in Postgres, streams events and handles approvals and cancellations. |
| [Postgres](docs/data-model.md) | Stores the queue, job status, leases and step log. |
| [Worker](docs/durability.md) | Claims one job at a time, renews its lease and enforces its limits. |
| [Agent loop](docs/agent-loop.md) | Sends context to the model, runs requested tools and feeds the results back. |
| [Model provider](docs/model-provider.md) | Answers model requests from the worker. The default provider uses scripted replies. |
| [Model proxy](docs/model-proxy.md) | Runs in the worker and forwards Claude Code requests with the worker's credentials. |
| [Tools and sandbox](docs/tool-execution.md) | Determine which actions run in the worker and which run in Docker. |
| [Workspace](docs/workspace.md) | Preserves files and any saved Claude Code session between claims. |

The job kind determines who runs the loop. The default `agent` uses Python
in the worker. [`claude_code`](docs/claude-code-jobs.md) runs Claude Code
in a container. In both cases the **worker** [contacts the model provider](docs/model-provider.md).

## Quickstart

Requires Linux with GNU `stat`, Docker with Compose, Make and [uv](https://docs.astral.sh/uv/).
The default stack uses a local fake model provider and needs no API key.

```sh
git clone https://github.com/sindredg/agent-runtime.git
cd agent-runtime
make up
uv run runtime submit examples/hello.json --follow
```

The [example](examples/hello.json) reads `hello.txt`. Look for
`Hello from the workspace.` in the tool result and `succeeded` at the end.
[Walk through the six recorded steps](docs/agent-loop.md#follow-the-quickstart).
Run `make down` to stop the stack and keep the data.

**Keep the API on localhost.** It [has no authentication](docs/limits.md#api).
Workers share one Docker host, one Postgres instance and a workspace volume.

## What happens when a worker dies mid-request?

In the [Gitea demo](docs/lab-demo.md), a worker opens an issue and stops
before saving the result. Run `make lab` to reproduce this sequence.

![Worker 1 records its intent, opens the issue in Gitea and stops before storing the result. Worker 2 takes the job over, finds the issue by its operation id in Gitea, and stores it as a recovered result.](docs/diagrams/lab-takeover.svg)

1. **Before the call**, the worker records `tool_intent` in Postgres.
2. **After the lease expires**, a new worker claims the job and finds the intent without a result.
3. **Before retrying**, it checks Gitea for the operation ID. It finds the issue and records the result without opening a second one.

If the check is inconclusive, an `agent` job [waits for a person](docs/interrupted-calls.md).
A [`claude_code` runtime tool](docs/runtime-tools.md) returns an error instead.
[Duplicate writes remain possible](docs/limits.md#the-main-one-fencing-protects-the-database-not-the-outside-world)
if a paused worker sends a request after losing its lease.

## Results

These are recorded runs at [specific commits](docs/results/README.md). Throughput scaling remains unmeasured.

| Recorded run | Outcome |
|---|---|
| [Python agent](docs/results/durability.md#a-job-survives-a-worker-stopping) · fake provider | 200 of 200 jobs succeeded. The test sent 169 kill signals and 143 jobs needed a takeover. |
| [Claude Code](docs/results/claude-code-kills.md#a-job-survives-a-worker-stopping) · fake provider and forge | All 30 interrupted builds finished with the expected files. |
| [Issue recovery](docs/results/kill-runs.md#the-after_tool_ran-test-on-sonnet) · Claude API | All five Sonnet jobs recovered with one issue per operation ID. |

<details>
<summary>Detailed results, test conditions and failure cases</summary>

Most fake-provider results come from [one host at `e2e5e97`](docs/results/README.md#the-run).
The notification report includes additional runs. The `claude_code` reports
cover [CI and local runs at `d024d0f`](docs/results/README.md#the-claude_code-rows).

The lost database or lease row is from local runs of
[PR 552](https://github.com/sindredg/agent-runtime/pull/552); the last ran the merged worker code.
See also [tests with safeguards disabled](docs/results/switched-off.md).

| Mechanism | Recorded evidence | Real model |
|---|---|---|
| Worker recovery | [200 of 200 jobs succeeded](docs/results/durability.md#a-job-survives-a-worker-stopping) | [Kill runs on three models, one test on a fourth](docs/results/kill-runs.md#runs) |
| Interrupted issue creation | [No operation ID produced two issues in 206 runs](docs/results/durability.md#an-unsafe-tool-call-does-not-run-twice-without-approval) | [No duplicate issues per operation ID in the baseline runs](docs/results/kill-runs.md#runs) |
| Stale worker | [The stale worker wrote no steps after takeover](docs/results/durability.md#a-stale-worker-cannot-corrupt-a-job) | None |
| Repeated worker crashes | [Job failed after five takeovers](docs/results/durability.md#a-job-that-crashes-its-worker-does-not-loop-forever) | None |
| Budget, deadline and cancellation | [Agent controls](docs/results/controls.md#budget-deadline-and-cancel) and [Claude Code controls](docs/results/claude-code-limits.md) with [limits](docs/limits.md#halt-and-budget) | [Two budget tests](docs/results/api.md#the-runs) |
| Sandbox and network scope | [23 of 23 escape tests passed](docs/results/sandbox.md) with [limits](docs/limits.md#sandbox-and-scope) | None |
| Approval | [134 issues for 134 approvals](docs/results/controls.md#approval-before-a-tool-call) | [One approved call and one denied](docs/results/api.md#the-runs) |
| Tool output | [100 MB truncated to 64 KiB](docs/results/controls.md#bad-tool-output) | None |
| Repeated tool calls | [Stopped at the fifth identical result](docs/results/controls.md#a-job-that-repeats-itself) | None |
| Rate limiting | [One job waited out 60 seconds of HTTP 429 responses](docs/results/controls.md#a-busy-provider-slows-a-job). Workers have no shared rate limit. | None |
| Step log integrity | [484 jobs verified](docs/results/durability.md#the-step-log-cannot-be-changed-without-detection) with [limits](docs/step-log-chain.md#what-it-does-not-catch) | None |
| Context summaries | [Same requests after 12 planned kills](docs/results/long-job.md) | [Sonnet passed the control, Haiku missed two violations](docs/results/long-job-real-model.md) |
| Approval notifications | [Every question arrived in three tests of 20 jobs each](docs/results/notify.md) | None |
| Push and pull request | [One create request per operation on the fake forge](docs/results/forge-tools.md) with [limits](docs/forge-tools.md#limits) | None |
| Claude Code recovery | [30 of 30 interrupted builds passed](docs/results/claude-code-kills.md#a-job-survives-a-worker-stopping) | None |
| Stale Claude Code container | [Stale calls returned HTTP 401 in three runs](docs/results/claude-code-kills.md#a-stale-container-cannot-act-after-a-takeover) | None |
| Lost database or lease | [The worker started nothing new after 5 s and ended its work within 60 s](docs/results/database-cut.md): 16 of 18 runs, then 3 of 3 of the failed case and 6 of 6 after a fix | None |
| Throughput as workers increase | Not measured | None |

### On the Claude API

The [Claude API setup](docs/claude-api.md) uses paid model calls.
See the [eight example jobs](docs/results/api.md), [provider contract tests](docs/contract-test.md#runs)
and [long-job evaluation](docs/results/long-job-real-model.md). Both Sonnet jobs
in that evaluation ended with `succeeded`. Only the one with the original
summary passed the task grader.

### With the safeguard disabled

With [intent logging disabled](docs/results/kill-runs.md#with-the-intent-write-switched-off),
each run produced duplicate issues in five out of five jobs. These runs
used the fake provider and the Claude API with Haiku.

</details>

## Documentation

- **Run jobs** · [CLI and examples](docs/usage.md) · [Claude API](docs/claude-api.md) · [Settings](docs/settings.md)
- **Explore the design** · [Architecture](docs/architecture.md) · [Worker handoff](docs/diagrams/worker-handoff.svg) · [Decisions](docs/adr/README.md)
- **Check the limits** · [Test reports](docs/results/README.md) · [Known limits](docs/limits.md) · [OWASP APTS](docs/apts.md)

<details>
<summary>Commands for testing, logs, backups and cleanup</summary>

### Development

| Command | Purpose |
|---|---|
| `make up-claude` | Start the stack with the worker using the paid Claude API |
| `make logs` | Follow service logs |
| `make test` | Run unit tests |
| `make backup` | Back up Postgres to `backups/` |
| `make restore BACKUP=<file>` | Restore a backup into an empty database |
| `make clean` | Delete the stack's volumes, including the lab's Gitea data |

See [Testing](docs/testing.md) and [Backup and restore](docs/backup.md).

</details>

## License

[Apache License 2.0](LICENSE)
