# Tools and sandbox

A tool request names an action and its inputs. The job kind and tool
determine which process performs that action and what it can reach.

![Python runs read_file and create_issue in the worker and shell and directory calls in separate containers. Claude Code uses local tools in its container and calls the worker for runtime tools.](../diagrams/component-tools.svg)

[All components](../../README.md#how-it-works) · [Full-size diagram](../diagrams/component-tools.svg)

## Python agent

| Tool | Where it runs | What it reaches |
|---|---|---|
| `read_file` | Worker | A text file in the job's workspace. |
| `create_issue` | Worker | The configured issue tracker. |
| `list_dir` | A new container for the call | The job directory. No network access. |
| `run_shell` | A new container for the call | The job directory. Network access is off unless the job has an allowed [scope](scope.md). |

The worker records an intent before execution and a result afterwards.
A call that requires [approval](../guides/approval.md) waits for the decision before
the worker records its intent. See the [sandbox settings](sandbox.md)
and [interrupted call rules](interrupted-calls.md).

## Claude Code

Claude Code uses built-in tools such as Bash, Read and Edit in the same
job container for the duration of a claim. The container's [network guard](../claude-code/claude-code-jobs.md#the-network)
limits outbound connections to one port on the worker.

| Request to that port | Handler |
|---|---|
| `POST /v1/messages` | The [model proxy](../claude-code/model-proxy.md) calls the provider. |
| `POST /v1/runtime/tools/<name>` | The [runtime tool handler](../claude-code/runtime-tools.md) runs an offered tool such as `create_issue`, `push` or `open_pull_request`. |

For example, a configured [forge tool](../claude-code/forge-tools.md) sends a pull
request to Gitea from the worker. If Claude Code repeats the same tool
and input after takeover, the worker can return a stored success.
What a retry can still do is under [Tool calls](#tool-calls).

## Limits

### Tool calls

- "Not done" from a tool's check is the tool author's claim, and so is the bound
  a tool names for its request. After a takeover `create_issue` waits 12 s for
  its request. One the tracker stores later still makes two ([ADR 0025](../adr/0025-a-tool-in-the-worker-names-how-long-its-request-can-arrive.md)).
- A check asks the tracker or forge the worker is set to now. If `TRACKER_*` or `FORGE_*` changed
  after the intent, it can say "not done", and the call makes a second issue
  ([issue 104](https://github.com/sindredg/agent-runtime/issues/104)), branch or pull request in the new place.
- On Gitea, the `create_issue` check misses an issue whose marker line a person edited
  or wrote below, and can be fooled. It trusts that the issue count Gitea sends with each
  page counts the list that page came from ([ADR 0019](../adr/0019-find-a-gitea-issue-by-a-marker-line-not-by-search.md)).
- On Gitea, the lookup reads issues updated since 15 minutes before the intent. Over 1,000
  of them, an older issue edited during the read, or a Gitea clock over 5 minutes behind
  answers "cannot tell". A clock over 15 minutes behind at the stamp, back within 5 minutes
  by the check, makes a second issue ([ADR 0054](../adr/0054-bound-the-gitea-lookup-by-the-calls-intent.md)).
- On Gitea, a list page over 4 MiB makes every lookup that reaches it answer "cannot tell",
  while that issue is in a lookup's window. Nothing is sent twice. Only issues not opened
  under the body cap make one: any job's from before the cap, or edited since.
  Measured on Gitea 28.4.0 ([create_issue](interrupted-calls.md#when-create_issue-gets-no-answer)).
- The operation id protects a call the runtime runs again. In an `agent` job, a model told
  a call failed that asks again makes a new call with a new id. So does a job a
  [restore](../guides/backup.md#limits) resumes, for a call made after the backup.
- A `claude_code` job's [runtime tools](../claude-code/runtime-tools.md#limits) key a call by its content:
  the same input is one call. A check that cannot tell gets no person. A push makes a new
  branch only, with no deletion, mode or link ([forge tools](../claude-code/forge-tools.md#limits)).
- A job gets every tool its worker offers for its kind, and cannot narrow them ([issue 221](https://github.com/sindredg/agent-runtime/issues/221)).
- A push holds at most 32 MiB of files and 1 MiB of paths, each file's and directory's
  whole path added up. 31.5 MiB of files raised the worker's peak memory by about 165 MiB
  on the fake forge; 0.94 MiB of paths in 9,808 files, 15 MiB more. A claim may run
  2 tool calls at once; the worker has no memory limit in compose.
- The model proxy's 4 check processes can hold 3.5 GiB of data at once, 896 MiB each:
  a claim's 2 model calls and 2 runtime tool calls can fill them
  ([model proxy](../claude-code/model-proxy.md#one-call-in-order)). The worker holds each body
  too: one near 32 MiB added about 264 MiB in one measurement ([issue 463](https://github.com/sindredg/agent-runtime/issues/463)).
- A tool in the worker process that is running when its worker loses the lease, or when
  its job is halted, runs to its end. Its result is dropped. Claude Code's own tools run on
  until their container is removed.
- `read_file`, `crash_worker` and the lookup of `create_issue` have no general timeout.
  One that outlasts the stop grace period is killed with its worker.
- A worker told to stop while it writes a `tool_intent` still runs the tool.
- A worker that takes over an interrupted call of a tool it does not offer
  stores "unknown tool". The call may have run. Give all workers the same tools, and the
  same `MODEL`: a job that names none runs on its current worker's ([issue 220](https://github.com/sindredg/agent-runtime/issues/220)).
- The wait before a decision about an interrupted sandboxed call assumes that the first
  worker was not paused before the start request, that its clock is not slower than the
  database's ([issue 331](https://github.com/sindredg/agent-runtime/issues/331)), and that Docker does not act
  on a request late. Otherwise the container can still be running.
- Text in a tool result, or brought back by a summary inside a user message,
  cannot change the scope, the approval gate or the step log. The goal is not
  protected: a model can follow the text. Fake provider only
  ([unit](../../tests/unit/test_record_shaped_text.py), [stack](../../tests/integration/test_record_shaped_text_in_stack.py)).

### Sandbox and scope

- A worker with the sandbox holds the Docker socket. Whoever controls it controls
  the host. Tool containers share the host's kernel.
- The [workspace limit](sandbox.md#workspace-size) is soft and misses some
  writes: one call can still fill the disk of the Docker volumes and Postgres.
- A command can also write to `/dev/shm` (counted against its memory) and
  `/dev/mqueue`. Neither outlives the call. Core dumps follow the host's `core_pattern`: a pipe
  pattern sends them to a helper on the host, outside the workspace limit ([issue 402](https://github.com/sindredg/agent-runtime/issues/402)).
- A tool container whose removal failed, or was cut off when its worker exited,
  stays on the host stopped. One whose `create` was cut off is removed by name; if
  Docker creates it after that, it stays `created`, without running. The sweep
  removes no sandbox tool container.
- `read_file` checks paths and symlinks, not hard links; nothing built so far makes a
  hard link out of a workspace. A link swapped in after the path check is refused too.
- Before a workspace is removed, its directories get mode 700. A link swapped
  in during that walk is followed to the worker's own target, which gets it too.
