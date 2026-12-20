# Known limits

What the design accepts, and what is not built. Reasons: [ADRs](adr/).
What a scope does not cover: [Scope](tools/scope.md#limits). For `claude_code` jobs:
[their limits](claude-code/claude-code-jobs.md#limits), [the model proxy's](claude-code/model-proxy.md#limits),
[their skills'](claude-code/skills.md#limits) and [their runtime tools'](claude-code/runtime-tools.md#limits).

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

A worker that passes its lease check and is then paused for longer than its lease
starts that one tool or model call when it wakes. Its result is refused, but the
tool ran. An idempotency key on the other side closes this.

A stale worker that makes a workspace has the same window: its rename replaces an
empty workspace the takeover made, or one the job's tools emptied. The job's files
written there since are lost. One that starts after the job's end leaves a
workspace for the cleanup of final jobs.

## Durability

- The worker's lease deadline is on its monotonic clock, the lease on the database clock.
  A suspended machine, or a database clock set forward, lets one check pass on a lease
  that is over. The write is still refused.
- A job fails at its sixth takeover, also when its workers were lost for reasons
  outside the job. The cap is a constant. Postgres out of reach across two renewals
  in a row, as little as one heartbeat, costs each running job one takeover and the
  call or command in flight ([ADR 0057](adr/0057-end-work-in-flight-at-the-lease-deadline.md)).
- Workers share no limit on provider calls ([Backoff](components/backoff.md#limits)).
- The runtime calls Claude models only, through one provider client. The step
  log stores Anthropic's message shapes, so a second provider needs a new step format.
- A response cut off at `max_tokens`, or a refusal, fails the job. It is not continued.
- A write refused for good fails its job, also one a fixed database would let pass:
  a missing grant (class 42), a trigger (P0). A job whose end step is always refused
  never ends ([ADR 0055](adr/0055-read-a-refused-write-by-its-sqlstate.md#consequences)).
- A claim walks past at most 50 jobs, then waits a poll interval. A job behind more
  refused end steps than the claims reach in a lease length (under 1,500 at the
  defaults) waits while they are refused. Past 10,000, `fail_overdue` can keep
  meeting the same ones: a parked job past its deadline behind them is not ended.
- Without `SUMMARY_TRIGGER` a job that outgrows the model's context window
  fails. With it, a summary can drop what a later step needs, and no older
  worker may run ([ADR 0033](adr/0033-summarise-a-long-conversation-as-a-step.md#consequences), [long jobs on a real model](results/long-job-real-model.md)).
- The stack is one host with one Postgres and one workspace volume, which all workers
  have to see. Losing the host or Postgres stops every job. A [backup](guides/backup.md#limits)
  returns Postgres to its time only; no recovery objective is stated.
- A workspace left behind waits up to `SWEEP_INTERVAL_SECONDS` for the sweep, a
  `claude_code` job's for the sweep of a worker of that kind ([Cleanup](claude-code/claude-code-jobs.md#cleanup)).
  A workspace root that no running worker mounts is not swept.

## Tool calls

What a tool call can still run twice, or run on: [Tools and sandbox](tools/tool-execution.md#tool-calls).

## Sandbox and scope

What a tool container can reach or leave: [Tools and sandbox](tools/tool-execution.md#sandbox-and-scope).

## Secrets

- [A test](../tests/integration/test_secret_canary.py) follows the provider key
  and the tracker token through a job. Not covered: a secret in a job's files
  or a tool's output, text written past the logger, the database password, `NOTIFY_URL`.

## Halt and budget

- `token_budget` is not a hard bound ([Token budget](components/halt.md#token-budget)). A job can be
  taken over 5 times, and can make up to 37 failed calls to a provider that errors
  ([Backoff](components/backoff.md#the-caps)). A [restore](guides/backup.md#limits) forgets the tokens
  spent and the cancels made after its backup.
- A response whose step was refused is not counted when the count itself is refused,
  when the failure is refused too, when its usage cannot be read, or in a
  `claude_code` claim already ending.
- The bound assumes a token is never shorter than one byte. The budget and the
  summary trigger count `input_tokens` and `output_tokens` only, not prompt
  cache reads or other names a provider reports. The runtime asks for no cache.
- A worker with more tools than the one before it relies on the 1024
  allowance to cover the difference in tool definitions.
- The [repeat stop](components/halt.md#a-job-that-repeats-itself) misses some loops, and
  stops a poll that sees the same answer 5 times ([ADR 0031](adr/0031-stop-a-job-that-repeats-one-call-with-the-same-result.md#consequences)).
- A halt waits for container removals and the fenced write that ends the job.
  A slow Docker daemon can push a cancel or a deadline past 5 s.
- A cancel answered 202 can still end `succeeded` or `failed` as the job ends.
  One whose step the database refuses answers 500 ([issue 528](https://github.com/sindredg/agent-runtime/issues/528)).
- The deadline timer reads the database clock once, then counts on the
  monotonic clock. A wall clock step while it waits moves the stop by as much.
- The 5 s a stop leaves around a sandboxed call is a margin, not a bound. A
  slow database can push a stop past `STOP_GRACE_SECONDS`.

## Approval

What the gate and its questions do not cover: [Approval](guides/approval.md#limits).

## API

- No authentication. Anyone who can reach the API can submit, list, approve,
  deny and cancel. That includes every local user and process of the host.
- The API and the fakes refuse a foreign `Host` and a change from another
  site's page. A local program sends any header and can use every fake.
- Postgres is published on `127.0.0.1` with default passwords for both roles. A
  local process can write jobs and steps directly, past the fence and the gate.
  The owner can rewrite the log, and the start check trusts the database's
  administrator ([what the roles do not protect](components/database-roles.md#what-this-does-not-protect)).
- Anyone who reaches the API can list every job, also on the status page, with its
  error and open question's reason, both text a target can write. A listed id gives
  the job's spec and every step.
- One client can hold every [event stream](components/api.md#the-event-stream) place by not reading.
  The [HTTP limits](components/api.md#refusals) also count connections and body bytes per
  API instance. The parser runs in a separate process for large JSON bodies.
  The byte budget excludes parsed values and temporary copies.

## Images

- A Trivy scan on 2026-11-29 lists findings a rebuild fixes (`libzstd1` in the
  Debian-based images, Go's standard library in Postgres's `gosu`, with no TLS
  or network code, `libxml2` in the [lab's](guides/lab-demo.md) Gitea), and findings no release
  fixes yet, the worst in Postgres's `libxml2`. Those stay until one does.
- CI scans nothing. A [weekly check](../.github/workflows/image-pins.yml) fails when a tag moves
  past its pin (the pin is moved by hand); a new tag is not reported.
