# Testing

Twelve suites, each with its own needs. Nothing here calls a paid API except the contract test,
`make kills-claude`, `make long-job-claude`, `make claude-code-check-claude`, `make claude-code-delivery-claude` and a
switched-off entry of the Claude API, which are started by hand ([ADR 0020](../adr/0020-run-recorded-kill-and-api-runs-in-a-manual-workflow.md)).

```mermaid
flowchart LR
    U[tests/unit] --> N[nothing]
    I[tests/integration] --> S[make up:<br/>Postgres, api, worker, fakes]
    E[tests/escape] --> IMG[the sandbox and guard images,<br/>no stack]
    C[tests/chaos] --> CS[make chaos:<br/>three workers, 2 s lease,<br/>failure switches]
    L[tests/lab] --> LS[make lab:<br/>Gitea, two workers,<br/>a failpoint]
    R[tests/kills] --> RS[make kills:<br/>three workers, 6 s lease,<br/>a failpoint]
    R -.->|make kills-claude| KEY
    G[tests/long, tests/long_job] --> GS[make long, make long-job:<br/>two workers, no sandbox,<br/>a context window]
    G -.->|make long-job-claude| KEY
    T[tests/notify_timing] & K[tests/contract] & CC[tests/claude_code_keyed] & CK[tests/claude_code_kills] --> S
    K --> KEY[a Claude API key]
    CC -.->|make claude-code-check-claude| KEY
    D[tests/claude_code_delivery] --> DS[make claude-code-delivery:<br/>Gitea, two or more workers, all but one lost]
    D -.->|make claude-code-delivery-claude| KEY
```

## Suites

