# Agent loop

For an `agent` job the worker runs a Python loop. The model can request a
tool, but the worker runs it and supplies the result on the next turn.
The diagram numbers the actions in one turn with a tool call.

![The worker records a request, calls the model and saves its reply. For a tool call it records the intent, runs the tool and saves its result before the next turn.](../diagrams/component-agent-loop.svg)

[All components](../../README.md#how-it-works) · [Full-size diagram](../diagrams/component-agent-loop.svg)

## Follow the quickstart

The log below counts saved steps across **two** turns. Sending a request
and running a tool are actions between log entries.

With the [default stack](../../README.md#quickstart) running, submit the
[hello job](../../examples/hello.json). The local fake provider scripts the
replies. The worker reads a real file from the [workspace](workspace.md).

```sh
uv run runtime submit examples/hello.json --follow
```

| Step in Postgres | What the worker does |
|---|---|
| 1 · `model_request` | Records the first request, then sends the prompt and available tool definitions to the provider. |
| 2 · `model_response` | Saves the model's request to call `read_file` on `hello.txt`. |
| 3 · `tool_intent` | Records the call before opening the file. |
| 4 · `tool_result` | Saves the greeting from the file. |
| 5 · `model_request` | Records the next request and sends the conversation with the tool result. |
| 6 · `model_response` | Saves the final reply. The model ends its turn and the worker marks the job `succeeded`. |

The [CLI](../guides/usage.md) prints the job ID first and the status last. The API
reads these steps from Postgres. The [worker calls the provider](model-provider.md)
directly through the SDK.

## When the loop pauses

- If a tool needs [approval](../guides/approval.md), the worker records a question before starting the call. A decision returns the job to the queue.
- If the worker stops, its successor [rebuilds the conversation](../../src/runtime/worker/replay.py) from the log. A recorded intent without a result triggers [recovery](../tools/interrupted-calls.md).
- The worker checks its [budget and deadline](halt.md) and handles [provider backoff](backoff.md). A response can request several tools, which run one at a time.

## Claude Code jobs

For [`claude_code`](../claude-code/claude-code-jobs.md), Claude Code owns the loop inside
a container. The worker supervises the container and handles model requests
through its [proxy](../claude-code/model-proxy.md). Claude Code's local edits and shell
commands do not each get a runtime tool step.

See [the Python loop](../../src/runtime/worker/agent.py) and
[where each tool runs](../tools/tool-execution.md).
