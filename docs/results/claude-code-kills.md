# Results: `claude_code` jobs through killed and paused workers

The evidence that a `claude_code` job survives its worker stopping, and that
a stale container's model and runtime tool calls are refused once another worker
took the job over. How the job, its session and its cleanup work is in [`claude_code` jobs](../claude-code/claude-code-jobs.md).

## The runs

| | |
|---|---|
| Commit | `d024d0f`, `main`'s CI run [50089080183](https://github.com/sindredg/agent-runtime/actions/runs/50089080183), 2026-12-17 |
| Runs | `make claude-code-kills` (`tests/claude_code_kills`), the CI job "Kill runs of claude_code jobs (fake provider)" |
| Workers | 2, started by the test, on the real image of the coding agent. Lease 15 s, renewed every 5 s. |
| Provider and forge | The fake provider and the fake forge |
| Where | A GitHub-hosted runner, `ubuntu-26.04`, x86-64 |
| Counts and seed | `CLAUDE_CODE_KILLS_RUNS` (20), `_POINT_RUNS` (2), `_STALE_RUNS` (3) and `_SEED`. Seed 1243056414, 33 tests in 21 minutes. |

Each build or run prints one JSON line with its job, its outcome and the
problems found. Builds run one at a time; the fake's log is cleared before each.

## A job survives a worker stopping

A scripted build writes an app in two steps, pushes it, opens a pull
request (each call sent twice), then lists every workspace file outside `.home`
and `.runtime` with its SHA-256. Each step waits 1.5 s. Three uninterrupted builds
first measure the span from the claim to the end, which must be at least 5 s.

| Stop | Builds | Passed |
|---|---|---|
| `docker kill` of the worker that holds the job, at a seeded random time in the first 80% of the shortest span | 20 | 20 |
| `FAILPOINT` at `after_claim`, `after_model_request`, `after_tool_intent`, `after_tool_ran`, `after_tool_result` | 2 each | 10 |

The pass line, for each build:

1. The job ends `succeeded`.
2. `takeovers` is at least 1: the kill landed before the end.
3. The turn 6 listing (each path and its SHA-256) equals the scripted one.
   A kill after this listing leaves a gap. A takeover can reuse the recorded
   listing, so the check misses any later changes to the workspace.
4. Every `container_started` carries the session id of the first start.
5. The turns the fake served for the job, in arrival order, never go back.

Checks 4 and 5 catch a build that starts a new session: it would write the
same files again and pass check 3.

## A stale container's calls are refused after a takeover

![The test pauses worker A for 45 s. Worker B takes the job over; container A stays. Container A's model call and push wait in worker A, which answers both 401 once unpaused. Container B's same calls get 200.](../diagrams/claude-code-stale.svg)

3 runs, 3 passed: every stale call got 401, every control call 200.

`KEEP_OLDER_CONTAINERS=1` keeps container A running after the takeover
([Failure switches](../testing/failure-switches.md)). The worker that holds the job is
paused while its container is in the stale step, for three leases, then
unpaused while the job still runs.

The stale step sends a model call and a push at once, with its container's
own token. Each caller writes its status and times to a file named by its
container. The live container waits for those files, sends the same two
calls as a control, and prints every file.

The pass line, for each run:

1. The lease epoch rose, and a `container_started` exists at the new epoch.
2. The stale container sent a model call and a runtime tool call after the
   takeover, and each got 401. The live claim's calls of the same shape got 200.
3. Neither fake logged a request from the paused worker's addresses after the pause.
4. The job ends `succeeded` with the scripted listing.

The paused worker's refusal lines are printed beside the result as a second
source. A call with a token the worker no longer knows gets 401 with no line.

## Switched off

Each mechanism removed, the worker's image built from the changed code, and
the named tests run once. Each must fail.

| Removed | Run at | Must fail on |
|---|---|---|
| Resume: each start takes a new session id | `after_tool_result` | Checks 4 and 5 of the first table |
| The proxy's and the tool route's lease checks and refusal of a failed fenced write, and the renewal's epoch condition | Two stale runs | Check 2 or 3 of the second |

Results at `d024d0f`, seed 20261215, on a local Docker host (Linux aarch64
under WSL2, 8 CPUs, Docker 29.1.3). Each run passed again once restored.

The resume run failed on checks 4 and 5 (turns served `0, 1, 2, 0, 1, ...`).
An earlier run, with the host loaded by another process, lost its lease before
the failpoint and failed on check 4 only. Its cause is not established ([issue 523](https://github.com/sindredg/agent-runtime/issues/523)).

Both stale runs failed on checks 2 and 3: the stale calls got 200, the fake
provider got 5 requests and the fake forge 1 from the paused worker.

A stale call meets four refusals in turn: the claim's lease in the proxy,
`lease.check()`, the store's epoch fence, and the step log's key `(job_id, seq)`.
At `d024d0f` the old worker's first renewal after the takeover was refused too,
which ended its claim.

Since [ADR 0057](../adr/0057-end-work-in-flight-at-the-lease-deadline.md) the old worker sends no
renewal past its own lease deadline, and its claim ends there. The stale runs with
the mechanism removed were recorded before that and were not repeated.

With the lease checks, the write's refusal or the renewal's condition removed
alone, no stale call reached a fake, in one run each at `2828dba` on the branch
of [PR 488](https://github.com/sindredg/agent-runtime/pull/488), on the same host, not repeated at `d024d0f`.
With the lease checks removed, the stale tool call got 503, not 401, and check 2 failed.

The switched-off run removes all three.

## Limits

- The fake forge records create requests only. A read from a stale
  container would change nothing on the forge, and is not recorded.
- The check requires each stale call to be sent after the takeover, not that the
  worker was still paused. In these runs they were sent 28 to 29 s into the 45 s pause.
- A stale container can still write the shared workspace until it is removed.
- The killed builds' pushes and pull requests are not checked for a repeat
  here. That evidence is in [Push and pull request](forge-tools.md).
- A worker stopped after the run ended, but before `container_ended` is written,
  leaves no recorded success: the next claim runs the session again
  ([issue 503](https://github.com/sindredg/agent-runtime/issues/503)). No kill of these runs landed there.
- The kill times come from the shortest of three measured builds. A build
  much slower or faster than those moves where in the build the kill lands.
