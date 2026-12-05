# 0047: Give timeout no write that can block its deadline

Status: accepted, 2026-12-05. Extends [0008](0008-run-each-tool-call-in-its-own-container.md)
and [0042](0042-run-a-claude-code-job-in-one-container-per-claim.md): how a
container starts its `timeout`.

![Before, timeout's own stderr was the attach stream the worker reads. After, a shell puts it on /dev/null and gives the command the real stderr back.](../diagrams/timeout-stderr.svg)

## Context

`timeout` shared its stdout and stderr with the command: the attach stream
the worker reads. GNU `timeout` writes to stderr in a few cases, one of them
after its child ends. A write to a stream nobody reads can block, and the
deadline cannot fire while it does. A container whose worker stops reading
would then outlive its bound.

## Options

| Option | For | Against |
|---|---|---|
| `timeout`'s own stderr on `/dev/null` | No write that can block, on any host | A start error of `timeout` is not shown. |
| A core limit of 0 in the body | One setting | Depends on the host: a piped `core_pattern` ignores it. Covers one write. |
| Another program as PID 1 | Full control of its writes | A new binary in every image |

## Decision

- The container's command is `/bin/sh -c <script> <seconds> <argv...>`. The
  shell saves its stderr as fd 3, puts its own on `/dev/null`, and execs
  `timeout`. A second shell restores fd 2 from fd 3, closes fd 3, and execs
  the command.
- The seconds and argv are the shells' arguments, never part of the script.
- One helper builds it, `under_timeout` in `runner.py`, for tool calls and
  `claude_code` alike. It refuses an empty argv.

## Consequences

- In a tool call `timeout` stays PID 1 and is the command's parent. In a
  `claude_code` container it stays below Docker's init.
- The image needs `/bin/sh`: without it Docker cannot start the container.
  Without `timeout`, the call ends with exit status 127 and no message.
- A command that is not found or not executable gets the shell's message,
  with the same exit status as before.
- `timeout` no longer reports that the command dumped core.
