# 0043: Sweep a claude_code job's containers by the database, and watch its workspace

Status: accepted, 2026-12-03. Closes two gaps of
[0042](0042-run-a-claude-code-job-in-one-container-per-claim.md#consequences):
a container no claim removes, and a workspace no watcher measures. The
watcher is [0014](0014-limit-a-jobs-workspace-with-a-watcher.md)'s, with this kind's limits.

![Four removers take a claude_code job's container away: its own worker, the next claim, a claim that ends the job, and the sweep on workers of the kind. The workspace goes only once the containers are gone. Until then the timeout in the container ends the agent at the deadline.](../diagrams/claude-code-cleanup.svg)

## Context

A `claude_code` container outlives a worker that dies, and a job that ends
without a claim: an API cancel, a deadline. Removing the workspace walks it
by path, and a coding agent that still runs can swap a link in. Each
container's labels name its job and lease epoch.

## Options

| Option | For | Against |
|---|---|---|
| Remove by the database's status and epoch. Leave unknown jobs' containers. | Never removes another stack's container | An unknown job's container stays. |
| Also remove unknown jobs' containers | Nothing stays behind | Removes another stack's on a shared daemon |
| A deployment label on each container | Unknown jobs' go too | One more setting. A wrong one removes live containers. |

## Decision

- Workers of the kind sweep containers before workspaces. A container goes
  when its job is final, or its epoch is below the job's `lease_epoch`.
- A claim that ends a job removes its containers of every epoch, then its
  workspace, beside the job it claimed.
- A workspace is removed only once its job's containers are gone. A failed
  removal, or a container the sweep leaves, keeps it.
- The worker measures the workspace before the start and every
  `CLAUDE_CODE_WORKSPACE_POLL_SECONDS`. Over a limit, or not measurable in
  time, removes the container and fails the job.

## Consequences

- A final job's container goes at the next sweep. One of an older epoch goes
  at the next claim or sweep. A queued job's, after a stop whose removal
  failed, waits for the next claim or its `timeout`.
- This stack never removes an unknown job's container.
- A worker without the kind sees no containers. It keeps the workspace of
  every `claude_code` job in the database. After a database reset with the
  volume kept, it can remove an unknown job's workspace beside its container.
- The workspace can pass a limit by what is written in one interval plus
  one walk, as in 0014.
- A paused worker can still start a container after the sweep looked for
  one, as after the next claim's removal in 0042. The next sweep removes it.
- Every worker of the kind still uses one Docker daemon.
