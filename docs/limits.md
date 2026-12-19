# Known limits

What the design accepts, and what is not built. Reasons: [ADRs](adr/). What a scope does not cover: [Scope](scope.md#limits). For `claude_code` jobs: [their limits](claude-code-jobs.md#limits), [the model proxy's](model-proxy.md#limits), [their skills'](skills.md#limits) and [their runtime tools'](runtime-tools.md#limits).

## The main one: fencing protects the database, not the outside world

```mermaid
sequenceDiagram
    participant W1 as worker 1
    participant D as postgres
    participant T as tracker
    participant W2 as worker 2
    W1->>W1: lease check passes
    Note over W1: paused for longer than its lease
    W2->>D: takes the job over
    W2->>T: the check says not done, so the call runs again
    Note over W1: wakes up
    W1->>T: starts the one call it had checked for
    W1->>D: result
    D-->>W1: refused
    Note over T: the change was made twice, and no person was asked
```

A worker that passes its lease check and is then paused for longer than its lease starts that one tool or model call when it wakes. Its result is refused, but the tool ran. An idempotency key on the other side closes this.

A stale worker that makes a workspace has the same window: its rename replaces an empty workspace the takeover made, or one the job's tools emptied. The job's files written there since are lost. One that starts after the job's end leaves a workspace for the cleanup of final jobs.

## Durability

- The worker's lease deadline is on its monotonic clock, the lease on the database clock. A suspended
  machine, or a database clock set forward, lets one check pass on a lease that is over. The write is still refused.
- A job fails at its sixth takeover, also when its workers were lost for reasons outside the job. The cap is a constant. Postgres out of reach across two renewals in a row, as little as one heartbeat, costs each running job one takeover and the call or command in flight ([ADR 0057](adr/0057-end-work-in-flight-at-the-lease-deadline.md)).
- Workers share no limit on provider calls ([Backoff](backoff.md#limits)).
- The runtime calls Claude models only, through one provider client. The step
  log stores Anthropic's message shapes, so a second provider needs a new step format.
- A response cut off at `max_tokens`, or a refusal, fails the job. It is not continued.
- A write refused for good fails its job, also one a fixed database would let pass: a missing grant (class 42), a trigger (P0). A job whose end step is always refused never ends ([ADR 0055](adr/0055-read-a-refused-write-by-its-sqlstate.md#consequences)).
- A claim walks past at most 50 jobs, then waits a poll interval. A job behind more refused end steps than the claims reach in a lease length (under 1,500 at the defaults) waits while they are refused. Past 10,000, `fail_overdue` can keep meeting the same ones: a parked job past its deadline behind them is not ended.
- Without `SUMMARY_TRIGGER` a job that outgrows the model's context window
  fails. With it, a summary can drop what a later step needs, and no older
  worker may run ([ADR 0033](adr/0033-summarise-a-long-conversation-as-a-step.md#consequences), [long jobs on a real model](results/long-job-real-model.md)).
- The stack is one host with one Postgres and one workspace volume, which all workers have to see. Losing the host or
  Postgres stops every job. A [backup](backup.md#limits) returns Postgres to its time only; no recovery objective is stated.
- A workspace left behind waits up to `SWEEP_INTERVAL_SECONDS` for the sweep, a `claude_code` job's for the sweep
  of a worker of that kind ([Cleanup](claude-code-jobs.md#cleanup)). A workspace root that no running worker mounts is not swept.

## Tool calls

- "Not done" from a tool's check is the tool author's claim, and so is the bound
  a tool names for its request. After a takeover `create_issue` waits 12 s for
  its request. One the tracker stores later still makes two ([ADR 0025](adr/0025-a-tool-in-the-worker-names-how-long-its-request-can-arrive.md)).
- On Gitea, the `create_issue` check misses an issue whose marker line a person edited or wrote below, and can be fooled.
  It trusts that the issue count Gitea sends with each page counts the list that page came from ([ADR 0019](adr/0019-find-a-gitea-issue-by-a-marker-line-not-by-search.md)).
- On Gitea, the lookup reads issues updated since 15 minutes before the intent. Over 1,000 of them, an older issue edited during the read, or a Gitea clock over 5 minutes behind answers "cannot tell". A clock over 15 minutes behind at the stamp, back within 5 minutes by the check, makes a second issue ([ADR 0054](adr/0054-bound-the-gitea-lookup-by-the-calls-intent.md)).
- On Gitea, a list page over 4 MiB makes every lookup that reaches it answer "cannot tell", while that issue is in a lookup's window. Nothing is sent twice. Only issues not opened under the body cap make one: any job's from before the cap, or edited since. Measured on Gitea 28.4.0 ([create_issue](interrupted-calls.md#when-create_issue-gets-no-answer)).
- The operation id protects a call the runtime runs again. In an `agent` job, a model told a call failed that asks again makes a new call with a new id. So does a job a [restore](backup.md#limits) resumes, for a call made after the backup.
- A `claude_code` job's [runtime tools](runtime-tools.md#limits) key a call by its content: the same input is one call. A check that cannot tell gets no person, and every job gets every tool. A push makes a new branch only, with no deletion, mode or link ([forge tools](forge-tools.md#limits)).
- A push holds at most 32 MiB of files and 1 MiB of paths, each file's and directory's whole path added up. 31.5 MiB of files raised the worker's peak memory by about 165 MiB on the fake forge; 0.94 MiB of paths in 9,808 files, 15 MiB more. A claim may run 2 tool calls at once; the worker has no memory limit in compose.
- The model proxy's 4 check processes can hold 3.5 GiB of data at once, 896 MiB each: a claim's 2 model calls and 2 runtime tool calls can fill them ([model proxy](model-proxy.md#one-call-in-order)).
- A tool in the worker process that is running when its worker loses the lease, or when its job is halted, runs to its end. Its result is dropped.
- `read_file`, `crash_worker` and the lookup of `create_issue` have no general timeout. One that outlasts the stop grace period is killed with its worker.
- A worker told to stop while it writes a `tool_intent` still runs the tool.
- A worker that takes over an interrupted call of a tool it does not offer
  stores "unknown tool". The call may have run. Give all workers the same tools.
- The wait before a decision about an interrupted sandboxed call assumes the
  worker was not paused before the start request, and that Docker does not
  act on a request late. A container that starts later can still be running.
- Text in a tool result, or brought back by a summary inside a user message,
  cannot change the scope, the approval gate or the step log. The goal is not
  protected: a model can follow the text. Fake provider only ([unit](../tests/unit/test_record_shaped_text.py), [stack](../tests/integration/test_record_shaped_text_in_stack.py)).

## Sandbox and scope

- A worker with the sandbox holds the Docker socket. Whoever controls it controls
  the host. Tool containers share the host's kernel.
- The [workspace limit](sandbox.md#workspace-size) is soft and misses some
  writes: one call can still fill the disk of the Docker volumes and Postgres.
- A command can also write to `/dev/shm` (counted against its memory) and
  `/dev/mqueue`. Neither outlives the call.
- A tool container whose removal failed, or was cut off when its worker exited,
  stays on the host stopped. One whose `create` was cut off is removed by name; if Docker
  creates it after that, it stays `created`, without running. The sweep removes no sandbox tool container.
- `read_file` checks paths and symlinks, not hard links; nothing built so far makes a
  hard link out of a workspace. A link swapped in after the path check is refused too.
- Before a workspace is removed, its directories get mode 700. A link swapped
  in during that walk is followed to the worker's own target, which gets it too.

## Secrets

- [A test](../tests/integration/test_secret_canary.py) follows the provider key
  and the tracker token through a job. Not covered: a secret in a job's files
  or a tool's output, text written past the logger, the database password, `NOTIFY_URL`.

## Halt and budget

- `token_budget` is not a hard bound. A model call that is cut off can be
  billed and is not counted. A job can be taken over 5 times, and can make
  up to 37 failed calls to a provider that errors ([Backoff](backoff.md#the-caps)). A [restore](backup.md#limits) forgets the tokens spent and the cancels made after its backup.
- A response whose step was refused is not counted when the count itself is refused, when the failure is refused too, when its usage cannot be read, or in a `claude_code` claim already ending.
- The bound counts tool results by their bytes, a token for each. A job with
  large tool results stops well before its budget is spent.
- The bound assumes a token is never shorter than one byte. The budget and the
  summary trigger count `input_tokens` and `output_tokens` only, not prompt
  cache reads or other names a provider reports. The runtime asks for no cache.
- A worker with more tools than the one before it relies on the 1024
  allowance to cover the difference in tool definitions.
- The [repeat stop](halt.md#a-job-that-repeats-itself) misses some loops, and
  stops a poll that sees the same answer 5 times ([ADR 0031](adr/0031-stop-a-job-that-repeats-one-call-with-the-same-result.md#consequences)).
- A halt waits for container removals and the fenced write that ends the job.
  A slow Docker daemon can push a cancel or a deadline past 5 s.
- A cancel answered 202 can still end `succeeded` or `failed` as the job ends. One whose step the database refuses answers 500 ([issue 528](https://github.com/sindredg/agent-runtime/issues/528)).
- The deadline timer reads the database clock once, then counts on the
  monotonic clock. A wall clock step while it waits moves the stop by as much.
- The 5 s a stop leaves around a sandboxed call is a margin, not a bound. A
  slow database can push a stop past `STOP_GRACE_SECONDS`.

## Approval

- The gate is per tool, not per call ([ADR 0011](adr/0011-ask-a-person-before-a-risky-tool-call.md#consequences)). The log records that a call was approved or denied, not by whom.
- A job that names no tool is asked only about an interrupted call that
  nobody can vouch for, such as an interrupted `run_shell` call.
- Entering a call's result by hand is not built: a wait ends by [an approval, a denial, a cancel or its deadline](approval.md#ending-the-wait).
- A question is posted at least once: a kill, a lost answer or a stall past
  the claim's 12 s repeats it. A worker posts one at a time, so a hanging
  receiver delays the rest by up to 10 s each. No authentication; a token in
  an `http` URL crosses the network in clear. Each park is one POST, not capped.

## API

- No authentication. Anyone who can reach the API can submit, list, approve,
  deny and cancel. That includes every local user and process of the host.
- The API and the fakes refuse a foreign `Host` and a change from another
  site's page. A local program sends any header and can use every fake.
- Postgres is published on `127.0.0.1` with default passwords for both roles. A
  local process can write jobs and steps directly, past the fence and the gate.
  The owner can rewrite the log, and the start check trusts the database's
  administrator ([what the roles do not protect](database-roles.md#what-this-does-not-protect)).
- Anyone who reaches the API can list every job, also on the status page, with its error and open
  question's reason, both text a target can write. A listed id gives the job's spec and every step.
- A request body over 72 MiB, or not in within 30 s, is refused ([API](api.md#refusals)).
- One client can hold every [event stream](api.md#the-event-stream) place by not reading. The count is per process; the API refuses to start more than one.

## Images

- A Trivy scan on 2026-11-29 lists findings a rebuild fixes (`libzstd1` in the
  Debian-based images, Go's standard library in Postgres's `gosu`, with no TLS
  or network code, `libxml2` in the [lab's](lab-demo.md) Gitea), and findings no release
  fixes yet, the worst in Postgres's `libxml2`. Those stay until one does.
- CI scans nothing. A [weekly check](../.github/workflows/image-pins.yml) fails when a tag moves
  past its pin (the pin is moved by hand); a new tag is not reported.
