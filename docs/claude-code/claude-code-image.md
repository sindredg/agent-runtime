# The coding agent's image

`images/claude-code/` builds the image a [`claude_code` job](claude-code-jobs.md)'s
container runs: the coding agent's command line and `tini` on the sandbox's
Debian base, nothing else. The worker runs it with no init from Docker
([ADR 0044](../adr/0044-run-timeout-as-pid-1-with-tini-below-it-in-a-claude-code-container.md)).

![timeout is PID 1 and starts tini -s, which starts sh, which execs claude and its tools. An orphan is reparented to tini and reaped. The agent's SIGSTOP to timeout is ignored. When PID 1 ends, every process ends.](../diagrams/claude-code-processes.svg)

## What it holds

| Part | Pin |
|---|---|
| Base | `debian:trixie-20261123-slim` by digest, the sandbox image's |
| Command line | `@anthropic-ai/claude-code-linux-x64` or `-arm64` 2.1.354, ahead of npm's `stable` tag |
| `tini` | Debian's `0.19.0-3+b8`, at `/usr/bin/tini` |

- The command line is the native binary `package/claude` from the target
  platform's npm package. BuildKit checks the package's sha256 as it fetches
  it, and the build again before it unpacks it. A wrong sum fails the build.
- A unit test fails on an `ADD` of a URL that names no sha256.
- No Node.js, npm, git or build tools. The user is 10001:10001; the worker
  sets its own uid.

## Build it, and move the version

```sh
docker build --tag agent-runtime-claude-code:dev images/claude-code
```

A worker of the kind then takes `CLAUDE_CODE_IMAGE=agent-runtime-claude-code:dev`.
Compose does not build it. CI builds it before the integration tests.

To move the command line, change the version in both URLs and both sha256
sums, each in its `ADD` and in the check before unpacking. Each sum is of
the `.tgz` file whose npm `integrity` (sha512) matched.

The [weekly check](../limits.md) compares both platform versions with the npm stable tag.
It reports this pin while the tag, 2.1.352 on 2026-12-21, names another version. Claude Sonnet 5.6 and
Opus 5.6 [need 2.1.354](https://code.claude.com/docs/en/model-config) or later.

## The processes

- `timeout` is PID 1, with its own stderr on `/dev/null`
  ([ADR 0047](../adr/0047-give-timeout-no-write-that-can-block-its-deadline.md)).
  The kernel delivers no signal the init of a namespace
  has no handler for from inside it, SIGSTOP and SIGKILL among them.
- The tool call's seccomp profile and limits refuse a call that would pin,
  idle or renice it ([ADR 0045](../adr/0045-let-a-sandboxed-process-change-only-its-own-scheduling.md)).
  So the deadline holds against signals and scheduling calls, as in a
  [tool call's container](../tools/sandbox.md).
- `tini -s` reaps the processes the agent's tools leave orphaned, while it
  runs. Killing it ends the container. The agent can stop it: orphans then
  pile up within the `pids` limit (not tested).
- At least 2 s past the deadline `timeout` kills `tini`. Once PID 1 ends,
  every process left in the container ends with it.
- An image without `/usr/bin/tini` fails every job on it with "the coding
  agent ended without a result (exit status 127)" (not tested). The worker
  does not check the image at its start.

## Flags and environment

| Flag or variable | Why |
|---|---|
| `--permission-mode bypassPermissions` | Without it the agent in `-p` refuses its own Bash and Write (not tested). |
| `--tools Bash,Edit,Read,Write,Glob,Grep` | These six, against a seeded `.mcp.json` (tested), and `Skill` for a job with [skills](skills.md). Settings files and plugins: [issue 391](https://github.com/sindredg/agent-runtime/issues/391). |
| `--strict-mcp-config` | No MCP server from a settings file, such as a seeded `.mcp.json` |
| `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1` | No telemetry or error reports. Without it, failed reports filled the home (not tested). |
| `DISABLE_AUTOUPDATER=1` | No update of its own binary |
| `ANTHROPIC_BASE_URL`, `ANTHROPIC_API_KEY` | Calls go to the worker's [model proxy](model-proxy.md#the-containers-settings) with the claim's token |
| `CLAUDE_STREAM_IDLE_TIMEOUT_MS` | Raised to 30 min, the CLI's highest: the proxy holds the events until the whole answer is read |
| `CLAUDE_CODE_RETRY_WATCHDOG`, `CLAUDE_CODE_MAX_RETRIES`, `CLAUDE_CODE_DISABLE_NONSTREAMING_FALLBACK` | How it repeats a failed call: [ADR 0063](../adr/0063-hold-back-a-broken-model-answer.md) |
| `ANTHROPIC_DEFAULT_HAIKU_MODEL`, `ANTHROPIC_SMALL_FAST_MODEL` | The job's model, for the agent's side calls |

The worker sets them for any `CLAUDE_CODE_IMAGE`. The variables are
defaults: a settings file's `env`, which the agent can write, can replace
them ([issue 391](https://github.com/sindredg/agent-runtime/issues/391)).

The agent's tools run in the container, outside the runtime's approval
([ADR 0040](../adr/0040-run-claude-code-as-a-durable-job-kind.md)).

## What the tests show

`tests/integration/test_claude_code_image.py` runs this image through the
worker's own container body and command, without a key. It has no network, or
only the fake provider's:

- A prompt that starts with `-` reaches the agent on stdin.
- The agent makes its home, and its session file where the worker looks. A
  resume adds the continue prompt to that file.
- It refuses a reused session id and an unknown one to resume. The
  stand-in gives the same texts and a result line of the same subtype.
- Its first line lists the six tools, the permission mode, no MCP server
  from a seeded `.mcp.json`, and analytics off.
- The container ends within its bound after a hook sent SIGSTOP to every
  `timeout` it saw and to PID 1. It does after a hook's pin and idle of
  PID 1 were refused and 50 loops held CPU 0
  (`test_the_deadline_holds_when_the_coding_agent_tries_to_slow_its_timeout`).
- No entry of the switched-off list leaves the seccomp profile out yet
  ([issue 396](https://github.com/sindredg/agent-runtime/issues/396)).
- Killing `tini` ends the container. Orphans are reaped. A removal ends a
  child process.

`DISABLE_AUTOUPDATER` is checked by the unit tests and the stand-in only.
The job lifecycle and cleanup run on the stand-in (`tests/claude_stub/`).
Kills, takeovers, the deadline and a cancel run on both
([kill runs](../results/claude-code-kills.md), [limits](../results/claude-code-limits.md)).

## The limits

Two scripted sessions of the fake provider pass at a quarter of the memory,
process and CPU defaults. One runs each tool once, with orphaned processes;
one reads a 128,000-byte file 30 times. Each session's last step prints the
container's cgroup numbers. The rest of each default is for the build's tools.

`/tmp` is in memory, 128 MiB, and counts toward the container's memory. It has no setting. Output
that a command buffers there is cut once `/tmp` is full, so a test can look failed. Other output goes on.

A run passes with exit status 0, a result that is not an error, no tool call
that failed, no process refused by the `pids` limit and none killed for memory. Both
sessions pass three runs at the defaults and three at a quarter. A quarter
that fails in CI raises that default; the rule stays.

| Arch | Session | Limits | Memory peak | Anon | Processes | CPU time | Throttled periods |
|---|---|---|---|---|---|---|---|
| x86-64 | Tools | 1024 MiB, 256, 2 CPUs | 170 MiB | 159 to 161 MiB | 22 | 0.7 to 0.8 s | 0 |
| x86-64 | Tools | 256 MiB, 64, 0.5 CPU | 159 to 160 MiB | 135 to 137 MiB | 22 | 0.8 s | 14 to 16 |
| x86-64 | Long | 1024 MiB, 256, 2 CPUs | 249 to 259 MiB | 230 to 245 MiB | 13 | 1.7 to 1.9 s | 0 |
| x86-64 | Long | 256 MiB, 64, 0.5 CPU | 196 to 207 MiB | 183 to 189 MiB | 12 | 2.7 to 2.8 s | 53 to 54 |
| arm64 | Tools | 1024 MiB, 256, 2 CPUs | 183 to 190 MiB | 165 to 179 MiB | 22 | 0.8 to 1.3 s | 0 |
| arm64 | Tools | 256 MiB, 64, 0.5 CPU | 170 to 178 MiB | 166 to 168 MiB | 22 | 0.9 to 1.0 s | 16 to 17 |
| arm64 | Long | 1024 MiB, 256, 2 CPUs | 252 to 263 MiB | 224 to 240 MiB | 13 | 2.2 to 2.4 s | 0 |
| arm64 | Long | 256 MiB, 64, 0.5 CPU | 205 to 216 MiB | 177 to 187 MiB | 12 | 2.9 to 3.2 s | 55 to 61 |

Three runs each, CLI 2.1.332, every run passed, all at `21a1581`, on the branch
of [PR 392](https://github.com/sindredg/agent-runtime/pull/392). x86-64: CI run
47566118220 on 2026-12-05. arm64: one run on 2026-12-05, WSL2 with Docker Desktop
29.1.3. CI prints each run's own x86-64 numbers after the integration tests.

- The peak is higher at the defaults than at a quarter.
- At a quarter of the CPUs the sessions pass, throttled in about 15 to 60
  periods. At 2 CPUs no run was throttled.
- Not measured: a real model's context, and the build's own tools such as
  compilers and package managers.