| Suite | Run with | Covers |
|---|---|---|
| `tests/unit` | `make test` | Each module by itself: replay, the decisions, budget, scope rules, settings, the CLI, the fakes, the access-review generator |
| `tests/integration` | `make up`, then `make integration` | The store on real Postgres, the worker against the fakes, the API over HTTP, the sandbox and `claude_code` jobs against Docker |
| `tests/escape` | `make escape` | Attempts to get out of the sandbox, and scoped calls against two targets |
| `tests/chaos` | `make chaos`, or `make chaos-cut` for the `cut` tests | Workers killed, paused, crashed or stopped while jobs run, and with `cut` the database or a lease lost for 90 s ([Results](../results/database-cut.md)) |
| `tests/lab` | `make lab` | A worker stopped in a call to Gitea, and the forge tools on it ([Lab demo](../guides/lab-demo.md)) |
| `tests/kills` | `make kills` | Killed workers, judged without a reference run ([Kill runs](kill-runs.md)) |
| `tests/long`, `tests/long_job` | `make long`, `make long-job` | A job longer than its context window, taken over at its summaries ([Long job](long-job.md)), or graded by its outcome ([Long-job grader](long-job-grader.md)) |
| `tests/notify_timing` | `make notify-timing` | The notification's timed run: each parked job's question reaches the fake receiver within 5 s |
| `tests/contract` | the Manual runs workflow | The fake provider against the Claude API ([The contract test](contract-test.md)) |
| `tests/claude_code_keyed` | `make claude-code-check` | One `claude_code` job, the rehearsal of [the keyed check](../guides/claude-api.md#the-check-of-a-claude_code-job) |
| `tests/claude_code_kills` | `make up`, then `make claude-code-kills`, or `make claude-code-cut` for the `cut` tests | `claude_code` jobs with workers killed or paused ([Results](../results/claude-code-kills.md)), or the database cut |
| `tests/claude_code_delivery` | [The image](claude-code-delivery.md#run-it), then `make claude-code-delivery` | One `claude_code` job that builds an app, loses one or more workers and opens one pull request on Gitea ([The delivery run](claude-code-delivery.md)) |

- The integration and chaos suites never mock Postgres. Integration tests run store and worker code
  as `runtime_app`, as the stack does, so a missing right fails a test. The owner builds and
  migrates the test databases ([Database roles](../components/database-roles.md)).
- They stop before the first test unless every worker is on the fake provider ([The Claude API](../guides/claude-api.md)).
  The kill runs stop unless every worker is on the provider they were started for.
- The chaos stack, and the switches that end a worker or slow a fake on purpose: [Failure switches](failure-switches.md).
- `make chaos`, `chaos-cut`, `kills`, `kills-claude`, `long`, `long-job` and `long-job-claude` replace the normal stack,
  and `make switched-off` takes it down: run `make up` afterwards. `make lab` puts it back itself.
- The suites with `claude_code` workers share one Docker project. Run one at a time.
- `CHAOS_RUNS` and `CHAOS_SEED` set the number and times of random kills, `CHAOS_NOTIFY_JOBS` the jobs of each notification run (20),
  and `NOTIFY_TIMING_JOBS` those of the timed run (50), whose recorded runs start from the Manual runs workflow.
- `CLAUDE_CODE_KILLS_RUNS`, `_POINT_RUNS`, `_STALE_RUNS` and `_SEED` set those of `make claude-code-kills` (20, 2, 3).
  A failed build or run keeps its workers' and the fakes' logs in `.claude-code-kills/`; CI uploads them.

## Continuous integration

[![Two runners with separate fake stacks report to the required Integration tests check.](../diagrams/ci-integration.svg)](../diagrams/ci-integration.svg)

One runner takes `test_claude_code_limits.py` and `test_forge_tools.py`. The other runs
the integration suite with those two files excluded. Both set `kernel.core_pattern=core`
so the sandbox test can detect a core dump. Locally, `make integration` runs the whole suite.

CI uses the fake provider and skips the contract test, timed run, keyed check, delivery run and `cut` tests.

Pull requests into main that change only `docs/` run lint and unit tests only.
Steps that run tests or the stack, or print logs or results, stop workflow commands.
Printers of stored text also escape command markers.

## Worker kill tests in CI

[![Random kills and the other worker tests run on separate fake stacks. Both must pass.](../diagrams/ci-kills.svg)](../diagrams/ci-kills.svg)

For `claude_code` jobs, one runner measures the kill window and runs all random kills.
The other runs the failpoint and paused-worker tests. Each uploads its own failure logs.
Locally, `make claude-code-kills` runs both groups together.

## Records a test trusts

A test that checks what happened outside a job does not read the job's own step log. It reads:

- The fake provider's request log: an answer's four token counts, headers from an allowlist without the key,
  and `x-claude-code-session-id` as `session_id`.
- The fake receiver's log, the fake tracker's or Gitea's issues, and the fake forge's branches and create requests.
  The fake provider and the fake forge log each sender's address.
- The `crash_worker` tool's log file, and a worker's container log.
- The records of a stand-in provider or tool, and Docker's list of containers.
- The Postgres log, and a canary file on the host in the escape suite.

## Must-fail runs

A check counts only if it can fail. Each tested guarantee has a run with its
mechanism switched off, which had to fail. The outcomes are in
[Results](../results/README.md).

| Switch | Effect |
|---|---|
| `ESCAPE_DOCKER_DEFAULTS=1` | The escape attempts run as root with Docker's default container settings |
| `ESCAPE_NO_RULES=1` | The scope tests run with a guard that has no rules |
| `make switched-off SWITCHED_OFF=<name>` | One entry of `scripts/switched_off.py`: edits, tests, a verdict per test ([ADR 0021](../adr/0021-run-switched-off-runs-from-a-reviewed-list.md)) |
| `make switched-off-rehearsal SWITCHED_OFF=<name>` | An entry of the Claude API on the fake provider, no key, not a result. Every step, or the long-job entry's control job only. |

Recorded switched-off runs start from the Manual runs workflow, from `main`.
One on the Claude API runs in a job with the key. It is judged [by its record](kill-runs.md#a-switched-off-run-on-the-claude-api),
or [by a control and an edited job](long-job-grader.md#on-the-claude-api).
Such a run does not start while the kept database holds a job that is not final.

`suite: switched-off-all` runs every entry of the fake provider from `main`, one job and one verdict each.
The names come from `main`'s list, and no job of that start holds a secret.

## The fakes

- The fake provider keeps the newest 10,000 requests. It picks a scenario by
  `model` and a turn by the assistant messages, counted on from a summary's
  `[turn N]` marker. A turn's ids carry that job-wide turn, so none repeats
  across windows: `msg_fake_<scenario>_<turn>`, `toolu_fake_<scenario>_<turn>_<block>`.
- A scenario with `turn_from: last_call` picks the turn after the last call
  id it issued, so an assistant message a client adds on resume moves nothing
  ([ADR 0041](../adr/0041-let-the-fake-pick-a-turn-by-its-last-call.md)).
  Messages with the role `system` hold text only and count for neither rule.
- It counts tokens as a quarter of the characters of JSON, at least 1: input
  from `system`, `tools` and `messages`, output from the answer's content.
  Output never passes `max_tokens`: a longer turn is cut, with that stop reason.
- A request over the scenario's `context_window` gets 400 before any turn is picked.
- A turn's `cache_read_tokens` and `cache_creation_tokens` (default 0) are reported and taken off `input_tokens`. A request whose turn has more than its input estimate gets 400.
- `PUT /_fake/busy` answers 429 or 529 for a time, for one model or all
  ([Backoff](../components/backoff.md)). `PUT /_fake/fault` fails N requests for one model in one named way,
  from the next one or after some that it lets through.
- A turn can hold a thinking block. The fake signs it and, as the API does, answers 400 when one comes back after a change to
  what was before it. [Its module](../../services/fake_provider/src/fake_provider/thinking.py) lists where it differs from the API.
- The fault `stale_thinking` refuses the thinking blocks of a request that would pass this check, even one over the window. They
  stay refused in that session and for that model until the fake signs them for another answer, also one that its client does not
  wait for, or until the faults are cleared.
- The fake tracker stores up to 100,000 issues in memory and never merges
  two. `FAKE_TRACKER_FIRST_ISSUE` sets its first number ([Settings](../guides/settings.md#api-cli-and-the-fakes)).

## Commands

| Command | What it does |
|---|---|
| `uv sync` | Create `.venv` from `uv.lock` |
| `uv run ruff check .` and `uv run ruff format --check .` | Lint and check formatting |
| `uv run mypy` | Type check (strict) |
| `uv run yamllint --strict .` | Lint YAML |
| `uv run pre-commit run --all-files` | Run every check above, plus JSON, SVG and Perl syntax (needs `perl`) and the limits of the Markdown pages |
| `uv run pre-commit install` | Run the checks above before each commit. It does not run tests. |
| `uv run alembic upgrade head --sql` | Print the schema's SQL from `migrations/`. Needs `DATABASE_URL` set, not a database. |
