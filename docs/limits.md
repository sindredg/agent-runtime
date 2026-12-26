# Known limits

What the design accepts, what is not built, and known faults. Reasons: [ADRs](adr/).
The project is finished, and no fix is planned for the points below. Their issues are closed, and the limits still apply.

What a scope does not cover: [Scope](tools/scope.md#limits). For `claude_code` jobs:
[their limits](claude-code/claude-code-jobs.md#limits), [the model proxy's](claude-code/model-proxy.md#limits), [their skills'](claude-code/skills.md#limits),
[their runtime tools'](claude-code/runtime-tools.md#limits) and [the forge tools'](claude-code/forge-tools.md#limits).

## The main one: fencing protects the database, not the outside world

![Worker 1 passes its last check and is paused past its lease. Worker 2 takes the job over, waits out the call's bound, finds it not done and runs it again. Worker 1 wakes up, starts the call it had checked for and drops its result. The change was made twice. It needs no approval, so no person was asked.](diagrams/late-call.svg)

[Full-size diagram](diagrams/late-call.svg)

A worker that is paused right after its last check, for longer than its lease, can
still start that one tool or model call when it wakes. It drops the result, but the
tool ran. An idempotency key on the other side closes this.

A stale worker that makes a workspace has the same window: its rename replaces an
empty workspace the takeover made, or one the job's tools emptied, and the job's files written there
since are lost. One made after the job's end waits for the [sweep](components/workspace.md).

## Durability

- The worker's lease deadline is on its monotonic clock, the lease on the database clock. A suspended machine, or
  a database clock set forward, lets one check pass on a lease that is over. The write is still refused.
- The API host's clock sets a job's deadline, and the database clock judges it. A
  difference gives every job more or less time ([issue 510](https://github.com/sindredg/agent-runtime/issues/510)).
- A job fails at its sixth takeover, also when its workers were lost for reasons
  outside the job. The cap is a constant. Postgres out of reach across two renewals
  in a row, as little as one heartbeat, costs each running job one takeover and the
  call or command in flight ([ADR 0057](adr/0057-end-work-in-flight-at-the-lease-deadline.md)).
- With a heartbeat of half the lease or more, one failed renewal costs the same ([issue 553](https://github.com/sindredg/agent-runtime/issues/553)).
- A claim waits without limit for the answer to its own database write. If only that connection is dead, the lease is
  still renewed: no worker takes the job over, and neither a cancel nor the deadline ends it ([issue 666](https://github.com/sindredg/agent-runtime/issues/666)).
- A claim that ended 50 overdue or cancelled jobs waits a poll interval before the next, so a long run of
  them delays the jobs behind it ([issue 538](https://github.com/sindredg/agent-runtime/issues/538)).
- Workers share no limit on provider calls ([Backoff](components/backoff.md#limits)).
- The runtime calls Claude models only. The step log stores Anthropic's message
  shapes, so a second provider needs a new step format.
- In an `agent` job, a response cut off at `max_tokens`, or a refusal, fails the job.
- A step or a status change refused for good fails its job, also one a fixed database would let
  pass: a missing grant (class 42), a trigger (P0). A job whose end step is always refused
  never ends ([ADR 0055](adr/0055-read-a-refused-write-by-its-sqlstate.md#consequences)).
- A claim walks past at most 50 jobs. A job behind more refused end steps than the claims reach in a lease
  length (under 1,500 at the defaults) waits while they are refused ([issue 535](https://github.com/sindredg/agent-runtime/issues/535)).
- `fail_overdue` takes up to 50 overdue jobs a pass, in no order. Behind many that the database refuses to end, a parked job may never be
  ended ([issue 536](https://github.com/sindredg/agent-runtime/issues/536)). A worker passes over at most 10,000 refused jobs at a time and meets any others again.
- A claim can end jobs on its way to the one it takes. The worker removes the workspaces of
  ended `agent` jobs first, and slow removals can cost the new job its lease ([issue 539](https://github.com/sindredg/agent-runtime/issues/539)).
- A worker short of file descriptors or memory while it prepares a workspace fails the
  job, though the next claim could succeed ([issue 383](https://github.com/sindredg/agent-runtime/issues/383)).
- Without `SUMMARY_TRIGGER` an `agent` job that outgrows the model's context window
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

- [A test](../tests/integration/test_secret_canary.py) follows the provider key and the tracker token
  through an `agent` job. Not covered: a `claude_code` job, `FORGE_TOKEN`, a secret in a job's files
  or a tool's output, text written past the logger, the database password, `NOTIFY_URL`.
- The model proxy uses one HTTP client for all its jobs. A cookie the provider sets on one job's call would go
  out with another job's ([issue 664](https://github.com/sindredg/agent-runtime/issues/664)).
- A traceback in the worker's log can hold a database error's text, which can repeat
  part of a job's spec or a step ([issue 571](https://github.com/sindredg/agent-runtime/issues/571)).

## Halt and budget

- `token_budget` is not a hard bound ([Token budget](components/halt.md#token-budget)). A job can be
  taken over 5 times, and a [restore](guides/backup.md#limits) forgets the tokens spent and the
  cancels made after its backup.
- An `agent` job can make up to 37 calls that end in a counted provider error. A busy answer (429, 529) is
  not counted, and its waits have no cap ([Backoff](components/backoff.md#the-caps)). In a `claude_code` job the CLI
  retries, a 429 or 529 until the deadline unless told not to ([ADR 0063](adr/0063-hold-back-a-broken-model-answer.md)).
- A response whose step was refused is not counted when the count itself is refused,
  when the failure is refused too, when its usage cannot be read, or in a
  `claude_code` claim already ending.
- The bound assumes a token is never shorter than one byte. An `agent` job's budget and
  summary trigger count `input_tokens` and `output_tokens` only, and the runtime asks for
  no cache. The [model proxy](claude-code/model-proxy.md#the-budget) counts cache tokens too.
- When a worker with more tools continues a job, the bound's allowance of 1024 tokens has to
  cover their definitions.
- In an `agent` job, the [repeat stop](components/halt.md#a-job-that-repeats-itself) misses some loops, and
  stops a poll that sees the same answer 5 times ([ADR 0031](adr/0031-stop-a-job-that-repeats-one-call-with-the-same-result.md#consequences)).
- A halt waits for container removals and the fenced write that ends the job.
  A slow Docker daemon can push a cancel or a deadline past 5 s.
- A cancel answered 202 can still end `succeeded` or `failed` ([cancel responses](components/halt.md#what-the-cancel-route-answers)).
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
- The list and the status page show each job's error and open question's reason, both
  text a target can write. A listed id gives the job's spec and every step.
- One client can hold every [event stream](components/api.md#the-event-stream) place by not reading.
  The [HTTP limits](components/api.md#refusals) also count connections and body bytes per
  API instance. The byte budget excludes parsed values and temporary copies.

## Not built

- A stack with a worker for `claude_code` jobs ([what one needs](claude-code/claude-code-jobs.md#a-worker-that-runs-them), [issue 696](https://github.com/sindredg/agent-runtime/issues/696)).
  Outside the tests, such a job stays `queued` here and fails at its deadline.
- An idempotency key for `POST /jobs`: a repeated submit makes a second job ([issue 176](https://github.com/sindredg/agent-runtime/issues/176)).
- A check of the work before `succeeded` ([what a success tells you](README.md#what-a-successful-job-tells-you), [issue 159](https://github.com/sindredg/agent-runtime/issues/159)).
- Metrics and alarms ([issue 177](https://github.com/sindredg/agent-runtime/issues/177)), and traces.

## Images

- A Trivy scan on 2026-11-29 lists findings a rebuild fixes (`libzstd1` in the
  Debian-based images, Go's standard library in Postgres's `gosu`, with no TLS
  or network code, `libxml2` in the [lab's](guides/lab-demo.md) Gitea), and findings no release
  fixes yet, the worst in Postgres's `libxml2`. The coding agent's image came after the scan.
- The [weekly check](../.github/workflows/image-pins.yml) reports moved image tags and changes
  to the packaged CLI's npm stable tag. Pins move by hand. CI performs no image scan.
- On 2026-12-21 it found the pins of Postgres, Debian and the CLI behind (issues [635](https://github.com/sindredg/agent-runtime/issues/635),
  [636](https://github.com/sindredg/agent-runtime/issues/636), [637](https://github.com/sindredg/agent-runtime/issues/637)).
  The CLI's pin has moved since. The other two have not.
