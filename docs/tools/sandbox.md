# Sandbox

Each `run_shell` or `list_dir` call runs in a container of its own, started
by the worker ([ADR 0008](../adr/0008-run-each-tool-call-in-its-own-container.md)).
The code is `src/runtime/sandbox/runner.py`.

## One container per call

![The worker asks Docker to start one container per sandboxed call. In it, timeout is process 1 and starts the command, which has the job's directory and no network. In a run_shell call of a job with a scope, a guard container lets it reach the scope's targets.](../diagrams/sandbox-container.svg)

[Full-size diagram](../diagrams/sandbox-container.svg)

The container is built from fixed settings. The model's input becomes only
the command's arguments, never an image, a mount or a flag.

| Setting | Value |
|---|---|
| Network | None. A `run_shell` call of a job with a [scope](scope.md) gets its targets. |
| Root file system | Read-only, with an in-memory `/tmp` of 16 MiB |
| Capabilities, system calls | No capabilities, `no-new-privileges`. A pinned copy of Docker's seccomp profile ([issue 395](https://github.com/sindredg/agent-runtime/issues/395)), scheduling and priority calls on the caller only ([ADR 0045](../adr/0045-let-a-sandboxed-process-change-only-its-own-scheduling.md)). |
| User | uid 10001, not root |
| CPU, memory, processes | 1 CPU, 256 MiB with no swap, 64 processes. `nice` and `rtprio` limits 0. |
| Mount | Only the job's directory of the workspace volume, by `volume-subpath` |
| Workspace size | 1 GiB, soft: see [below](#workspace-size) |
| Labels | The job id and the lease epoch |
| Log driver | None |

`run_shell` and `list_dir` are offered only when `SANDBOX_IMAGE` is set, as
it is in the stack. In a job with a scope, `run_shell` needs `GUARD_IMAGE` too.
`read_file` and `create_issue` run in the worker process.

## Workspace size

The job's workspace is on the disk that holds Postgres too. The worker
measures it and stops a command that makes it too big
([ADR 0014](../adr/0014-limit-a-jobs-workspace-with-a-watcher.md)).

![The worker measures the workspace before the call and again and again during it, from set-up to removal, with a wait of 1 s by default. Over the limit, or not measurable, the call gets an error result: no container starts, or Docker is asked to kill and remove it. A command writes on until killed or its time is up.](../diagrams/workspace-limit.svg)

[Full-size diagram](../diagrams/workspace-limit.svg)

- The size is the blocks the files and directories take, measured from the
  worker's mount (`src/runtime/sandbox/workspace.py`). Links are not
  followed. A sparse file counts what it uses.
- The walk stops at 100,000 files and directories, 256 levels and 3 s
  ([ADR 0017](../adr/0017-bound-the-workspace-walk-and-state-what-it-cannot-see.md)). Past the first
  the workspace is over its limit. Past 256 levels or 3 s, or at a directory the walk cannot read, it is
  not measurable, which counts the same. An entry deleted or replaced during the walk is skipped.
- The limit is soft. A command writes on for up to one interval, plus the
  time a measurement and the kill take. If Docker does not kill it, its own
  [time limit](#time-bounds) does.
- The walk does not see a file deleted while a process holds it open, or a file moved
  behind the walk. Space reserved with `fallocate` in one burst is seen once it is taken.
  None of these is bounded per call. The hard limit is
  [issue 78](https://github.com/sindredg/agent-runtime/issues/78).
- A job over its limit cannot shrink: `run_shell` does not start. It goes on
  without sandboxed tools.

## Time bounds

![The default bounds, from just before the intent: the command's container has ended by 60 s and, if the intent was written in time, the call has returned by 70. In the stack, Docker kills a worker that still runs 75 s after the stop signal. Not covered: a paused worker, a slower worker clock, Docker acting late.](../diagrams/sandbox-time-bounds.svg)

[Full-size diagram](../diagrams/sandbox-time-bounds.svg)

| Bound | With the defaults | Means |
|---|---|---|
| Measurement | 3 s | The walk of the workspace before the call. Only with a workspace limit. |
| `SANDBOX_TIMEOUT_SECONDS` | 30 s | The command's time, from the start request to the exit status. Then the container is killed. |
| Start bound | 15 s | Docker is not asked to start the command later than this after the measurement's 3 s. Counted, like `ends_within`, from before the intent is written. |
| Start request | 10 s | One Docker request's timeout |
| `ends_within` | 60 s | By then the command's container has ended, also when its worker is gone. Three cases are [not covered](tool-execution.md#tool-calls). |
| `call_within` | 70 s | By then the call has returned, if its intent was written in time. A removal still under way can go on while the worker runs. |
| Stop margin | 5 s | For the steps before and after the call, and for handing the job back |

- The command also runs under `timeout` inside the container, at the timeout
  plus 2 s. A container whose worker is gone ends by itself. A shell starts
  `timeout` with its own stderr on `/dev/null`.
- The worker refuses to start unless `call_within` plus the stop margin fits
  in `STOP_GRACE_SECONDS`, and unless it can connect to the Docker socket.
- The stack sets the worker's `stop_grace_period` to that number. A worker
  started another way needs it set there too. It does not check that.
- No bound cuts the write of the intent short. If it and the measurement take
  over 18 s together, the command does not start.
- A call that Docker holds up past its bound fails: as a command that did not
  run if the start was never asked for, otherwise as one that may have run.
- If only what follows the command was held up, the command's result is kept.

## Why the command cannot stop its own timeout

- `timeout` is the container's PID 1, with no other init. The kernel does not
  let a process stop or kill the init of its namespace.
- When `timeout` exits, every process left in the container ends.
- ptrace could stop it too. A worker with the sandbox refuses to start on a
  host where `kernel.yama.ptrace_scope` is 0 or Yama is missing.
- Nor can it pin, idle or renice `timeout`, or block it on unread output ([ADR 0047](../adr/0047-give-timeout-no-write-that-can-block-its-deadline.md)).
- Scheduling calls work only with pid 0, the two priority calls only on one process with who 0 ([ADR 0045](../adr/0045-let-a-sandboxed-process-change-only-its-own-scheduling.md)).
  So a thread call (`pthread_setaffinity_np`, `pthread_setschedparam`, `pthread_setschedprio`) fails, on its own thread too: it names a tid.
- Nothing reaps orphaned processes during a call. They count toward the 64.

## The result

The worker reads stdout and stderr from the attach stream as one stream and
keeps the first 64 KiB. The result, at most 64 KiB in all, is in this order:

1. The output. Invalid UTF-8 and NUL bytes become U+FFFD.
2. A note if the output was cut.
3. The exit status or the timeout.
4. For a scoped call, the number of packets its guard dropped, if any.

| What happened | The result |
|---|---|
| Exit status 0 | The output |
| A non-zero exit or a timeout | An error result. The job goes on. |
| A Docker failure before the start | An error result that says the command did not run |
| A Docker failure after the start | An error result that says the command may have run |

## Removal

- The worker names the container itself, and removes it by name after every call.
- That also holds when the call was cancelled: the removal runs in a task
  that a second cancel does not stop.
- A removal that is not done by the call's bound goes on without the call,
  while the worker runs.
- A worker that takes over a job with an interrupted sandboxed call removes
  the containers that earlier leases of the job left on its host. See
  [Interrupted tool calls](interrupted-calls.md).

What a removal can leave behind is in [the sandbox's limits](tool-execution.md#sandbox-and-scope).
