# The coding agent's image

`images/claude-code/` builds the image a [`claude_code` job](claude-code-jobs.md)'s
container runs: the coding agent's command line and `tini` on the sandbox's
Debian base, nothing else. The worker runs it with no init from Docker
([ADR 0044](adr/0044-run-timeout-as-pid-1-with-tini-below-it-in-a-claude-code-container.md)).

![timeout is PID 1 and starts tini -s, which starts sh, which execs claude and its tools. An orphan is reparented to tini and reaped. The agent's SIGSTOP to timeout is ignored. When PID 1 ends, every process ends.](diagrams/claude-code-processes.svg)

## What it holds

| Part | Pin |
|---|---|
| Base | `debian:trixie-20261123-slim` by digest, the sandbox image's |
| Command line | `@anthropic-ai/claude-code-linux-x64` or `-arm64` 2.1.332, npm's `stable` tag |
| `tini` | Debian's `0.19.0-3+b8`, at `/usr/bin/tini` |

- The command line is the native binary `package/claude` from the target
  platform's npm package. The build checks the package's sha256 before it
  unpacks it. A wrong sum fails the build.
- No Node.js, npm, git or build tools. The user is 10001:10001; the worker
  sets its own uid.

## Build it, and move the version

```sh
docker build --tag agent-runtime-claude-code:dev images/claude-code
```

A worker of the kind then takes `CLAUDE_CODE_IMAGE=agent-runtime-claude-code:dev`.
Compose does not build it. CI builds it before the integration tests.

To move the command line, change the version in both URLs and both sha256
sums. Each sum is of the `.tgz` file whose npm `integrity` (sha512) matched.
The weekly pin check reads the base image only: a newer CLI goes unnoticed
([issue 390](https://github.com/sindredg/agent-runtime/issues/390)).

## The processes

- `timeout` is PID 1. The kernel delivers no signal the init of a namespace
  has no handler for from inside it, SIGSTOP and SIGKILL among them. The
  agent cannot stop its deadline, as in a [tool call's container](sandbox.md).
- `tini -s` reaps the processes the agent's tools leave orphaned, while it
  runs. The agent can stop it: orphans then pile up within the `pids` limit.
  Killing it ends the container.
- At the deadline `timeout` kills `tini`. Once PID 1 ends, every process
  left in the container ends with it.
- An image without `/usr/bin/tini` fails every job on it with "the coding
  agent ended without a result (exit status 127)". The worker does not check
  the image at its start.

## Flags and environment

| Flag or variable | Why |
|---|---|
| `--permission-mode bypassPermissions` | Without it the agent in `-p` refuses its own Bash and Write. |
| `--tools Bash,Edit,Read,Write,Glob,Grep` | These six only. Skills and MCP tools are not built yet. |
| `--strict-mcp-config` | No MCP server from a settings file, such as a seeded `.mcp.json` |
| `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1` | No telemetry or error reports. Without it, failed reports filled the home. |
| `DISABLE_AUTOUPDATER=1` | No update of its own binary |

The worker sets them, so they hold for any `CLAUDE_CODE_IMAGE`. The agent's
tools run in the container, outside the runtime's approval
([ADR 0040](adr/0040-run-claude-code-as-a-durable-job-kind.md)).

## What the tests show

`tests/integration/test_claude_code_image.py` runs this image through the
worker's own container body and command, without a key or a network:

- A prompt that starts with `-` reaches the agent on stdin.
- The agent makes its home, and its session file where the worker looks. A
  resume adds the continue prompt to that file.
- It refuses a reused session id and an unknown one to resume. The
  stand-in's texts are the same.
- Its first line lists the six tools, the permission mode, no MCP server
  from a seeded `.mcp.json`, and analytics off.
- The container ends at the deadline after the agent stopped every
  `timeout` it saw. Orphans are reaped. A removal ends a child process.

`DISABLE_AUTOUPDATER` is checked by the unit tests and the stand-in only.
The job lifecycle, stops, takeovers and cleanup run on the stand-in
(`tests/claude_stub/`).

## The limits

Two scripted sessions of the fake provider pass at a quarter of the memory
and process defaults. One runs each tool once, with orphaned processes; one
reads a 120 KB file 30 times. Each session's last step prints the
container's cgroup numbers. The rest of each default is for the build's tools.

A run passes with a result that is not an error and no process refused by
the `pids` limit. Both sessions pass three runs at the defaults and three at
a quarter of the memory and the processes. A quarter that fails in CI
raises that default; the rule stays.

| Arch | Session | Limits | Memory peak | Anon | Processes | CPU time |
|---|---|---|---|---|---|---|
| x86-64 | Tools | 1024 MiB, 256 | 168 to 170 MiB | 157 to 161 MiB | 22 | 0.5 to 0.6 s |
| x86-64 | Tools | 256 MiB, 64 | 155 to 160 MiB | 133 to 149 MiB | 23 | 0.6 to 0.7 s |
| x86-64 | Long | 1024 MiB, 256 | 245 to 278 MiB | 234 to 253 MiB | 13 | 1.5 to 1.8 s |
| x86-64 | Long | 256 MiB, 64 | 209 to 211 MiB | 187 to 196 MiB | 13 | 2.6 to 2.8 s |
| arm64 | Tools | 1024 MiB, 256 | 179 to 189 MiB | 158 to 167 MiB | 22 | 0.8 to 0.9 s |
| arm64 | Tools | 256 MiB, 64 | 170 to 175 MiB | 139 to 142 MiB | 23 | 0.9 to 1.0 s |
| arm64 | Long | 1024 MiB, 256 | 254 to 263 MiB | 233 to 241 MiB | 13 | 2.3 to 2.4 s |
| arm64 | Long | 256 MiB, 64 | 210 to 218 MiB | 188 to 203 MiB | 13 | 3.3 to 3.4 s |

Three runs each at 2 CPUs, no process refused, CLI 2.1.332. x86-64: CI run
[47446146428](https://github.com/sindredg/agent-runtime/actions/runs/47446146428),
which prints these numbers after the integration tests on every run. arm64:
WSL2, Docker 29.1.3.

- The peak grows with the limit: the runtime keeps more before it collects.
  At 1 CPU the agent's start was throttled.
- Not measured: a real model's context, and the build's own tools such as
  compilers and package managers.
