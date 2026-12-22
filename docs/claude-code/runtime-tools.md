# Runtime tools

A `claude_code` job makes its outside changes through the runtime's tools,
such as `create_issue`. Each call is a pair of steps, and the same call
after a takeover does not run twice
([ADR 0051](../adr/0051-offer-runtime-tools-on-the-model-port-keyed-by-content.md)).

![The CLI posts a call to the worker's route, which writes tool_intent, runs the tool, writes tool_result, then answers. After a takeover the same call gets the stored result, or the tool's check once the call's bound has passed.](../diagrams/runtime-tools-call.svg)

## How a job calls one

The job names the skill `runtime-tools` ([Skills](skills.md)). Its CLI runs
under `perl` from the Bash tool, with the claim's address and token from
the container's settings:

```sh
perl /etc/claude-code/.claude/skills/runtime-tools/runtime-tool.pl list
perl /etc/claude-code/.claude/skills/runtime-tools/runtime-tool.pl create_issue <<'EOF'
{"title": "Build fails on main", "body": "make exits 2"}
EOF
```

- It prints the result. Exit status 0 is a result, 1 an error result, 2 a
  refusal or a failed call, with the status on stderr.
- It gives up after 110 s, under the Bash tool's 120 s. A tool's
  `ends_within` is at most 100 s, so a repeat's wait ends first.
- It uses `perl-base` only: the image has no curl and no Python.

## The routes

The worker serves them on its [model proxy's](model-proxy.md) port, under
the claim's token.

| Route | Answer |
|---|---|
| `GET /v1/runtime/tools` | The tools, each with its name, description and input schema |
| `POST /v1/runtime/tools/<name>` | One call, with the tool's input as a JSON object. 200 with `content` and `is_error`. |

## One call

1. The token, then the claim's end: as for a [model call](model-proxy.md#refusals).
2. The name: a lower-case letter, then up to 63 lower-case letters, digits
   and underscores, and a tool the worker offers.
3. At most 2 tool calls at once per claim, apart from the model calls.
4. The body, up to 64 KiB within 30 s. It is parsed as the model proxy parses one, in its check
   processes, and must be an object the log can store. The claim's end cuts both waits.
5. The key: SHA-256 of the name and the input, in a canonical JSON form.
   `operation_id` is the job's id and the key's first 32 hex digits.
6. One call per key at a time. A stored success is answered as it is, 100
   times per claim over all keys. Past that the call gets a fixed error.
7. Else the cap: a job makes 100 calls that write to the log, each
   `tool_intent` and each result from a check. A call past them gets a fixed error.
8. `tool_intent`, the tool in a thread, `tool_result`, each fenced. The answer goes out once the result is
   committed. An intent still waiting behind another step at the claim's end is not written, and its tool does not run.
   One already on its way is followed by its tool, so that the next claim finds a result. A halt or a lost lease still prevents that.

A CLI that goes away loses the answer, not the steps: the same call again gets it.

## The same call again

| What the log holds for the key | The answer |
|---|---|
| A result that is not an error | That result. The check is not asked. |
| An intent with no result, or an error result | After the call's `ends_within` from its intent, by the database clock: the tool's check |

An idempotent tool runs again without a check. A tool with no check gets
the fixed error of "cannot tell". The check's answer:

- **Done**: its result, as a `tool_result` with `recovered: true`. At the
  job's cap, its result with no step, counted as a refusal.
- **Not done**: a new intent, and the tool runs.
- **Cannot tell**: a fixed error, "the check could not tell whether the call
  happened; nothing was sent". That holds for this repeat only: the first call may have been
  sent ([issue 444](https://github.com/sindredg/agent-runtime/issues/444)). No step, and nobody is asked.
  It counts as a refusal, so a loop of them ends the claim.
- A `create_issue` intent from before its fields were checked, with one besides `title` and `body`:
  its issue found, cannot tell; none found, the run refuses the input. Nothing is sent twice.

On a resume the coding agent gets an error for an interrupted call, and
does not send it again itself. The skill tells the model to send it again.

[Tested](../../tests/integration/test_runtime_tools.py) with a worker stopped at each of the three tool failpoints:
one issue, and the repeat gets its result. Once each at `35630c0`, on the fake provider and tracker
([CI run 50906474591](https://github.com/sindredg/agent-runtime/actions/runs/50906474591)). This route is not tried on Gitea.

## Refusals

| Status | When | Counted |
|---|---|---|
| 401, 400, 503 | As for a model call: a token no claim holds, the claim's end | As there |
| 503 | A claim that a call has failed, or refused for its budget | No |
| 404 | A path under the route that names no tool | Yes |
| 405 | `GET` for a call, or another method for the list | Yes |
| 400 | A header outside printable ASCII, or a body that is not a JSON object the log can store | Yes |
| 413, 408 | A body over 64 KiB, or not read within 30 s | Yes |
| 429 | A third tool call at once, with `retry-after: 1` | Yes |
| 200 | With `is_error`: the job's cap, the claim's cap on stored answers, a check that cannot tell. A found result at the cap, as it is ([above](#the-same-call-again)). | Yes |

Counted refusals share the claim's cap of 100 with the model calls. Each
logs `runtime tool call refused` with the job, status and error type only.

## What reaches the container

Only a tool's result, or one of the runtime's fixed texts. A tool that
raises answers "the tool failed"; its error goes to the worker's log. A
check's own text never reaches the container. A tool's error result is its
own text: `create_issue`'s names the tracker's HTTP status.

## The steps

| Step | Fields |
|---|---|
| `tool_intent` | `operation_id`, `name`, `input`, `ends_within` |
| `tool_result` | `operation_id`, `content`, `is_error`, and `truncated` or `recovered` when set |

A result logs `runtime tool call answered` with its source: a run, the log or a check.

## Adding a tool

A Python package names a factory in the entry point group
`agent_runtime.tools`. The factory takes the worker's environment and returns
its tools. The runtime's own is `create_issue`, offered when the tracker is set.
`push` and `open_pull_request` come from `packages/forge_tools`: [Forge tools](forge-tools.md).

A worker refuses to start on a factory that raises, a sandbox tool, a name
another tool has, `list` (the CLI's word), or a name that does not match,
a tool without `ends_within` or with one over 100 s, and one that needs
approval. Only a worker whose `WORKER_KINDS` names `claude_code` loads them.

What a tool's author is trusted with:

- An entry point is the operator's code, and every installed one is offered:
  there is no allowlist. Its factory gets the worker's whole environment.
- A tool gets the workspace's path, which the job writes. It must read it
  without following links.
- The route does not enforce `input_schema`: the tool checks its input. A
  field it ignores must be refused: the key counts it, so a second call runs.
- `idempotent`, `ends_within` and the check's answer are the tool's own claims
  ([Tool calls](../tools/tool-execution.md#tool-calls)).

## Limits

- Two calls with the same input are one. The key guards a retry; it does
  not limit calls: other input is another call.
- Every job of the worker gets every tool. A job cannot name its tools.
- `create_issue` posts any text the job gives under the worker's tracker
  token: up to 100 issues per job, with no limit per worker. Its readers
  should treat that text as untrusted.
- A tool runs on in its thread when the job is halted, the lease is lost, or the container has been gone for
  10 s. It can finish its change outside. Its result is dropped; the next claim asks the check.
