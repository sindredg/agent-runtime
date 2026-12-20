# 0051: Offer runtime tools on the model port, keyed by content

Status: accepted, 2026-12-09. Replaces the "over MCP" of
[0040](0040-run-claude-code-as-a-durable-job-kind.md) and
[0046](0046-an-execution-layer-for-skill-based-agents-not-an-agent-framework.md);
both keep their text. Narrows
[0005](0005-rerun-an-interrupted-tool-call-only-when-it-is-safe.md) for
`claude_code` jobs.

![The CLI in the container posts a call to the worker's route. The route writes tool_intent, runs the tool, writes tool_result, then answers. After a takeover the same call is sent again and gets the stored result, or the tool's check after the call's bound.](../diagrams/runtime-tools-call.svg)

## Context

A `claude_code` job's outside actions must be steps, so a takeover does not
repeat them (0040). The container reaches one TCP port, its worker's
([0049](0049-give-a-claude-code-container-one-tcp-port-on-its-worker.md)).
The coding agent does not send a call again on its own after a resume: an
interrupted Bash call comes back as an error. The model has to send it again.

## Options

| Option | For | Against |
|---|---|---|
| An MCP server in the worker | The CLI's own tool list | A protocol and a session to keep across claims. The CLI's MCP settings to open. |
| A second port | Apart from the model calls | A second rule in the guard and a second listener |
| A route on the model port, called by a skill's CLI | One port, one token, one server | The agent must call it from Bash, by a skill's text |

## Decision

- The worker serves `GET /v1/runtime/tools` and `POST /v1/runtime/tools/<name>`
  on its model port, under the claim's token. A skill, `runtime-tools`,
  holds the CLI.
- A call is keyed by its tool's name and its input. The same content in one
  job is one operation: a repeat gets the stored result, or after a
  takeover the tool's check, no earlier than its bound
  ([0025](0025-a-tool-in-the-worker-names-how-long-its-request-can-arrive.md)).
- Tools register through a Python entry point. Only tools in the worker
  that name a bound of at most 100 s and need no approval are offered.

## Consequences

- 0005 is narrowed for this kind. A check that cannot tell answers the call
  with an error and sends nothing: no person is asked. No tool that needs
  approval is offered.
- A job makes at most 100 calls that write to the log. A check that cannot
  tell counts as a refusal. A tool still running at a claim's end runs on in
  its thread, and its result is dropped.
- Two identical calls that were meant as two changes are one. The key
  guards a retry and limits nothing: other input is another call.
- An entry point is the operator's code, with the worker's whole
  environment, and every installed one is offered: there is no allowlist.
  A tool reads a path the job writes, checks its own input, and its bound
  and check are its own claims.
- Details and limits: [Runtime tools](../claude-code/runtime-tools.md).
