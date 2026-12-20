# Job workspace

Each job has its own directory under `WORKSPACE_ROOT`. Workers on the
same Docker host mount a shared volume so a second worker can pick up
the files the first one left behind.

![The worker creates a missing workspace from the input files. Later claims use the same directory. Python replays the log from Postgres while Claude Code can resume a session saved in that directory.](../diagrams/component-workspace.svg)

[All components](../../README.md#how-it-works) · [Full-size diagram](../diagrams/component-workspace.svg)

## What survives a worker change?

| State | Location | On the next claim |
|---|---|---|
| Prompt and seed files | Job spec in [Postgres](data-model.md) | If the directory is missing, the worker creates it from the input files. |
| Files created or edited during the job | `WORKSPACE_ROOT/<job id>` | The new worker reuses the directory. A file edit can be incomplete if the previous worker stopped mid-write. |
| Python agent conversation | Recorded steps in Postgres | The [agent loop](agent-loop.md) reconstructs the conversation from the prompt and steps. |
| Claude Code session | A session file under `/workspace/.home` | When a new container is needed, the worker uses `--resume` if the file exists. Otherwise it sends the original prompt. |

In the [quickstart](../../README.md#quickstart), `hello.txt` starts in the
job's `files` field. The worker writes it into the job directory, then
`read_file` reads it there. The returned greeting becomes a `tool_result`
in Postgres.

## Cleanup

The workspace is temporary. The worker normally removes it when the job
ends. A [periodic sweep](../../src/runtime/worker/sweep.py) handles directories
left behind. For Claude Code, cleanup first removes the job's containers.

A [Postgres backup](../guides/backup.md) does not include the workspace volume.
See [workspace creation](../../src/runtime/worker/workspace.py) and
[Claude Code session handling](../claude-code/claude-code-workspace.md#the-session).
