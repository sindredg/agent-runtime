# agent-runtime

A Python runtime for long-running AI agent jobs. Workers record model calls
and tool actions in Postgres. If a worker stops, another can take over when
the lease expires and continue from the step log.

## What happens when a worker dies mid-request?

Gitea has created the issue, but the worker stops before saving the
result. Repeating the request would open a duplicate issue, so the next
worker checks Gitea first:

| The first worker stopped | The next worker |
|---|---|
| Before sending the request | Finds no issue and opens one |
| After Gitea created the issue | Finds the issue and records the result |

If a tool cannot tell whether the request went through, the job waits
for a person.

In tests that stop workers mid-job, no duplicate issue appeared: [206 jobs](docs/results/durability.md#an-unsafe-tool-call-does-not-run-twice-without-approval) on
the fake provider, [137](docs/results/kill-runs.md#runs) on the Claude API, and the [Gitea demo](docs/lab-demo.md) (`make lab`).
With the safeguard removed, [5 of 5](docs/results/kill-runs.md#with-the-intent-write-switched-off) interrupted jobs opened a duplicate issue.

![Worker A records a step and stops. After its lease expires, worker B claims the job and resumes from the step log.](docs/diagrams/worker-handoff.svg)

## Quickstart

Requires [uv](https://docs.astral.sh/uv/), Docker with Compose, make, and
Linux with GNU `stat` for the Docker socket group. The quickstart uses a local fake provider.

```sh
git clone https://github.com/sindredg/agent-runtime.git
cd agent-runtime
make up
uv run runtime submit examples/hello.json --follow
```

`make up` builds the images and starts Postgres, the API, one worker, the
fake provider, a fake issue tracker and a fake notification receiver. The
job asks the agent to read one file. The output is the job id, one line per
step, and the outcome:

```text
01a1e686-e31e-73d2-af47-e26d4b14a322
   1  model_request   model=hello messages=1
   2  model_response  stop_reason=tool_use tokens=460+44 I will read hello.txt from the workspace.
   3  tool_intent     read_file {"path": "hello.txt"}
   4  tool_result     ok Hello from the workspace.
   5  model_request   model=hello messages=3
   6  model_response  stop_reason=end_turn tokens=553+22 The file hello.txt holds a short greeting. The job is done.
succeeded  tokens_used=1079
```

Next: [the other examples, job files and the CLI](docs/usage.md). `make
clean` stops the stack and deletes its database.

## On the Claude API

- **Long job**, 2026-11-29, at `e2e5e97`: on `claude-sonnet-5-5` the control passed
  through 15 summaries and 3 takeovers. Its copy whose first summary lost the notices
  failed, as it must. On `claude-haiku-5-5`, 2026-11-28, the control missed 2 of 12 violations ([results](docs/results/long-job-real-model.md)).
- **Kill test**, 2026-11-30, at `cc20e88`, on `claude-sonnet-5-5`: 5 of 5 jobs stopped after the tool ran were taken over, with one issue each ([run](docs/results/kill-runs.md#the-after_tool_ran-test-on-sonnet)).
- **Contract test**, 2026-11-30, at `cc20e88`: the fake provider compared with `claude-sonnet-5-5`, 9 of 9 ([runs](docs/contract-test.md#runs)).
- **Eight single jobs**, 2026-11-17, at `a27b0f8`, on `claude-haiku-5-5`: tools, approval, budgets, one takeover ([runs](docs/results/api.md)).

The kill test prints one line per job. Four lines of [run 44623481715](https://github.com/sindredg/agent-runtime/actions/runs/44623481715)
on `claude-fable-5-2`, as the log has them, lines cut:

```text
2026-11-19T21:56:15.1224560Z Claude API, model claude-fable-5-2, 3 workers, lease 6 s, seed 20261119. Records: /home/runner/work/agent-runtime/agent-runtime/.kills/2026-11-19T215549Z
2026-11-19T21:56:15.1225569Z   0 ok   01a1f5cf-1751-7fe9-89ce-9305ba4f7d58 succeeded  takeovers=0 claims=1 tokens=4276 7.7s approvals=0 responses at epochs [1, 1, 1] thinking at [1] waited or parked at [] issues: toolu_017qHmymmjGyGfRbC6BnbsGH=[1] not interrupted
2026-11-19T22:01:01.7203391Z   3 ok   01a1f5d0-1a52-7a06-9aba-e95937423add succeeded  takeovers=1 claims=2 tokens=4339 12.6s approvals=0 responses at epochs [1, 2, 2] thinking at [2] waited or parked at [] issues: toolu_018pDhmgxaxbJ4B2VaXjmwr8=[7] kill at 1.44s
2026-11-19T22:03:37.1675962Z   1 ok   01a1f5d5-4cb8-78b3-beeb-077a66ecdd63 succeeded  takeovers=1 claims=2 tokens=4168 11.8s approvals=0 responses at epochs [1, 1, 2] thinking at [1] waited or parked at [] issues: toolu_01JYnLkdYL6eBnpM57CPYzF7=[30] failpoint after_tool_ran fired=1
```

`takeovers=1 claims=2`: the job was claimed again after its worker stopped.
`responses at epochs`: the claim each model answer came under. `issues`: the
issues of each tool call, one each.

## Results

Status and evidence are from one run at `e2e5e97` of the suites named on
[Results](docs/results/README.md#the-run), on one machine, against the fake
provider; the notification row adds CI and manual runs. That code has changed
since. CI runs the suites on each pull request that changes more than `docs/`
and on each push to `main`, with 20 kills.

The three `claude_code` rows, and the `claude_code` part of the budget row, are
from `main` at `d024d0f`: CI run [50089080183](https://github.com/sindredg/agent-runtime/actions/runs/50089080183)
on GitHub-hosted runners, and passing and switched-off runs on a local host.
The lost database or lease row is from runs of [PR 552](https://github.com/sindredg/agent-runtime/pull/552) on a local host; the last ran the merged worker code.

Each tested guarantee has a test with a pass line fixed before the run, and a run with the mechanism switched off that the test catches.
A check that no switched-off run reached is named with its result. Main limits: one host with one Postgres, and an API with no authentication ([Known limits](docs/limits.md)).

| Guarantee | Status | Evidence | Real model |
|---|---|---|---|
| A job survives a worker stopping | Tested | [200 of 200 jobs, 169 kills](docs/results/durability.md#a-job-survives-a-worker-stopping) | [Kill runs](docs/results/kill-runs.md#runs) on three models, one test on a fourth: every killed job was taken over and succeeded |
| An unsafe tool call does not run twice without approval | Tested, with [accepted exceptions](docs/limits.md#tool-calls) | [No operation id with two issues, also in Gitea](docs/results/durability.md#an-unsafe-tool-call-does-not-run-twice-without-approval) | [Kill runs](docs/results/kill-runs.md#runs): no operation id with two issues. |
| A stale worker cannot corrupt a job | Tested | [No write after the takeover](docs/results/durability.md#a-stale-worker-cannot-corrupt-a-job) | None |
| A job that crashes its worker every time does not loop forever | Tested | [Failed after 5 takeovers](docs/results/durability.md#a-job-that-crashes-its-worker-does-not-loop-forever) | None |
| Every job stays inside its token budget and deadline, and can be cancelled | Tested, with [accepted exceptions](docs/limits.md#halt-and-budget) | [Budget, cancel and deadline](docs/results/controls.md#budget-deadline-and-cancel); `claude_code` jobs [end to end](docs/results/claude-code-limits.md) | Budget only, in [two single jobs](docs/results/api.md#the-runs). No deadline or cancel run. |
| A tool can reach only its job's scope, and nothing else of the host | Tested, with [accepted exceptions](docs/limits.md#sandbox-and-scope) | [23 of 23 escape tests](docs/results/sandbox.md) | None |
| A tool call that needs approval does not run before a person approved it | Tested | [134 issues for 134 approvals](docs/results/controls.md#approval-before-a-tool-call) | [One single job](docs/results/api.md#the-runs): the approved call ran, the denied one did not |
| Bad tool output does not break a job | Tested | [100 MB cut to 64 KiB, the job goes on](docs/results/controls.md#bad-tool-output) | None |
| A job that repeats one call with the same result is stopped | Tested, with [stated limits](docs/limits.md#halt-and-budget) | [Stopped at the fifth repeat, also across a takeover](docs/results/controls.md#a-job-that-repeats-itself) | None |
| A provider's rate limit (429) slows a job, it does not fail it | Tested for one job. No limit shared by workers. | [One job waits out 60 s of 429s](docs/results/controls.md#a-busy-provider-slows-a-job) | None |
| The step log cannot be changed without detection | Tested, with [stated limits](docs/step-log-chain.md#what-it-does-not-catch) | [Changes refused or found; 484 jobs verified](docs/results/durability.md#the-step-log-cannot-be-changed-without-detection) | None |
| A job goes on past its context window, and a takeover sends the same requests | Tested on the fake provider | [Three summaries; the same requests after 12 kills](docs/results/long-job.md) | [`claude-sonnet-5-5`](docs/results/long-job-real-model.md): the control passed and its edited copy failed as it must. `claude-haiku-5-5` did not pass. |
| A job that waits for a person tells the operator, at least once | Tested. In the kill run the receiver holds each POST 1.5 s. | [Every question arrived, in three runs of 20 jobs](docs/results/notify.md) | None |
| A `claude_code` job's push and pull request do not run twice | Tested on the fake forge, with [stated limits](docs/forge-tools.md#limits) | [One create request per call at each failpoint, 3 runs each](docs/results/forge-tools.md) | None |
| A `claude_code` job survives a worker stopping | Tested on the fake provider | [30 of 30 builds, killed at random times and at five failpoints](docs/results/claude-code-kills.md#a-job-survives-a-worker-stopping) | None |
| A stale `claude_code` container cannot act after a takeover | Tested on the fake provider | [Every stale call refused, in 3 runs](docs/results/claude-code-kills.md#a-stale-container-cannot-act-after-a-takeover) | None |
| A worker that loses its database or lease starts nothing new after 5 s and ends its work within 60 s | Tested on the fake provider | [16 of 18 runs, then 3 of 3 of the case that failed and 6 of 6 after a fix; work the worker ended took 26 to 54 s](docs/results/database-cut.md) | None |
| Throughput scales with workers | Not measured | | None |

## Documentation

| Page | Covers |
|---|---|
| [Running jobs](docs/usage.md) | The examples, job files, the CLI |
| [Architecture](docs/architecture.md) | Components, how a job runs, and a map of the other pages |
| [Results](docs/results/README.md) | The evidence behind each guarantee |
| [Known limits](docs/limits.md) | What is accepted and what is not built |
| [OWASP APTS](docs/apts.md) | The security standard's requirements for the runtime's layer: status and gaps |
| [Decision records](docs/adr/README.md) | Why it is built this way |

## Development

uv installs the pinned Python and tools into `.venv`.

| Command | What it does |
|---|---|
| `make up` | Build the images, start every service, wait until all are healthy |
| `make up-claude` | The same stack with the worker on the Claude API. Every job costs money. |
| `make logs` | Follow the service logs |
| `make down` | Stop the services, keep the database volume |
| `make clean` | Stop the services, delete the database volume and the lab's Gitea data |
| `make backup` | Back up the database to `backups/` ([Backup and restore](docs/backup.md)) |
| `make restore BACKUP=<file>` | Restore a backup into an empty database |
| `make test` | Unit tests |

The other suites and their `make` targets, the failure switches and the lint
commands are in [Testing](docs/testing.md). Ports and environment variables
are in [Settings](docs/settings.md). Keep the API's port on localhost ([Known limits](docs/limits.md#api)).

## License

Apache License 2.0. See [LICENSE](LICENSE).
