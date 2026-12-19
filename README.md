# agent-runtime

A Python runtime for long-running AI agent jobs. Workers record model calls
and tool actions in Postgres. If a worker dies, another can claim the same
job when its lease expires and continue from the step log and shared workspace.

[Quickstart](#quickstart) · [How it works](#how-it-works) · [Recovery demo](docs/lab-demo.md) · [Results](#results) · [Known limits](docs/limits.md)

## What happens when a worker dies mid-request?

Gitea creates an issue, then the worker dies before saving the result in
Postgres. Repeating the request could open a duplicate.

![Worker A records a step and stops. After its lease expires, Worker B claims the job and reads the step log.](docs/diagrams/worker-handoff.svg)

Before calling `create_issue`, the worker records its intent in Postgres.
The next worker sees an intent without a result and checks Gitea for the
operation ID. It records the existing issue if it finds one and can retry
the call if the check reports that nothing happened.

If the check is inconclusive, an `agent` job [waits for a person](docs/interrupted-calls.md).
For a `claude_code` job, the [runtime tool](docs/runtime-tools.md)
returns an error without repeating the action.

[Duplicate writes are still possible](docs/limits.md#the-main-one-fencing-protects-the-database-not-the-outside-world)
if a worker checks its lease, pauses until another worker takes over, then
sends the request.

## Quickstart

Use Linux with GNU `stat`, Docker with Compose, Make and [uv](https://docs.astral.sh/uv/).
The default stack uses a local fake model provider and requires no API key.
Keep the API on localhost. It [has no authentication](docs/limits.md#api).

```sh
git clone https://github.com/sindredg/agent-runtime.git
cd agent-runtime
make up
uv run runtime submit examples/hello.json --follow
```

The [example job](examples/hello.json) asks the agent to read `hello.txt`.
The local provider scripts the model replies. The worker reads the file.
Look for `tool_result` with `Hello from the workspace.`, followed by a
final status of `succeeded`.

- Run `make lab` to [reproduce the Gitea recovery example](docs/lab-demo.md).
- Try [shell commands, CI triage or human approval](docs/usage.md#examples).
- Stop the stack with `make down` to keep the database. `make clean` deletes the volumes, including the lab's Gitea data.

## How it works

1. The **API** accepts a job spec and stores it in Postgres. The CLI can follow the job through the API's event stream.
2. A **worker** claims one eligible job at a time directly from Postgres. By default it renews a 30-second lease every 10 seconds.
3. The **agent loop** calls the model and runs tools. The worker enforces the token budget and deadline, watches for cancellation and records progress.

| Job kind | Where the loop runs | How a new worker continues |
|---|---|---|
| [`agent`](docs/architecture.md) | Python in the worker. Each `run_shell` or `list_dir` call gets its own container. | Rebuilds the conversation from the step log and checks any interrupted tool call. |
| [`claude_code`](docs/claude-code-jobs.md) | Claude Code in a container per claim. Model calls go through the [worker's proxy](docs/model-proxy.md). | Starts a fresh container on the same workspace and [resumes the session](docs/claude-code-workspace.md#the-session) if the session file exists. |

The default worker runs `agent` jobs. To run `claude_code` jobs,
[configure the worker and coding agent image](docs/claude-code-jobs.md#a-worker-that-runs-them).

**Deployment limits.** Workers share one Docker host, one Postgres instance
and a workspace volume. Losing the host or database stops all jobs.

## Results

The [test reports](docs/results/README.md) document the commits, setup and
limitations of these runs. Throughput scaling has not been measured.

| Test | Observed result |
|---|---|
| [Worker recovery](docs/results/durability.md#a-job-survives-a-worker-stopping) · fake provider | All 200 jobs succeeded. The test sent 169 kill signals and 143 jobs needed a takeover. |
| [Claude Code recovery](docs/results/claude-code-kills.md#a-job-survives-a-worker-stopping) · fake provider and forge | All 30 interrupted builds finished with the expected files. |
| [Interrupted issue creation](docs/results/kill-runs.md#the-after_tool_ran-test-on-sonnet) · Claude API | All five Sonnet jobs recovered with one issue per operation ID. |
| [Intent logging disabled](docs/results/kill-runs.md#with-the-intent-write-switched-off) · fake provider and Claude API | All five jobs in each run created duplicate issues. The Claude API runs used Haiku. |

<details>
<summary>Full results by mechanism, including tests on real models</summary>

Most fake-provider results come from [one host at `e2e5e97`](docs/results/README.md#the-run).
The notification report includes additional runs. The `claude_code` reports
cover [CI and local runs at `d024d0f`](docs/results/README.md#the-claude_code-rows).
See also [tests with safeguards disabled](docs/results/switched-off.md).

| Mechanism | Recorded evidence | Real model |
|---|---|---|
| Worker recovery | [200 of 200 jobs succeeded](docs/results/durability.md#a-job-survives-a-worker-stopping) | [Kill runs on four models](docs/results/kill-runs.md#runs) |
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
| Throughput as workers increase | Not measured | None |

</details>

## On the Claude API

The [Claude API setup](docs/claude-api.md) uses paid model calls.
See the [eight example runs](docs/results/api.md), [provider contract tests](docs/contract-test.md#runs)
and [long-job evaluation](docs/results/long-job-real-model.md). In the Sonnet run,
both jobs ended with `succeeded`. Only the job with the original summary
passed the task grader.

## Documentation

- [Job files and CLI](docs/usage.md) · [API](docs/api.md) · [Settings](docs/settings.md)
- [Architecture](docs/architecture.md) · [Worker recovery](docs/durability.md) · [Design decisions](docs/adr/README.md)
- [Known limits](docs/limits.md) · [OWASP APTS coverage and gaps](docs/apts.md) · [Backup and restore](docs/backup.md)

## Development

| Command | Purpose |
|---|---|
| `make up-claude` | Start the stack with the worker using the paid Claude API |
| `make logs` | Follow service logs |
| `make test` | Run unit tests |
| `make backup` | Back up Postgres to `backups/` |
| `make restore BACKUP=<file>` | Restore a backup into an empty database |

See [Testing](docs/testing.md) for the integration suites, failure tests and lint commands.

## License

[Apache License 2.0](LICENSE)
