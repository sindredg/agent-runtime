# 0044: Run timeout as PID 1 with tini below it in a claude_code container

Status: accepted, 2026-12-05. Built with
[the coding agent's image](../claude-code/claude-code-image.md). It changes three lines,
and each record keeps its text:

- [0042](0042-run-a-claude-code-job-in-one-container-per-claim.md#consequences):
  the coding agent can no longer stop its container's `timeout`.
- [0045](0045-let-a-sandboxed-process-change-only-its-own-scheduling.md#consequences):
  "the agent can still stop its `timeout`" no longer holds.
- [0047](0047-give-timeout-no-write-that-can-block-its-deadline.md#consequences):
  `timeout` is PID 1 here, not below Docker's init.

![timeout is PID 1 and starts tini -s, which starts sh, which execs claude and its tools. An orphan is reparented to tini and reaped. The agent's SIGSTOP to timeout is ignored. When PID 1 ends, every process ends.](../diagrams/claude-code-processes.svg)

## Context

A `claude_code` container ran Docker's init as PID 1 and `timeout` below it,
as the agent's uid. A hook run by the real agent sent `timeout` SIGSTOP, and
the container outlived its deadline. A kill ends every process with or
without the init: the kernel ends a PID namespace with its PID 1. The init
only reaped orphans.

## Options

| Option | For | Against |
|---|---|---|
| Docker's init, `timeout` below it | Orphans are reaped. | The agent can stop `timeout`, and the deadline does not hold. |
| No init: `timeout` as PID 1 | The deadline holds, as in a tool call's container. | Orphans stay as zombies and count toward `pids`. |
| `timeout` as PID 1, `tini -s` below it | The deadline holds, and orphans are reaped. | The image must hold `tini`. |

## Decision

- No init from Docker. The first shell execs `timeout --signal=KILL --
  <seconds> tini -s -- /bin/sh -c ...`, so `timeout` is PID 1, with its own
  stderr on `/dev/null` (0047). The last `sh` execs the coding agent.
- The agent runs with `--permission-mode bypassPermissions`, six tools and
  `--strict-mcp-config`. Its tools run in the container, outside the
  runtime's approval, as [0040](0040-run-claude-code-as-a-durable-job-kind.md) set.
- The worker sets two variables, for any image, as defaults that turn off
  the agent's other traffic and its self-update. A settings file's `env`,
  which the agent can write, can replace them.

## Consequences

- The deadline holds without a worker, against signals and scheduling calls.
  The kernel ignores a stop of PID 1 from inside. `check_host` refuses a host
  where ptrace could stop it. The tool call's seccomp profile and limits
  refuse a call that would pin or idle it
  ([0045](0045-let-a-sandboxed-process-change-only-its-own-scheduling.md)).
- Tested on the real image: `test_the_deadline_holds_when_the_coding_agent_stops_its_timeout`
  and `test_the_deadline_holds_when_the_coding_agent_tries_to_slow_its_timeout`.
- Orphans are reaped while `tini` runs. Killing `tini` ends the container
  (tested). The agent can stop `tini`: orphans then pile up within its own
  `pids` limit (not tested).
- An image without `/usr/bin/tini` fails each job with exit status 127 (not
  tested).
- A seeded `.mcp.json` adds no MCP server.
