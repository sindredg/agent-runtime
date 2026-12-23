# A claude_code job's workspace

A [`claude_code` job's](claude-code-jobs.md) workspace is its directory under `WORKSPACE_ROOT`,
mounted at `/workspace` in its container. The coding agent writes there as the worker's uid
and keeps its session there. The worker makes it, writes the prompt, measures it, and
removes it once the job is final and its containers are gone.

![The worker measures the workspace before the start: not within fails the job with no container. While the container runs it measures again every poll interval: not within removes the container, appends container_ended with workspace and fails the job.](../diagrams/claude-code-workspace.svg)

## Its size

The limits are this kind's: `CLAUDE_CODE_WORKSPACE_LIMIT_MIB`,
`CLAUDE_CODE_WORKSPACE_FILE_LIMIT` and `CLAUDE_CODE_WORKSPACE_MEASURE_SECONDS`
in [Settings](../guides/settings.md#worker-claude_code-jobs).

- One measurement runs before the start, once the prompt file is written.
  Not within fails the job: no container and no container step.
- While the container runs, one runs every `CLAUDE_CODE_WORKSPACE_POLL_SECONDS`.
  Not within removes the container, appends `container_ended` with
  `workspace`, and fails the job with the reason.
- Not within is over the size or the entry limit, or not measurable:
  directories nested deeper than 256, one the walk cannot read, or a walk that
  did not end in time. The walk is the sandbox's: blocks counted, no link
  followed ([Sandbox](../tools/sandbox.md#workspace-size)).
- A run counts as ended once its container is removed. A measurement not within
  before then fails the job with the workspace's reason.
- A stop, a halt or a lost lease during the first measurement cancels it,
  and nothing starts.
- The limit is soft: the workspace can pass it by what is written in one
  interval plus one walk ([ADR 0014](../adr/0014-limit-a-jobs-workspace-with-a-watcher.md)).
- The interval defaults to 10 s, not the sandbox's 1 s: one walk may take
  up to `CLAUDE_CODE_WORKSPACE_MEASURE_SECONDS`, 10 s.

## The session

| Session file | Flag | Prompt |
|---|---|---|
| Absent | `--session-id <id>` | The job's prompt |
| Present | `--resume <id>` | That it goes on in a new container, what is gone, and to continue |

- The id is the one in the last `container_started`, or a new UUID.
- The file is `.home/.claude/projects/-workspace/<id>.jsonl` in the
  workspace. `HOME` is `/workspace/.home`.
- The flag never comes from the agent's error text. A kill before the
  session file is written sends the task again.
- A new container keeps the workspace only. Its `/tmp` is empty, no earlier process runs in it, and a
  command that ran may have done half its work. The session cannot know, so the prompt says it.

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

## Its removal

- The workspace is removed only once the job is final and its containers are
  gone: [Cleanup](claude-code-jobs.md#cleanup).
- The removal walks it by path. A link swapped in during that walk is
  followed: [Sandbox and scope](../tools/tool-execution.md#sandbox-and-scope).
