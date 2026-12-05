# 0045: Let a sandboxed process change only its own scheduling

Status: accepted, 2026-12-05. Extends [0008](0008-run-each-tool-call-in-its-own-container.md):
the container a tool call runs in gets a seccomp profile of its own.

![Docker's default seccomp profile, vendored and pinned, is derived in code: scheduling, priority and I/O priority calls work on the caller only, and core scheduling is refused. The command's calls on itself work; on timeout, PID 1, its group or its uid they fail.](../diagrams/scheduling-calls.svg)

## Context

A tool call's command runs as the same uid as `timeout`, the container's
PID 1. Docker's default seccomp profile lets it pin PID 1 to one CPU, make it
idle or lower its priority, and keep that CPU busy. `timeout` then fires late.
A container no worker removes runs on.

## Options

| Option | For | Against |
|---|---|---|
| Docker's default profile, with scheduling calls on the caller only | One more security option. Everything else stays as Docker's. | The profile is a copy: a newer engine's default does not reach it by itself. |
| PID 1 under another uid | No call of the command reaches PID 1. | Needs root or a setuid step in the container to switch uid. |
| A lower `pids` limit, and accept the delay | No new setting | Bounds the delay, does not end it. Real commands get fewer processes. |
| A deadline enforced from outside, by a sweep | Independent of the container | Needs a live worker. The timeout inside exists so that none is needed. |

## Decision

- `runtime/sandbox/seccomp/default.json` is moby/profiles' `seccomp/v0.3.0`
  profile, byte for byte, with its licence. It is the one Docker Engine
  29.10.1 uses. A unit test pins its sha256.
- The code removes `sched_setaffinity`, `sched_setscheduler`, `sched_setattr`,
  `sched_setparam`, `setpriority`, `ioprio_set` and `prctl` from every rule.
  It allows the `sched_*` calls with pid 0, the two priority calls for one
  process with who 0, and `prctl` for any option but `PR_SCHED_CORE`.
- The body sets the `nice` and `rtprio` limits to 0, so no process can raise
  its own priority or take a real-time policy, whatever the daemon's defaults.
- Every tool call's body sends the result as `seccomp=<json>`, beside
  `no-new-privileges`. A `claude_code` job's body is built from it and carries
  it too. A scope's guard does not: it runs a fixed program.

## Consequences

- A tool call keeps its time bound against scheduling calls. For `claude_code`
  only the profile and the limits are new: the agent can still stop its `timeout`, as
  [0042](0042-run-a-claude-code-job-in-one-container-per-claim.md#consequences) says.
- These calls on another process fail with EPERM. So does a caller that
  names itself by pid instead of 0, as `taskset -p` on its own pid or
  `os.sched_setaffinity(os.getpid(), ...)` does.
- Left as Docker's: `prlimit64` (it can only end PID 1 early).
- In `test_sandbox.py` a command tries to pin and idle PID 1 and is refused,
  then runs 50 busy loops pinned to CPU 0, the CPU it tried to pin PID 1 to;
  PID 1 is not held there. The call still ends within 5 s of its timeout,
  with no worker to remove it and with a live worker that kills and removes it.
- A command that needs a real-time policy or a raised priority fails.
- The copy is used on any engine. Against v0.1.0, which Engine 29.1.3 uses,
  v0.3.0 allows no further call and refuses more `socket` families. Older
  profiles were not compared. A newer engine's own is not used until the copy
  is moved.
