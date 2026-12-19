# Results

Each tested guarantee has a test with a pass line fixed before the run, and
a run with the mechanism switched off to show that the test can fail.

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

Jobs on a real model, named in the README's Real model column; no status rests on them:
[Runs against the Claude API](api.md), [Kill run results](kill-runs.md) and [Long jobs on a real model](long-job-real-model.md).

## The run

Most rows of the README's table are from one run of the suites below at
`e2e5e97`, on one machine with no other test run, in this order:

```mermaid
flowchart LR
    S1[make clean, make up,<br/>pre-commit,<br/>unit, integration] --> S2[make escape,<br/>then its two switches]
    S2 --> S3[CHAOS_RUNS=200<br/>make chaos,<br/>runtime verify --all]
    S3 --> S4[make lab,<br/>make up]
    S4 --> S4b[make long]
    S4b --> S5[make up]
    S5 --> S6[four switches that<br/>had no list entry]
```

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
20 kills, not 200.

## The `claude_code` rows

| Page | Runs at `d024d0f` | Where |
|---|---|---|
| [Kills and a stale container](claude-code-kills.md) | CI run [50089080183](https://github.com/sindredg/agent-runtime/actions/runs/50089080183): seed 1243056414, 33 tests | A GitHub-hosted runner, `ubuntu-26.04`, x86-64 |
| [Push and pull request](forge-tools.md) | 3 local runs of its 7 tests, and the same CI run | The local host, and the runner |
| [Budget, deadline and cancel](claude-code-limits.md) | The same CI run: 21 tests | The runner |
| The switched-off runs of the three | Each removal once unless its page says more, then restored. Older runs are named on the pages | Local host: Linux aarch64 under WSL2, 8 CPUs, Docker 29.1.3 |

## Runs with a mechanism switched off

Each switch is a change to the source, made for one run and then restored.
At `f712da4`, all 62 fake-provider entries of `scripts/switched_off.py` ended
as listed, 183 of 183 tests ([run](https://github.com/sindredg/agent-runtime/actions/runs/46384832246)), on GitHub from 08:48 to 09:03 UTC.

The outcomes on the guarantee pages are from 30 switches at `1f57ee4`, unless
a line names another commit. Their output is kept on the machine that ran
them, not in the repository.

Each switch was built into the stack its tests use, so its worker ran the
changed code. The two chaos switches with a random-kill test ran 20 kills.

Runs at other commits:

| Commit | What ran | Page |
|---|---|---|
| `185c89b`, `81750b6` | Two switches on branch commits, now entries `deny-list-without-networks` and `list-dir-cuts-off`. | [Sandbox](sandbox.md), [Controls](controls.md) |
| `49b9c6e` | Intent write off, fake provider and Claude API. Entries `intent-write-off-kills` and `intent-write-off-kills-claude`. | [Kill runs](kill-runs.md#with-the-intent-write-switched-off) |
| `11b6792` | Seven switched-off runs. The pages name their entries. | [Durability](durability.md), [Controls](controls.md) |
| `5a5bfa6` | Stored signature changed, Claude API: 5 of 5 jobs refused. Entry `thinking-signature-changed`. | [Kill runs](kill-runs.md#with-the-stored-signature-changed) |
| `30108d4` | The notification's 5 s timing run | [Notification](notify.md#the-first-delivery-comes-within-5-s) |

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
log. See [Testing](../testing.md#records-a-test-trusts).

## What these results do not show

- Nothing in the run at `e2e5e97` reached a real model provider: the [contract test](../contract-test.md) and the
  real-model pages above did. The one real issue tracker is Gitea in a container, in the lab.
- The chaos run's worker logs hold 12 lease renewals that timed out in 11 s of
  the receiver-down test, which had 10 takeovers. Of 53 kept from earlier
  runs, 26 came at their worker's kill, 18 within 5 s of another worker's stop
  and 4 outside a test. Five in the sandboxed-call kill test are not
  explained ([issue 542](https://github.com/sindredg/agent-runtime/issues/542)).
- The run at `e2e5e97` ran on one host with one clock. A lost network to the
  database is covered by an integration test that cuts its sessions, not by a chaos run.

## Runs that do not count

- `3b38cdf`: the clock check found a 100 ms step at the start; no test ran.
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
