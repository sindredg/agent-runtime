# 0042: Run a claude_code job in one container per claim, removed by its worker

Status: accepted, 2026-12-03. For `claude_code` jobs it replaces the
container per tool call of [0008](0008-run-each-tool-call-in-its-own-container.md),
and the stop of [0006](0006-count-takeovers-apart-from-claims.md) and
[0010](0010-one-halt-path-and-a-budget-bound.md): a stop removes the container
and releases the job. Built for [0040](0040-run-claude-code-as-a-durable-job-kind.md).

![A claim removes older containers, writes the prompt, appends container_started, then creates, attaches and starts one container. The worker removes it by name at the end, a stop, a cancel, the deadline or a lost lease.](../diagrams/claude-code-container.svg)

## Context

A `claude_code` job is one coding agent session that runs for hours. The
runtime cannot wait for it at a stop, as it waits for a tool call. The
session lives in files in the workspace, so a new container can resume it.

## Options

| Option | For | Against |
|---|---|---|
| One container per claim, removed by its worker | A stop takes seconds. Docker's limits hold. | A worker that dies leaves its container. |
| One container per job, attached to again by each claim | No restart of the agent | Two workers can drive one container. |
| A container per tool call, as 0008 | Built | The agent is one long call. |

## Decision

- Each claim names its container by job and lease epoch. It first removes
  the job's containers of a lower epoch, then starts its own.
- `container_started` holds the session id before the create. A session file
  in the workspace means resume; none means start that id with the task.
- The prompt goes in on stdin from a file. The worker's writes into the
  workspace and its look for the session file follow no link.
- The end, a stop, a cancel, the deadline and a lost lease remove the
  container by name. A stop then releases the job.

## Consequences

- Every worker of the kind uses one Docker daemon: a removal reaches only
  the local daemon.
- A container whose worker is gone ends at its `timeout`, 2 s past the job's
  deadline. Unlike in a tool call's container, `timeout` is not the first
  process there, and the coding agent can stop it.
- So what bounds such a container is the next claim's removal. A job with
  no next claim, such as one cancelled meanwhile, leaves it to the `timeout`,
  or longer. No container sweep and no workspace watcher run for this kind yet.
- A worker paused past its lease can create or start a container after the
  next claim removed the older ones. It removes it when its next renewal is
  refused. If it dies first, the container runs until a later claim removes
  it, or until its `timeout`.
- A paused worker can also replace the prompt file after the next claim wrote
  it: the gap [0004](0004-fence-writes-with-the-lease-epoch-and-a-row-lock.md)
  accepts for writes outside the database.
- A rolling deploy runs the migration, then the workers, then the API. A
  binary from before the two new step kinds fails on them.
