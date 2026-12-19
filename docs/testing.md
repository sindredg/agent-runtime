# Testing

Eleven suites, each with its own needs. Nothing here calls a paid API except the contract test,
`make kills-claude`, `make long-job-claude`, `make claude-code-check-claude` and a
switched-off entry of the Claude API, which are started by hand ([ADR 0020](adr/0020-run-recorded-kill-and-api-runs-in-a-manual-workflow.md)).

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
```

## Suites

| Suite | Run with | Covers |
|---|---|---|
| `tests/unit` | `make test` | Each module by itself: replay, the decisions, budget, scope rules, settings, the CLI, the fakes, the access-review generator |
| `tests/integration` | `make up`, then `make integration` | The store on real Postgres, the worker against the fakes, the API over HTTP, the sandbox and `claude_code` jobs against Docker |
| `tests/escape` | `make escape` | Attempts to get out of the sandbox, and scoped calls against two targets |
| `tests/chaos` | `make chaos`, or `make chaos-cut` for the `cut` tests | Workers that are killed, paused, crashed or stopped while jobs run. `cut`: the database or a lease lost for 90 s ([Results](results/database-cut.md)). |
| `tests/lab` | `make lab` | A worker stopped in a call to Gitea, and the forge tools on it ([Lab demo](lab-demo.md)) |
| `tests/kills` | `make kills` | Killed workers, judged without a reference run ([Kill runs](kill-runs.md)) |
| `tests/long`, `tests/long_job` | `make long`, `make long-job` | A job longer than its context window, taken over at its summaries ([Long job](long-job.md)), or graded by its outcome ([Long-job grader](long-job-grader.md)) |
| `tests/notify_timing` | `make notify-timing` | G12's timed run: each parked job's question reaches the fake receiver within 5 s |
| `tests/contract` | the Manual runs workflow | The fake provider against the Claude API ([The contract test](contract-test.md)) |
| `tests/claude_code_keyed` | `make claude-code-check` | One `claude_code` job, the rehearsal of [the keyed check](claude-api.md#the-check-of-a-claude_code-job) |
| `tests/claude_code_kills` | `make up`, then `make claude-code-kills`, or `make claude-code-cut` for the `cut` tests | `claude_code` jobs with workers killed or paused ([Results](results/claude-code-kills.md)), or the database cut |

- The integration and chaos suites never mock Postgres. Integration tests run store and worker code
  as `runtime_app`, as the stack does, so a missing right fails a test. The owner builds and
  migrates the test databases ([Database roles](database-roles.md)).
- They stop before the first test unless every worker is on the fake provider ([The Claude API](claude-api.md)).
  The kill runs stop unless every worker is on the provider they were started for.
- `make chaos`, `make chaos-cut`, `make kills` and `make long` replace the normal stack: run `make up` afterwards. `make lab` puts it back itself.
- `CHAOS_RUNS` and `CHAOS_SEED` set the number and times of random kills, `CHAOS_NOTIFY_JOBS` the jobs of each G12 run (20),
  and `NOTIFY_TIMING_JOBS` those of the timed run (50), whose recorded runs start from the Manual runs workflow.
- `CLAUDE_CODE_KILLS_RUNS`, `_POINT_RUNS`, `_STALE_RUNS` and `_SEED` set those of `make claude-code-kills` (20, 2, 3).
  A failed build or run keeps its workers' and the fakes' logs in `.claude-code-kills/`; CI uploads them.
- CI runs every suite above on the fake provider but the contract test, the timed run, the keyed check and the `cut` tests;
  a docs-only pull request into main runs lint and unit tests only. The integration job sets `kernel.core_pattern=core`: a sandbox test needs a core dump flagged.
- A workflow step that runs tests or the stack, or prints service logs or results, stops workflow
  commands while it runs. Printers of stored text also escape command markers.

## Records a test trusts

A test that checks what happened outside a job does not read the job's own step log. It reads:

- The request logs of the fake provider (an answer's four token counts, headers from an allowlist without the key,
  `x-claude-code-session-id` as `session_id`) and the fake receiver, the fake tracker's or Gitea's issues,
  and the fake forge's branches and create requests. Both fakes log each sender's address.
- The `crash_worker` tool's log file, and a worker's container log.
- The records of a stand-in provider or tool, and Docker's list of containers.
- The Postgres log, and a canary file on the host in the escape suite.

## Must-fail runs

A check counts only if it can fail. Each tested guarantee has a run with its
mechanism switched off, which had to fail. The outcomes are in
[Results](results/README.md).

| Switch | Effect |
|---|---|
| `ESCAPE_DOCKER_DEFAULTS=1` | The escape attempts run as root with Docker's default container settings |
| `ESCAPE_NO_RULES=1` | The scope tests run with a guard that has no rules |
| `make switched-off SWITCHED_OFF=<name>` | One entry of `scripts/switched_off.py`: edits, tests, a verdict per test ([ADR 0021](adr/0021-run-switched-off-runs-from-a-reviewed-list.md)). It ends with the files back and a started stack down, its image removed. |
| `make switched-off-rehearsal SWITCHED_OFF=<name>` | An entry of the Claude API on the fake provider, no key, not a result. Every step, or the long-job entry's control job only. |

Recorded switched-off runs start from the Manual runs workflow, from `main`.
One on the Claude API runs in a job with the key, and is
[judged by its record](kill-runs.md#a-switched-off-run-on-the-claude-api) ([ADR 0022](adr/0022-run-switched-off-entries-on-the-claude-api-from-the-list.md), [0039](adr/0039-judge-the-intent-write-entry-of-the-kill-runs-by-its-duplicates.md)),
or by a control and an edited job ([ADR 0034](adr/0034-judge-a-keyed-long-job-entry-by-a-control-and-an-edited-job.md), [0036](adr/0036-judge-a-leak-first-and-require-the-edited-job-to-finish.md)).
Such a run does not start while the kept database holds a job that is not final.

`suite: switched-off-all` runs every entry of the fake provider from `main`, one job and one verdict each.
The names come from `main`'s list, and no job of that start holds a secret.

## Failure switches

These exist for the failure suites and the runtime tools' failover test, and do nothing unless switched on.

| Switch | Effect |
|---|---|
| `FAILPOINT` | Names a point at which the worker ends its own process with exit status 137 |
| `FAILPOINT_TOOL` | Limits the three tool failpoints to calls of one tool |
| `FAILPOINT_SUMMARY=1` | Limits `after_model_request` to a summary request |
| `CHAOS_TOOLS=1` | Offers the `crash_worker` tool, which logs a line and then ends the process |
| `KEEP_OLDER_CONTAINERS=1` | Neither a newer claim nor the sweep removes an older claim's `claude_code` container of a job that is not final ([Cleanup](claude-code-jobs.md#cleanup)) |
| `delay_seconds` in a scenario turn or summary | The fake provider waits that long inside the stream, up to 900 s |

- The seven failpoints: `after_claim`, `after_model_request`, `mid_stream`,
  `after_tool_intent`, `after_tool_ran`, `after_tool_result`, `after_summary`.
  A `claude_code` job passes five: `after_claim`, `after_model_request` in the model proxy
  before upstream, and the three tool points in a [runtime tool](runtime-tools.md) call.
- A failpoint fires only on a job with `takeovers` 0, so the worker that
  takes the job over gets past it. `after_summary` fires at the job's first
  stored summary instead ([Long job](long-job.md#the-two-stops)).

`docker-compose.chaos.yml` sets up the chaos stack:

| Setting | Value |
|---|---|
| Workers | Three, restarted when they end themselves |
| Lease | 2 s, renewed every 0.5 s, poll 0.2 s. The failpoint tests use 6 s and 2 s. |
| Sandbox timeout | 10 s, so a takeover during a sandboxed call waits 40 s, not 60 s |
| `CHAOS_LOG_DIR` | `/chaos` in the worker, mounted from `./.chaos` on the host |

The tests that pause or stop a worker use the default 30 s lease, the `cut` tests also a 180 s sandbox timeout.
Each chaos test writes its result to `.chaos/results.jsonl` with a `verdict`: `passed`, `failed`, or `void` when the clock was set.

## The fakes

- The fake provider keeps the newest 10,000 requests. It picks a scenario by
  `model` and a turn by the assistant messages, counted on from a summary's
  `[turn N]` marker. A turn's ids carry that job-wide turn, so none repeats
  across windows: `msg_fake_<scenario>_<turn>`, `toolu_fake_<scenario>_<turn>_<block>`.
- A scenario with `turn_from: last_call` picks the turn after the last call
  id it issued, so an assistant message a client adds on resume moves nothing
  ([ADR 0041](adr/0041-let-the-fake-pick-a-turn-by-its-last-call.md)).
  Messages with the role `system` hold text only and count for neither rule.
- It counts tokens as a quarter of the characters of JSON, at least 1: input
  from `system`, `tools` and `messages`, output from the answer's content.
  Output never passes `max_tokens`: a longer turn is cut, with that stop reason.
- A request over the scenario's `context_window` gets 400 before any turn is picked.
- A turn's `cache_read_tokens` and `cache_creation_tokens` (default 0) are reported and taken off `input_tokens`. A request whose turn has more than its input estimate gets 400.
- `PUT /_fake/busy` answers 429 or 529 for a time, for one model or all
  ([Backoff](backoff.md)). `PUT /_fake/fault` fails the next N requests for one model in one named way.
- The fake tracker stores up to 100,000 issues in memory and never merges
  two. `FAKE_TRACKER_FIRST_ISSUE` sets its first number ([Settings](settings.md#api-cli-and-the-fakes)).

## Commands

| Command | What it does |
|---|---|
| `uv sync` | Create `.venv` from `uv.lock` |
| `uv run ruff check .` and `uv run ruff format --check .` | Lint and check formatting |
| `uv run mypy` | Type check (strict) |
| `uv run yamllint --strict .` | Lint YAML |
| `uv run pre-commit run --all-files` | Run every check above, plus JSON syntax, SVG syntax and the limits of the Markdown pages |
| `uv run pre-commit install` | Run the checks above before each commit. It does not run tests. |
| `uv run alembic upgrade head --sql` | Print the schema's SQL from `migrations/`. Needs `DATABASE_URL` set, not a database. |
