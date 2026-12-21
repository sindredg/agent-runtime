# claude_code jobs

A `claude_code` job runs a coding agent in one container per claim, behind a guard of its own.
The worker tries to remove both at every end, so a stop takes seconds. The next claim resumes the
session, or ends the job if the log holds its run's success ([ADR 0042](../adr/0042-run-a-claude-code-job-in-one-container-per-claim.md)).
A [sweep](#cleanup) removes what no claim does ([ADR 0043](../adr/0043-sweep-a-claude-code-jobs-containers-by-the-database-and-watch-its-workspace.md)).

![A claim removes older containers and ends there if the log holds its run's success. Else it writes the prompt, measures the workspace, checks the skills, appends container_started and starts a guard and a container. The worker removes both at the end, a stop, a halt, a lost lease or a limit.](../diagrams/claude-code-claim.svg)

The workspace, its limits, the session and the worker's writes: [a claude_code job's workspace](claude-code-workspace.md).
Results: [killed and paused workers](../results/claude-code-kills.md), [budget, deadline and cancel](../results/claude-code-limits.md).

## A worker that runs them

- `WORKER_KINDS` names `claude_code`, and `CLAUDE_CODE_IMAGE`, the sandbox,
  its guard and the [network](#the-network) are set. The variables are in
  [Settings](../guides/settings.md#worker-claude_code-jobs).
- The sandbox user's uid is the worker's own: both write the workspace.
- `STOP_GRACE_SECONDS` leaves 40 s for a stop: 30 s for the container and
  its guard, 5 s for the [model proxy](model-proxy.md), 5 s for the steps. Each check above refuses the start.

## One claim

1. Remove the job's containers of a lower epoch, in any state. When the last start's run [succeeded](#the-outcome) by the log, the job succeeds here, also when cancelled or past its deadline since the claim.
2. Make the workspace from the spec's files, at the first claim.
3. Look for the [session file](claude-code-workspace.md#the-session), then write the prompt file.
4. Measure the workspace. [Not within its limits](claude-code-workspace.md#its-size), the job fails here.
5. Check and hash the job's [skills](skills.md#the-check). One refused, the job fails here.
6. Append `container_started`.
7. Make the [guard](#the-network), then create, attach and start the container: no output is lost.
8. Read stdout to the end, wait for the exit status, and inspect the
   container for an out-of-memory kill. The workspace is measured meanwhile.
9. Remove the container, then its guard, then append `container_ended`.

- The lease, a stop and a halt are checked between the steps.
- A spec with `scope`, `system`, `needs_approval`, a `model` that starts with
  `-`, or a file under `.home` or `.runtime` fails before step 1. The API
  refuses such a spec too.
- The fields of both steps are in [Jobs and steps](../components/data-model.md#step-kinds).

## The command

```sh
/bin/sh -c <script> <seconds> /usr/bin/tini -s -- /bin/sh -c 'exec "$@" < /workspace/.runtime/prompt' \
  sh claude -p --output-format stream-json --verbose --permission-mode bypassPermissions \
  --tools Bash,Edit,Read,Write,Glob,Grep[,Skill] --strict-mcp-config --model <model> --session-id <id>
```

- `<script>` runs the rest under `timeout --signal=KILL`, with timeout's own
  stderr on `/dev/null`, as in a [tool call](../tools/sandbox.md#time-bounds).
- `<seconds>` is the time to the deadline plus 2, rounded up. With no time
  left no container is made, and the job fails at its deadline.
- The prompt goes in on stdin: a prompt that starts with `-` is not a flag.
- `<model>` is the spec's `model`, else the worker's `MODEL`. `Skill` is for a job with [skills](skills.md).
- The guard's [network](#the-network), this kind's limits, and `timeout` as PID 1. The agent cannot
  stop it with a signal, and the scheduling calls the tests try do not slow
  it: [the coding agent's image](claude-code-image.md).

## The network

The container reaches one TCP port, `MODEL_PROXY_PORT`, on the worker's address
on `MODEL_PROXY_NETWORK`, and nothing else: [ADR 0049](../adr/0049-give-a-claude-code-container-one-tcp-port-on-its-worker.md).
It joins a guard of its own, built as for a [scoped call](../tools/scope.md#the-deny-list). The worker's [model proxy](model-proxy.md) and [runtime tools](runtime-tools.md), the [forge tools](forge-tools.md) among them, listen there.

- A guard not ready within 15 s drops the job. The worker reads its address
  at its start: restart it after reattaching it to the network.
- A guard that ends before its container should cut the network: not tested ([issue 406](https://github.com/sindredg/agent-runtime/issues/406)).

## Cleanup

![Four removers take a claude_code job's container and guard away: its own worker, the next claim, a claim that ends the job, and the sweep on workers of the kind. The workspace goes only once the containers are gone. Until then the timeout in the container ends the agent at the deadline.](../diagrams/claude-code-removers.svg)

| Who | Removes | When |
|---|---|---|
| The claim's worker | Its own container and guard | At every end below |
| The next claim | The job's containers and guards of a lower epoch | Before its own starts |
| A claim that ends a job | Every container and guard of the job, then its workspace | Beside the job it claimed. A cancel, a deadline or the takeover limit ends a job there. |
| The sweep, on workers of the kind | Containers and guards of final jobs and of lower epochs, then workspaces | Every `SWEEP_INTERVAL_SECONDS` |

- A workspace is removed only once its job's containers are gone. A failed removal, or a container the sweep leaves, keeps it for a later sweep.
- A container list that fails skips that pass of the workspace sweep.
- A removal that meets another one of the same container under way waits for it, up to 10 s.
- The sweep leaves the live claim's container, and every container of a job the database does not know: another stack's, on a shared daemon.
- `KEEP_OLDER_CONTAINERS=1`, for failure tests only, stops the next claim and the sweep from removing a lower epoch's container of a job that is not final.
  The calls of its token are [refused](../results/claude-code-kills.md#a-stale-containers-calls-are-refused-after-a-takeover) once its lease is over, but it can still write the workspace: never set it on a worker that runs real jobs.
- A worker without the kind sees no containers. Its sweep keeps the workspace of every `claude_code` job.

## How it ends

| End | After the removal | The job |
|---|---|---|
| Finished | `container_ended` (`finished`) | Succeeded or failed: see below |
| Stop | `container_ended` (`stopped`) | Back to `queued`. The next claim is not a takeover. |
| Cancel or deadline | `container_ended` (`cancelled` or `deadline`) | Cancelled, or failed for the deadline. So is a [failed run past it](#the-outcome). |
| Docker refuses a call (4xx) | `container_ended` (`docker`) | Failed with Docker's status. Its message goes to the log only. |
| A model call [ends the claim](model-proxy.md#the-claims-end) | `container_ended` (`proxy`) | Failed, or dropped |
| A call refused for the [token budget](model-proxy.md#the-budget) | `container_ended` (`budget`) | Failed with the budget reason, whatever else ended the claim then |
| Workspace [not within its limits](claude-code-workspace.md#its-size) | `container_ended` (`workspace`) | Failed with the reason |
| Lost lease | No step | Held by the next worker |
| Docker fails otherwise | No step | Dropped: see below |

- A removal that fails is logged, and the outcome is written anyway. A later claim or the sweep can try again ([Cleanup](#cleanup)).
- A workspace end waits for the container's removal. A cancel or the
  deadline meanwhile ends the job that way, not with the workspace's reason.

## The outcome

The job succeeds only when the container exits 0 and its last `result` line has `is_error` set to `false`.
A failed run the worker sees end at or past the deadline fails for it, unless out of memory. Otherwise the first that holds:

1. The result's text, when `is_error` is `true`. With no text: "the coding agent ended with an error", with the result's `subtype`.
2. "the coding agent's container ran out of memory".
3. "the coding agent ended without a result (exit status N)", with the lines over 1 MiB.
4. "the coding agent's result does not say is_error is false", after exit 0.
5. "the coding agent ended with exit status N", with the last 4 KiB of stderr.

Docker can miss an out-of-memory kill. It then reads as item 3 with exit
status 137, or as item 1 or 5. Docker 29.4.2 on a CI runner (cgroup v2, systemd)
missed 29 of 300 in [run 47174874157](https://github.com/sindredg/agent-runtime/actions/runs/47174874157)
of 2026-12-03, cause unknown ([PR 385](https://github.com/sindredg/agent-runtime/pull/385)).

stdout is read in lines. A line over 1 MiB is skipped and counted. That bounds memory, not
time: a flood of short lines delays the worker's other work ([issue 512](https://github.com/sindredg/agent-runtime/issues/512)).
A text goes into a step cut to 1000 characters.

## A Docker daemon that fails

Docker unreachable, a timeout or a 5xx drops the job: no `container_ended` and no
outcome is written, and the lease runs out. The next claim is a takeover, and the sixth
takeover fails the job with the [takeover limit](../components/durability.md#takeover-limit).

Older containers that cannot be removed drop the job the same way. One cause, not tested: Docker
cannot remove a container while a paused worker holds its full output stream ([issue 401](https://github.com/sindredg/agent-runtime/issues/401)).

## Limits

- Every worker of the kind must use one Docker daemon. A removal reaches only
  the local daemon.
- A worker stopped just after a run ended can lose its result, and the next claim runs the session
  again: a success until `container_ended` is written ([issue 503](https://github.com/sindredg/agent-runtime/issues/503)),
  a failure until the job has failed ([issue 492](https://github.com/sindredg/agent-runtime/issues/492)).
- A container whose worker died runs until the next claim removes it, or
  the sweep once the job is final. With no worker of the kind running, it runs until its `timeout`:
  at least 2 s past the job's deadline, more when Docker is slow to start it ([issue 504](https://github.com/sindredg/agent-runtime/issues/504)).
- A queued job's container, after a stop whose removal failed, waits for the next claim or its `timeout`.
- After a database reset with the volume kept, the sweep of a worker without
  the kind can remove a workspace beside a running container.
- A paused worker can start a container after the next claim's removal, or after the sweep looked
  for one. That container can write the workspace until it is removed: see [ADR 0042](../adr/0042-run-a-claude-code-job-in-one-container-per-claim.md#consequences)
  and [ADR 0043](../adr/0043-sweep-a-claude-code-jobs-containers-by-the-database-and-watch-its-workspace.md#consequences).
