# Tools and sandbox

A tool request names an action and its inputs. The job kind and tool
determine which process performs that action and what it can reach.

![Python runs read_file and create_issue in the worker and shell and directory calls in separate containers. Claude Code uses local tools in its container and calls the worker for runtime tools.](diagrams/component-tools.svg)

[All components](../README.md#how-it-works) · [Full-size diagram](diagrams/component-tools.svg)

## Python agent

| Tool | Where it runs | What it reaches |
|---|---|---|
| `read_file` | Worker | A text file in the job's workspace. |
| `create_issue` | Worker | The configured issue tracker. |
| `list_dir` | A new container for the call | The job directory. No network access. |
| `run_shell` | A new container for the call | The job directory. Network access is off unless the job has an allowed [scope](scope.md). |

The worker records an intent before execution and a result afterwards.
A call that requires [approval](approval.md) waits for the decision before
the worker records its intent. See the [sandbox settings](sandbox.md)
and [interrupted call rules](interrupted-calls.md).

## Claude Code

Claude Code uses built-in tools such as Bash, Read and Edit in the same
job container for the duration of a claim. The container's [network guard](claude-code-jobs.md#the-network)
limits outbound connections to one port on the worker.

| Request to that port | Handler |
|---|---|
| `POST /v1/messages` | The [model proxy](model-proxy.md) calls the provider. |
| `POST /v1/runtime/tools/<name>` | The [runtime tool handler](runtime-tools.md) runs an offered tool such as `create_issue`, `push` or `open_pull_request`. |

For example, a configured [forge tool](forge-tools.md) sends a pull
request to Gitea from the worker. If Claude Code repeats the same tool
and input after takeover, the worker can return a stored success.
An inconclusive check returns an error without asking a person.
See the [limits on retries](runtime-tools.md#limits).
