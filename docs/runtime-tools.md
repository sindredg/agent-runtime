# Runtime tools

A `claude_code` job makes its outside changes through the runtime's tools,
such as `create_issue`. Each call is a pair of steps, and the same call
after a takeover does not run twice
([ADR 0051](adr/0051-offer-runtime-tools-on-the-model-port-keyed-by-content.md)).

![The CLI posts a call to the worker's route, which writes tool_intent, runs the tool, writes tool_result, then answers. After a takeover the same call gets the stored result, or the tool's check once the call's bound has passed.](diagrams/runtime-tools-call.svg)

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
- It gives up after 110 s, under the Bash tool's 120 s.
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
4. The body, up to 64 KiB within 30 s. It is parsed as the model proxy
   parses one, and must be an object the step log can store.
5. The key: SHA-256 of the name and the input, in a canonical JSON form.
   `operation_id` is the job's id and the key's first 32 hex digits.
6. One call per key at a time. A stored success is answered as it is.
7. Else the cap: a job makes 100 calls that write to the log, each
   `tool_intent` and each result from a check. A call past them gets a fixed error.
8. `tool_intent`, the tool in a thread, `tool_result`, each fenced. The
   answer goes out once the result is committed.

The call runs in a task the claim owns. A CLI that goes away loses the
answer, not the steps: the same call again gets it.

## The same call again

| What the log holds for the key | The answer |
|---|---|
| A result that is not an error | That result. The check is not asked. |
| An intent with no result, or an error result | After the call's `ends_within` from its intent, by the database clock: the tool's check |

The check's answer:

- **Done**: its result, as a `tool_result` with `recovered: true`.
- **Not done**: a new intent, and the tool runs.
- **Cannot tell**: a fixed error, "the check could not tell whether the call
  happened; nothing was sent". No step. Nobody is asked. It counts as a
  refusal, so a loop of them ends the claim.

The coding agent does not send an interrupted call again on its own: on a
resume it gets an error for it. The skill tells the model to send the same
input again, and a test pins that the result then comes from the log.

## Refusals

| Status | When | Counted |
|---|---|---|
| 401, 400, 503 | As for a model call: a token no claim holds, the claim's end | As there |
| 404 | An unknown path, or a name that is not a tool | Yes |
| 405 | `GET` for a call, or another method for the list | Yes |
| 400 | A header outside printable ASCII, or a body that is not a JSON object the log can store | Yes |
| 413, 408 | A body over 64 KiB, or not read within 30 s | Yes |
| 429 | A third tool call at once, with `retry-after: 1` | Yes |
| 200, `is_error` | The job's cap, or a check that cannot tell | Yes |

Counted refusals share the claim's cap of 100 with the model calls. Each
refusal logs `runtime tool call refused`, with the job, status and error
type, and nothing of the request.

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

The worker logs `runtime tool call answered` for each call, with where the
answer came from, and `runtime tool call checked` with the check's decision.

## Adding a tool

A Python package names a factory in the entry point group
`agent_runtime.tools`. The factory takes the worker's settings and returns
its tools. The runtime's own is `create_issue`, offered when the tracker is set.

A worker refuses to start on a factory that raises, a tool that runs in a
sandbox, a name another tool has, `list` (the CLI's word), or a name that
does not match, a tool without `ends_within`, and one that needs approval.
Only a worker whose `WORKER_KINDS` names `claude_code` loads them.

What a tool's author is trusted with:

- An entry point is the operator's code. Its factory gets the worker's whole
  environment, secrets included.
- A tool gets the workspace's path, which the job writes. It must read it
  without following links.
- The route does not enforce `input_schema`: the tool checks its input.
- `idempotent`, `ends_within` and the check are the tool's own claims.

## The tests

- `tests/unit/test_runtime_tools.py`: the route, the key, the repeat, the
  refusals and the registration, against a fake tool. The CLI: `test_runtime_tool_cli.py`.
- `tests/integration/test_runtime_tools.py`: the real image on the fake
  provider. One issue through the CLI, and its repeat; a worker stopped at
  each tool failpoint, with one issue after the takeover; a token of an
  ended claim gets 401.

## Limits

- Two calls with the same input are one. The key guards a retry; it does
  not limit calls: other input is another call.
- A check that cannot tell gets no person: the call fails, and the model
  can try again later.
- Every job of the worker gets every tool. A job cannot name its tools.
- A tool still running at the claim's end runs on in its thread. Its result
  is dropped; the next claim asks the check.
- "Not done" from a check, and the bound a tool names, are the tool's
  claims ([Known limits](limits.md#tool-calls)).
- The CLI reads the answer with a pattern, not a JSON parser. An answer
  other than the route's shape is a failure (exit 2).
