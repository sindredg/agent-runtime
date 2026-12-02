# 0040: Run Claude Code as a durable job kind, and build apps with it first

Status: accepted, 2026-12-03. Planned, nothing built yet. Widens
[0007](0007-security-agents-and-owasp-apts-as-the-yardstick.md): the runtime
is for long agent jobs in general. 0007's controls stay as they are, for
the tools the runtime runs.

![A worker starts one container per job. In it, Claude Code works on the job's workspace with its own tools. Its model calls go through the runtime's model proxy, and its outside actions through the runtime's tools. After a stop, another worker starts a fresh container on the same workspace and resumes the session.](../diagrams/claude-code-job.svg)

## Context

The runtime shows that a job survives a worker stop without a blind repeat
of an outside action. The jobs it runs are small: a demo agent and a graded
synthetic access review ([0035](0035-prove-the-runtime-on-defensive-jobs-over-synthetic-data-first.md)).

The next workload builds software. A job gets a spec, requirements and skill
folders, and ends with the app in a pull request. That takes hours of edits,
shell commands and tests, which a coding agent already does well.

## Options

| Option | For | Against |
|---|---|---|
| Grow the runtime's own agent loop into a coding agent | Every step in the step log. | Rebuilds what mature coding agents already do. |
| Run Claude Code in Docker, outside the runtime | Little to build. | A stop loses the build, and an outside action can repeat. |
| Claude Code as a job kind: the runtime holds the lease, the model calls and the outside actions | Takeover and the step log cover what matters outside the sandbox. | Claude Code's own actions in its sandbox are not separate steps. |

## Decision

- A job of kind `claude_code` runs Claude Code in one container per job,
  with its own tools on. The CLI is pinned to an exact version in the image.
- A worker that takes over a job stops the old container and resumes the
  session in a new one, on the same workspace.
- Model calls go through a runtime model proxy, which holds the key and
  writes each call as a step. Budget, deadline and cancel hold there.
- Pushes and pull requests are runtime tools over MCP, so the check before a
  rerun ([0005](0005-rerun-an-interrupted-tool-call-only-when-it-is-safe.md))
  covers them.
- Skills are folders named in the job and copied into the workspace.
- The first workload is an app builder: a spec in, a pull request out.

## Consequences

- Each mechanism gets its own record before its code: the container per
  job, the proxy, the runtime tools, and how the fake provider serves
  Claude Code's requests.
- Claude Code's own tools run inside the container, outside the approval
  gate and the per-call scope of 0007. The container's network and the
  runtime tools are where the runtime's controls apply.
- The step log holds model calls and runtime tool calls. Edits and shell
  commands inside the container show only in the model calls and the
  workspace.
- Tests run Claude Code against the fake provider, which must speak the
  requests Claude Code sends.
- Public docs describe API key sign-in only.
