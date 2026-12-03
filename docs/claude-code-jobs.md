# claude_code jobs

A `claude_code` job runs a coding agent in one container per claim. The
worker removes the container at every end, so a stop takes seconds and the
next claim resumes the session
([ADR 0042](adr/0042-run-a-claude-code-job-in-one-container-per-claim.md)).
A sweep removes what no claim does
([ADR 0043](adr/0043-sweep-a-claude-code-jobs-containers-by-the-database-and-watch-its-workspace.md)).

![A claim removes older containers, writes the prompt, appends container_started, then creates, attaches and starts one container. The worker removes it by name at the end, a stop, a cancel, the deadline, a lost lease or a workspace over its limits.](diagrams/claude-code-container.svg)

The code is `worker/claude_code.py`. The workspace, its limits and the
worker's writes into it: [a claude_code job's workspace](claude-code-workspace.md).

## A worker that runs them

- `WORKER_KINDS` names `claude_code`, and `CLAUDE_CODE_IMAGE` and the sandbox
  are set. The variables are in [Settings](settings.md#worker-claude_code-jobs).
- The sandbox user's uid is the worker's own: both write the workspace.
- `STOP_GRACE_SECONDS` leaves 25 s for a stop: 20 s for the container and
  5 s for the steps. The sandbox already needs more.
- Each check refuses the worker's start.

## One claim

1. Make the workspace from the spec's files, at the first claim.
2. Remove the job's containers of a lower epoch, in any state.
3. Look for the session file, then write the prompt file.
4. Measure the workspace. Over a limit, the job fails here.
5. Append `container_started`.
6. Create the container, attach to it, then start it. Attached first, no
   output is lost.
7. Read stdout to the end, wait for the exit status, and inspect the
   container for an out-of-memory kill. The workspace is measured meanwhile.
8. Remove the container, then append `container_ended`.

- The lease, a stop and a halt are checked between the steps.
- A spec with `scope`, `system`, `needs_approval`, a `model` that starts with
  `-`, or a file under `.home` or `.runtime` fails before step 1. The API
  refuses such a spec too.
- The fields of both steps are in [Jobs and steps](data-model.md#step-kinds).

## The session

| Session file | Flag | Prompt |
|---|---|---|
| Absent | `--session-id <id>` | The job's prompt |
| Present | `--resume <id>` | "The session was interrupted. Continue the task." |

- The id is the one in the last `container_started`, or a new UUID.
- The file is `.home/.claude/projects/-workspace/<id>.jsonl` in the
  workspace. `HOME` is `/workspace/.home`.
- The flag never comes from the agent's error text. A kill before the
  session file is written sends the task again.

## The command

```sh
timeout --signal=KILL -- <seconds> /bin/sh -c 'exec "$@" < /workspace/.runtime/prompt' \
  sh claude -p --output-format stream-json --verbose --model <model> --session-id <id>
```

- `<seconds>` is the time to the deadline plus 2, rounded up. With no time
  left no container is made, and the job fails at its deadline.
- The prompt goes in on stdin: a prompt that starts with `-` is not a flag.
- `<model>` is the spec's `model`, else `DEFAULT_MODEL`.
- The container has no network, an init process, and this kind's limits.

## Cleanup

![Four removers take a claude_code job's container away: its own worker, the next claim, a claim that ends the job, and the sweep on workers of the kind. The workspace goes only once the containers are gone. Until then the timeout in the container ends the agent at the deadline.](diagrams/claude-code-cleanup.svg)

| Who | Removes | When |
|---|---|---|
| The claim's worker | Its own container | At every end below |
| The next claim | The job's containers of a lower epoch | Before its own starts |
| A claim that ends a job | Every container of the job, then its workspace | Beside the job it claimed. A cancel, a deadline or the takeover limit ends a job there. |
| The sweep, on workers of the kind | Containers of final jobs and of lower epochs, then workspaces | Every `SWEEP_INTERVAL_SECONDS` |

- A workspace is removed only once its job's containers are gone. A failed
  removal, or a container the sweep leaves, keeps it for a later sweep.
- The sweep leaves the live claim's container, and every container of a job
  the database does not know: another stack's, on a shared daemon.
- A failed container list skips that pass of the workspace sweep.
- A worker without the kind sees no containers. Its sweep keeps the
  workspace of every `claude_code` job.
- A second removal of one container gets Docker's 409. It then waits until
  the container is gone, up to 10 s.

## How it ends

| End | After the removal | The job |
|---|---|---|
| Finished | `container_ended` (`finished`) | Succeeded or failed: see below |
| Stop | `container_ended` (`stopped`) | Back to `queued`. The next claim is not a takeover. |
| Cancel or deadline | `container_ended` (`cancelled` or `deadline`) | Cancelled, or failed |
| Docker refuses a call (4xx) | `container_ended` (`docker`) | Failed with Docker's status. Its message goes to the log only. |
| Workspace over a limit, or not measurable in time | `container_ended` (`workspace`) | Failed with the reason |
| Lost lease | No step | Held by the next worker |
| Docker fails otherwise | No step | Dropped: see below |

- A stop does not wait for the coding agent.
- A removal that fails is logged, and the outcome is written anyway. The
  workspace then stays for the sweep, which removes the container first.
- A cancel or the deadline at the same moment as a workspace end fails the
  job with the workspace's reason.
- The workspace's removal after a final status walks it by path. A link
  swapped in during that walk is followed:
  [Known limits](limits.md#sandbox-and-scope).

## The outcome

The job succeeds only when the container exits 0 and its last `result` line
has `is_error` set to `false`. Otherwise it fails with the first that holds:

1. The result's text, when `is_error` is `true`.
2. "the coding agent's container ran out of memory".
3. "the coding agent ended without a result (exit status N)", with the lines
   over 1 MiB.
4. "the coding agent's result does not say is_error is false", after exit 0.
5. "the coding agent ended with exit status N", with the last 4 KiB of stderr.

Docker can miss an out-of-memory kill. It then reads as item 3 with exit
status 137, or as item 1 or 5 if a result line came first. In one probe run,
Docker 29.4.2 on a CI runner (cgroup v2, systemd driver) missed 29 of 300
kills. The cause is not known: [issue 384](https://github.com/sindredg/agent-runtime/issues/384).

stdout is read in lines. A line over 1 MiB is skipped and counted. A text
goes into a step cut to 1000 characters.

## A Docker daemon that fails

Docker unreachable, a timeout or a 5xx drops the job: no `container_ended`
and no outcome is written, and the lease runs out. The next claim is a
takeover, and the sixth takeover fails the job with the
[takeover limit](durability.md#takeover-limit). Older containers that cannot
be removed drop the job the same way.

## Limits

- Every worker of the kind must use one Docker daemon. A removal reaches only
  the local daemon.
- A container whose worker died runs until the next claim removes it, or
  the sweep once the job is final. With no worker of the kind running, it
  runs until its `timeout`, which the coding agent can stop.
- A queued job's container, after a stop whose removal failed, waits for
  the next claim or its `timeout`.
- A worker without the kind sees no containers. After a database reset with
  the volume kept, its sweep can remove a workspace beside a running container.
- The workspace can pass a limit by what is written in one interval plus one
  walk: [its size](claude-code-workspace.md#its-size).
- A paused worker can start a container after the next claim's removal:
  see [ADR 0042](adr/0042-run-a-claude-code-job-in-one-container-per-claim.md#consequences).
- Not yet run with the real coding agent: the prompt on stdin, the session
  path for `/workspace` with `HOME` under it, and the init process. A wrong
  session path fails loudly: the agent refuses a reused `--session-id`.
