# claude_code jobs

A `claude_code` job runs a coding agent in one container per claim. The
worker removes the container at every end, so a stop takes seconds and the
next claim resumes the session
([ADR 0042](adr/0042-run-a-claude-code-job-in-one-container-per-claim.md)).

![A claim removes older containers, writes the prompt, appends container_started, then creates, attaches and starts one container. The worker removes it by name at the end, a stop, a cancel, the deadline or a lost lease.](diagrams/claude-code-container.svg)

The code is `worker/claude_code.py`.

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
4. Append `container_started`.
5. Create the container, attach to it, then start it. Attached first, no
   output is lost.
6. Read stdout to the end, wait for the exit status, and inspect the
   container for an out-of-memory kill.
7. Remove the container, then append `container_ended`.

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

## Writes into the workspace

The coding agent runs as the worker's uid. Between two claims it can leave a
link, a FIFO or a locked directory at any name the worker uses. What follows
holds while the worker holds the job.

- The workspace is opened without following a link, and given back to its
  owner (mode 0700).
- `.runtime` is opened the same way. If it is gone, not a directory, a link
  or locked, what is there is cleared and the directory made again. Any
  other error fails the job.
- `prompt` is cleared and created new (mode 0600), never opened as it is. A
  FIFO there cannot hold the worker.
- Clearing unlinks a link or a file. A directory is renamed to
  `.<name>.<random>.old` beside it, never walked, and goes with the workspace.
- The look for the session file follows no link. A link, or anything but a
  regular file, counts as absent.

## How it ends

| End | After the removal | The job |
|---|---|---|
| Finished | `container_ended` (`finished`) | Succeeded or failed: see below |
| Stop | `container_ended` (`stopped`) | Back to `queued`. The next claim is not a takeover. |
| Cancel or deadline | `container_ended` (`cancelled` or `deadline`) | Cancelled, or failed |
| Docker refuses a call (4xx) | `container_ended` (`docker`) | Failed with Docker's status. Its message goes to the log only. |
| Lost lease | No step | Held by the next worker |
| Docker fails otherwise | No step | Dropped: see below |

- A stop does not wait for the coding agent.
- A removal that fails is logged, and the outcome is written anyway. The
  workspace is then removed beside a container that may still run.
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
- No container sweep and no workspace watcher run for this kind yet. The
  workspace limits in Settings are read and not applied.
- A container whose worker died runs until the next claim removes it. With
  no next claim, such as after a cancel, it runs until its `timeout`, which
  the coding agent can stop.
- A paused worker can start a container after the next claim's removal:
  see [ADR 0042](adr/0042-run-a-claude-code-job-in-one-container-per-claim.md#consequences).
- Not yet run with the real coding agent: the prompt on stdin, the session
  path for `/workspace` with `HOME` under it, and the init process. A wrong
  session path fails loudly: the agent refuses a reused `--session-id`.
