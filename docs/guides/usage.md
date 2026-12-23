# Running jobs

The CLI sends your job file to the [runtime API](../components/api.md) and prints the
job ID. Add `--follow` to read saved steps as the job runs.
Start the stack with the [quickstart](../../README.md#quickstart).

![The CLI posts the job and follows its event stream by ID. The verify command reads Postgres directly.](../diagrams/component-cli.svg)

[All components](../../README.md#how-it-works) · [Full-size diagram](../diagrams/component-cli.svg)

## Following a job

If an [approval](approval.md) is needed, the CLI prints the question and
exits. The job stays open.

![A followed job that succeeded gives exit 0, a failed or cancelled one exit 1. One in needs_approval prints its question and gives exit 3. After an answer, runtime logs follows it again. Exit 2 means the command failed. It does not stop a job it has submitted.](../diagrams/follow-exits.svg)

[Full-size diagram](../diagrams/follow-exits.svg)

## Commands

| Command | What it does |
|---|---|
| `runtime submit <file> [--follow]` | Posts the job file. With `--follow`, prints each step until the job stops. |
| `runtime list [--status S] [--limit N] [--before ID]` | Jobs newest first, one line each. A job that waits shows its question under it. |
| `runtime status <job id>` | The job's status and any pending question with its full input. `--json` prints the whole job. |
| `runtime logs <job id> [--follow]` | The job's steps, one short line each |
| `runtime answer <job id>` | A succeeded job's final answer, in full. A `claude_code` job's is cut at 1000 characters. |
| `runtime approve <job id> <question>` | Lets the call a question asks about run once |
| `runtime deny <job id> <question>` | Refuses that call. The model gets an error result and the job goes on. |
| `runtime cancel <job id>` | Cancels the job |
| `runtime verify <job id>... \| --all` | Checks the [hash chain](../components/step-log-chain.md) of the jobs' steps. Reads the database, not the API. |

Run them as `uv run runtime ...`. `RUNTIME_API_URL` says where the API is,
`RUNTIME_DATABASE_URL` where `verify` finds the database.

## Examples

| File | What the job does |
|---|---|
| `examples/hello.json` | Reads one file with `read_file` |
| `examples/shell.json` | Lists the workspace, reads a file with `cat` and writes a note, in the sandbox |
| `examples/ci-triage.json` | Reads a failed CI log and opens an issue in the fake tracker |
| `examples/approval.json` | The shell example with `"needs_approval": ["run_shell"]` |

The fake provider scripts the model's text. The tool calls and their results
are real. After the third example, `curl http://127.0.0.1:8002/issues` shows
the issue.

## A job that asks

```sh
uv run runtime submit examples/approval.json --follow
uv run runtime approve <job id> <question>
uv run runtime logs <job id> --follow
```

The first command stops when the job asks:

```text
needs_approval  tokens_used=1143
The job waits for a person to decide about a tool call.
  question: 7
  tool:     run_shell
  input:    {"command": "cat hello.txt && echo seen > note.txt && ls"}
  reason:   the job's spec asks for a person's approval before this tool runs
To let the call run: uv run runtime approve 01a1dc46-ae79-75d6-9dd9-070e7dc3e400 7
To refuse it:        uv run runtime deny 01a1dc46-ae79-75d6-9dd9-070e7dc3e400 7
```

- The question number is the `seq` of the question's step.
- The printed commands start with `uv run` when the CLI ran through it, so
  they work as copied.
- An answer to a question the job no longer waits on is refused and changes
  nothing.
- The `reason` says whether nothing has run yet, or a call was interrupted
  and may have run. See [Approval](approval.md#the-two-reasons-a-job-waits).
- A job nobody answers is failed at its deadline.
- `runtime list --status needs_approval` shows the jobs that wait, one page
  at a time, with their question. So does
  <http://127.0.0.1:8000/?status=needs_approval>, the [status page](../components/api.md#status-page).
- With `NOTIFY_URL` set, the question is also posted there
  ([Approval](approval.md#ask-answer-run)).

## Job files

`runtime submit` posts a JSON file. Only `prompt` is required. Any field not
listed here is refused.

| Field | Meaning |
|---|---|
| `kind` | `agent`, the default, or `claude_code` ([API](../components/api.md#refusals)). The stack runs no [worker for `claude_code`](../claude-code/claude-code-jobs.md#a-worker-that-runs-them): such a job waits, then fails at its deadline. |
| `prompt` | The first user message. Not empty. |
| `system` | System prompt. Not empty if given. |
| `model` | Model id, by default the worker's `MODEL`. With the fake provider it names a scenario. |
| `files` | Text files for the job's workspace: relative path to content. 8 MiB in total, paths included; at most 10,000 files and directories, 32 levels deep. |
| `scope` | What `run_shell` may reach on the network. Left out: no network. |
| `needs_approval` | Names of tools whose calls wait for a person, at most 100 |
| `skills` | `claude_code` only: 1 to 16 [skill folders](../claude-code/skills.md) the job runs with. `prompt` is their input. |
| `token_budget` | At least 1. Default: the API's `DEFAULT_TOKEN_BUDGET`. |
| `timeout_seconds` | 1 to 604800 (one week). Sets the job's deadline. |

- `files` paths are plain relative paths: no `..`, no `./`, no trailing `/`,
  and no path that is also a directory of another.
- `scope` is a list of targets, each `{"host": ..., "ports": [...]}`. See
  [Scope](../tools/scope.md#what-a-scope-can-hold).
- `needs_approval` adds to the tools whose own definition asks. See
  [Approval](approval.md#which-calls-are-asked-about).
- `token_budget` and the deadline are enforced as described in
  [Cancel, deadline and budget](../components/halt.md).
- The default of 1,000,000 tokens is too low for a `claude_code` job that builds a larger program. The
  [recorded converter builds](../results/app-delivery.md) used 2.0 to 4.1 million, cached input included.

## Tools

These are an `agent` job's. For a `claude_code` job see [Tools and sandbox](../tools/tool-execution.md#claude-code).

| Tool | Does | Offered when |
|---|---|---|
| `read_file` | Reads a text file of up to 64 KiB from the workspace | Always |
| `list_dir` | Lists a directory of the workspace, in a container | `SANDBOX_IMAGE` is set |
| `run_shell` | Runs a command with `/bin/sh` in the workspace, in a container | `SANDBOX_IMAGE` is set |
| `create_issue` | Opens an issue in the fake tracker or in Gitea, at `TRACKER_URL` | `TRACKER_URL` is set |

The stack sets both.

## Cancelling

`runtime cancel` cancels a job at once if no worker holds it. Otherwise its
worker normally stops it within a few seconds, unless the job ends first, and
asks Docker to kill a running tool command.

If the worker loses or releases the job before that, a later claim can still
cancel it. Once its deadline has passed, the deadline check can fail it first.
See [Halt](../components/halt.md#a-job-no-worker-holds).
