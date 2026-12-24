# Results

Each tested guarantee has a test with a pass line fixed before the run. Most also have
a run with the mechanism switched off, to show that the test can fail. Those without one
include the checks the [sandbox page](sandbox.md) lists.

The table with one line per guarantee is in the [README](../../README.md#results). The evidence is on ten pages:

- [Durability](durability.md): lost workers, unsafe calls, the step log.
- [Scope and sandbox](sandbox.md): what a tool can reach.
- [Budget, approval, backoff, tool output, the repeat stop](controls.md): what a job may do.
- [Switched-off runs](switched-off.md): each mechanism removed, and the result.
- [A parked job tells the operator](notify.md): the question to `NOTIFY_URL`.
- [A job longer than its context window](long-job.md): summaries and takeovers.
- [A push and a pull request run once](forge-tools.md): a `claude_code` job's forge tools.
- [`claude_code` jobs through killed and paused workers](claude-code-kills.md): kills, failpoints, a stale container.
- [A `claude_code` job's budget, deadline and cancel](claude-code-limits.md): the model proxy and the container end to end.
- [A worker that loses its database or its lease](database-cut.md): Postgres paused or stopped, a worker paused past its lease.

Jobs on a real model. The README's first results table sums up the main ones. Its detailed table links such evidence
by mechanism in the Real model column:
[Apps delivered by Claude Code](app-delivery.md), [The same jobs without the runtime](without-the-runtime.md),
[Runs against the Claude API](api.md), [Kill run results](kill-runs.md) and [Long jobs on a real model](long-job-real-model.md).

## The run

Most rows of the README's table are from one run of the suites below at
`e2e5e97`, on one machine with no other test run, in this order:

![The full run in six steps: a clean stack with pre-commit, unit and integration tests; the escape tests, then their two switches; the chaos tests with CHAOS_RUNS=200, then runtime verify; the lab; the long job; and the four switches that had no list entry.](../diagrams/full-run-order.svg)

[Full-size diagram](../diagrams/full-run-order.svg)

| | |
|---|---|
| Commit | `e2e5e97`, 2026-11-29, 09:25 to 11:08 UTC. The clock was steady for 120 s before the start. |
| Runs and seed | 200 random kill times for the lost-worker test and 200 for the approval test, seed `20261113`; seed `293` for the long suite's kills. Every other test: 1 run. |
| Workers | 3 in the chaos stack, 2 in the lab and the long stack, 1 in the normal stack |
| Provider | The fake provider. The issue tracker is a fake, except Gitea in the lab. |
| Where | Docker Compose on one machine: Linux aarch64 under WSL2, 8 CPUs, Docker 29.1.3, read after the run |

| Chaos tests | Lease | Scenario |
|---|---|---|
| Random kills, a gated job nobody answers, a kill during a sandboxed call | 2 s, renewed every 0.5 s | `ci-triage-slow`: each answer 0.5 s late. `sandbox-kill`. |
| Failpoints, crash loop | 6 s, renewed every 2 s | `ci-triage-slow`, `crash-loop` |
| Random kills and failpoints with two calls in one answer, added after this run | 2 s; 6 s for the failpoints | `ci-triage-two-calls`: `read_file` and `create_issue` in one answer, 0.5 s late |
| Pause, stop | The default 30 s, renewed every 10 s | `ci-triage-stall`: two answers 10 s late |

How the random-kill chaos test works, and the stack's switches: [Failure switches](../testing/failure-switches.md).

## Random kills at `1235b1d`

`CHAOS_RUNS=200 make chaos` on 2026-12-23: one run, 24 passed, on the same machine with 3 workers and the fake provider.

| Random kills | Seed | Succeeded | Kills sent | Takeovers |
|---|---|---|---|---|
| One call in an answer | `20261113` | 200 of 200 | 181 | 119 |
| Two calls in an answer | `20261218` | 200 of 200 | 166 | 101 |
| A call that needs approval | `20261113` | 200 of 200 | 260 | 140 |

Five renewals of the 2 s lease timed out without a planned cause. Other programs used the machine during the run.

## The suites

| Suite | Command | Result |
|---|---|---|
| Lint, format, types, docs limits | `uv run --frozen pre-commit run --all-files` | Passed |
| Unit | `make test` | 2893 passed |
| Integration | `make integration` | 812 passed |
| Escape | `make escape` | 23 passed |
| Chaos | `CHAOS_RUNS=200 make chaos` | 19 passed in 36 min |
| Step log | `uv run runtime verify --all`, after the chaos run | 484 jobs, 0 mismatches |
| Lab | `make lab` | 5 passed |
| Long job | `make long` | 8 passed in 30 min ([detail](long-job.md)) |

The code these rows measured has changed since. CI runs their suites on each
pull request that changes more than `docs/` and on each push to `main`, with
20 kills, not 200. CI does not run `runtime verify --all` after its chaos run.

## The `claude_code` rows

| Page | Runs at `d024d0f` | Where |
|---|---|---|
| [Kills and a stale container](claude-code-kills.md) | CI run [50089080183](https://github.com/sindredg/agent-runtime/actions/runs/50089080183): seed 1243056414, 33 tests | A GitHub-hosted runner, `ubuntu-26.04`, x86-64 |
| [Push and pull request](forge-tools.md) | 3 local runs of its 7 tests, and the same CI run | The local host, and the runner |
| [Budget, deadline and cancel](claude-code-limits.md) | The same CI run: 21 tests | The runner |
| The switched-off runs of the three | Each removal once unless its page says more, then restored. Older runs are named on the pages | Local host: Linux aarch64 under WSL2, 8 CPUs, Docker 29.1.3 |

The code these rows measured has changed since. CI repeats the suites on `main`: run
[50906474591](https://github.com/sindredg/agent-runtime/actions/runs/50906474591) at `35630c0` passed 20 random kills (seed 1026241451),
10 failpoint builds, 3 stale runs, 21 limits tests and 7 forge tests.

The switched-off runs were not repeated, and the [switched-off list](switched-off.md)
has no entry for them.

## Runs with a mechanism switched off

The runner edits the source, builds a stack if needed, runs the tests and restores the source.
At `f712da4`, both random-kill checks used 20 runs each.
[Switched-off runs](switched-off.md) lists outcomes by revision.

The outcomes on the guarantee pages are from 30 switches at `1f57ee4`, unless
a line names another commit. Their output is kept on the machine that ran
them, not in the repository.

The table has runs at other commits. For later ones see [Switched-off runs](switched-off.md),
[Database cut](database-cut.md#switched-off) and the three `claude_code` pages above.

| Commit | What ran | Page |
|---|---|---|
| `185c89b`, `81750b6` | Two switches on branch commits, now entries `deny-list-without-networks` and `list-dir-cuts-off`. | [Sandbox](sandbox.md), [Controls](controls.md) |
| `49b9c6e` | Intent write off, fake provider and Claude API. Entries `intent-write-off-kills` and `intent-write-off-kills-claude`. | [Kill runs](kill-runs.md#with-the-intent-write-switched-off) |
| `11b6792` | Seven switched-off runs. The pages name their entries. | [Durability](durability.md), [Controls](controls.md) |
| `5a5bfa6` | Stored signature changed, Claude API: 5 of 5 jobs refused. Entry `thinking-signature-changed`. | [Kill runs](kill-runs.md#with-the-stored-signature-changed) |
| `30108d4` | Entries `notify-loop-off` and `notify-row-off` | [Notification](notify.md#with-the-mechanism-off) |

## What these results do not show

- Nothing in the run at `e2e5e97` reached a real model provider: the [contract test](../testing/contract-test.md) and the
  real-model pages above did. The one real issue tracker is Gitea in a container, in the lab.
- 12 lease renewals timed out in 11 s of the chaos run's receiver-down test,
  which had 10 takeovers ([issue 554](https://github.com/sindredg/agent-runtime/issues/554)).
- Of the 53 renewals that timed out up to `e656fd8`, 26 came at a kill, 18 near another
  worker's stop and 4 outside a test; 5 are not explained ([issue 542](https://github.com/sindredg/agent-runtime/issues/542)).
  One more, at `4ed43c0`, has no cause named.
- The run at `e2e5e97` ran on one host with one clock. A lost network to the
  database is covered by an integration test that cuts its sessions, not by a chaos run.

## Runs that do not count

- `3b38cdf`, first start: the clock check found a 100 ms step and no test ran.
  The second start passed.
- `e993b32`: every suite passed, but entry `refusal-triggers-off` named a test
  id that no longer existed and ran no test ([issue 216](https://github.com/sindredg/agent-runtime/issues/216)).
- `8c22e4e`: a takeover waited up to 39 ms less than its bound ([issue 49](https://github.com/sindredg/agent-runtime/issues/49)).
  The approval kill test was void: the wall clock moved back 1.2 s.
- `97e56d3`: a unit test that relied on a 0.2 s window failed under load from
  another process ([issue 57](https://github.com/sindredg/agent-runtime/issues/57)).
- `a97318a`: the crash-loop test counted a lost lease as a crash ([issue 59](https://github.com/sindredg/agent-runtime/issues/59)).
  Another process loaded the machine during integration.
- `e656fd8`, twice, stopped from outside before the end, with no test failed;
  `665bf6a`, aborted when the machine was suspended for about eight hours.
- A pause test run had two takeovers: the wall clock moved forward 36.6 s.
- The first trial of the kill test compared each job with another scenario's
  reference job, and failed 6 of 6. The test was corrected.

The chaos tests fail a test during which the wall clock and the monotonic
clock drift apart by more than a second. A clock set forward is a [known limit](../limits.md#durability).
