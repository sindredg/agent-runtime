# Interrupted tool calls

A worker that takes a job over can find a `tool_intent` without a
`tool_result`. The log cannot tell whether the tool ran. The call is run
again only when that is known to be safe
([ADR 0005](../adr/0005-rerun-an-interrupted-tool-call-only-when-it-is-safe.md)).

## The decision

```mermaid
flowchart TD
    I[tool_intent without tool_result] --> D{A person denied<br/>the rerun?}
    D -->|yes| DR[Error result marked denied.<br/>The tool does not run.]
    D -->|no| A{A person approved<br/>the rerun?}
    A -->|yes| R[Run again under a new intent]
    A -->|no| ID{Idempotent, and<br/>needs no approval?}
    ID -->|yes| R
    ID -->|no| C{What does the<br/>tool's check say?}
    C -->|done| REC[Result from the check,<br/>marked recovered.<br/>The tool does not run.]
    C -->|not done| G{Does the tool<br/>need approval?}
    C -->|unknown, failed,<br/>or no check| ASK[approval_requested.<br/>The job waits in needs_approval.]
    G -->|no| R
    G -->|yes| ASK
```

The denial is checked in `worker/agent.py`, the rest in `worker/recovery.py`.

- An answer counts only for the question it names
  ([ADR 0012](../adr/0012-an-answer-names-its-question.md)). A denial from
  before answers named their question still counts for its call.
- An approval covers one run. If the approved run is interrupted, the
  decision is made again without it.
- A tool with no check, or one that needs approval, then asks a person
  again. `create_issue` asks its check first.
- The denied result says the call may or may not have run.
- A worker that does not have the tool runs the call again unless it was
  denied. That run only yields the "unknown tool" error result.

## Operation id

Every tool call of an `agent` job has an operation id: the job id and the
model's id for the call, joined by a colon. It is the same for every run of
the call, and the tool receives it. A `claude_code` job's [runtime tool call](../claude-code/runtime-tools.md#the-same-call-again)
is keyed by its content, and nobody is asked about it.

A tool declares whether it is `idempotent`, and may bring a `check` that asks
the system behind it whether the call already happened.

| Tool | Idempotent | Check |
|---|---|---|
| `read_file` | Yes | |
| `list_dir` | Yes | |
| `create_issue` | No | Asks the tracker for the issue of the operation id. On Gitea it lists the bot user's issues updated since 15 minutes before the intent ([ADR 0019](../adr/0019-find-a-gitea-issue-by-a-marker-line-not-by-search.md), [0054](../adr/0054-bound-the-gitea-lookup-by-the-calls-intent.md)). |
| `run_shell` | No | None: an interrupted command needs a person |
| `crash_worker` (failure tests only) | Yes, on purpose | |

The `create_issue` check answers done when the issue is found, not done on a
clear answer with none, and unknown on anything else. On Gitea the window
starts 15 minutes before the call's intent, by the database's clock; a Gitea
clock more than 5 minutes behind it answers unknown.

## Before the decision: a sandboxed call

The container of a sandboxed call can outlive its worker
([ADR 0008](../adr/0008-run-each-tool-call-in-its-own-container.md)). Its intent records `ends_within`:
the seconds after the intent by which the container has ended. See
[Sandbox](sandbox.md#time-bounds) for the sum, 60 s with the defaults.

```mermaid
sequenceDiagram
    participant W2 as worker 2
    participant K as Docker
    participant D as postgres
    W2->>K: remove the job's containers of earlier lease epochs
    loop until no time is left, by the database clock
        W2->>D: how long until the intent plus ends_within?
        Note over W2: waits that long on its own clock
    end
    Note over W2: decides as above
```

- The removal covers tool and guard containers on the worker's own Docker
  host whose epoch label is lower than its own or cannot be read.
- A worker removes them only when it offers the tool itself. A failed removal
  is logged, and the wait still applies.
- The wait is needed because a container on another host cannot be removed
  from here.
- The worker's own clock can run slower than the database clock. It asks
  again after each wait, so it never decides before the bound.
- A stop or a lost lease ends the wait, and nothing is decided. A cancel or
  the deadline ends it too, and the job ends `cancelled` or `failed`.

`ends_within` does not cover a worker that was paused before the start
request, one whose clock runs slower than the database's, or a Docker daemon
that acts on a request late. See [the limits of tool calls](tool-execution.md#tool-calls).

## Before the decision: a tool in the worker

A tool that is runtime code runs in a thread, and the thread goes on when
its worker loses the job without being killed. A request it sent can then
still arrive
([ADR 0025](../adr/0025-a-tool-in-the-worker-names-how-long-its-request-can-arrive.md)).

- `create_issue` gives the request that opens the issue one deadline of
  10 s, counted from before its intent is written. Past it the connection
  is reset. It names 12 s as `ends_within` in its intent.
- The worker that takes the job over waits that long after the intent, as
  above, before it asks the check. There is no container to remove.

## When `create_issue` gets no answer

`create_issue` uses the same lookup when its own request times out, the
connection breaks, the tracker answers with a 5xx, or the answer is not an
issue. A 4xx is a refusal and is reported as it is.

Each answer is asked uncompressed and read up to its bound: a list page
4 MiB, any other answer 128 KiB. An answer of another status than the one
wanted is not read.

One over its bound, sent compressed, or not whole within 10 s of its
request is not an issue; in the lookup it cannot tell, and logs `tracker
answer refused`.

A body over 65,536 bytes as JSON, each control character counted as 6, is
refused and nothing is sent. A page of 50 issues the tool opened then reads
(3.6 MB at most on Gitea 28.4.0). A longer page answers "cannot tell" in
every lookup that reaches it ([limits](tool-execution.md#tool-calls)).

| The lookup finds | The result |
|---|---|
| The issue | Says the issue was created |
| Nothing, or gets no clear answer | An error that says the issue may exist |

The model is then not told that a call failed which went through. The
result repeats the call's own title, cut after 256 characters.

The request that opens the issue, its whole answer included, has 10 s.
Each step of the lookup, a connect, a write or a wait for bytes of the
head or the body, has 10 s. A lookup answer must end within 10 s of its
request, looked at from its first body byte to the end of its stream.

A step that waits past 10 s cannot tell either, and logs no line. A
tracker that keeps sending head lines, each within 10 s, holds the lookup
with no limit on the whole ([limits](tool-execution.md#tool-calls)). A late
answer is never taken as an issue.

Resolving the tracker's name is outside all of these bounds ([issue 466](https://github.com/sindredg/agent-runtime/issues/466)).
