# The Claude API

The fake provider is the default. The Claude API takes its own command,
and only the [kill runs](../testing/kill-runs.md), the
[long-job harness](../testing/long-job-grader.md#on-the-claude-api) and the
[check of a `claude_code` job](#the-check-of-a-claude_code-job) start against it.

```mermaid
flowchart LR
    U[make up] --> F[worker on the fake provider]
    C[make up-claude] -->|adds compose/docker-compose.claude.yml| A[worker on the Claude API]
    K[CLAUDE_API_KEY, CLAUDE_MODEL in .env] --> C
    F --> T[make integration, make chaos]
    A -->|refused before the first test| T
    KC[make kills-claude KILLS_MODEL=...] -->|adds compose/docker-compose.claude.yml| KA[kill runs on the Claude API]
    K --> KC
    G[claude-api environment secret,<br/>Manual runs workflow] --> KC & LJ & CC
    LJ[make long-job-claude LONG_JOB_MODEL=...] -->|adds compose/docker-compose.claude.yml| LA[long-job harness on the Claude API]
    CC[make claude-code-check-claude CLAUDE_CODE_CHECK_MODEL=...] -->|adds tests/claude_code_keyed/compose.claude.yml| CA[one claude_code job on the Claude API]
```

- The stack reads `CLAUDE_API_KEY` through `compose/docker-compose.claude.yml` only, so it can stay in `.env`.
  The long-job harness in mode `graded` also counts tokens with it, so that run needs it in the environment.
- Recorded runs get the key, and the long-job harness its private `LONG_JOB_SEED`, from the
  `claude-api` environment of the Manual runs workflow, from `main` only, after a reviewer
  approves ([ADR 0020](../adr/0020-run-recorded-kill-and-api-runs-in-a-manual-workflow.md)).
- `CLAUDE_MODEL` defaults to `claude-haiku-5-5`. `make kills-claude` and `make long-job-claude` have none: they need `KILLS_MODEL` or `LONG_JOB_MODEL`.
- `make up-claude` ends by printing the worker's provider URL and model; a result from that stack names both.
- `make up-claude`, `make kills-claude` and `make long-job-claude` first start Postgres alone, without the key,
  and start no worker while it holds a job that is not final: a worker with the key would take it. `make clean` deletes it.

## The check of a `claude_code` job

One `claude_code` job through a worker of its own and its [model proxy](../claude-code/model-proxy.md); only that worker gets the key.
`make claude-code-check` runs the same test on the fake provider, free. Each call prints its status and token counts.

- K1: at least one call answered, each a 200 naming the job's model; the worker refused none.
- K2: each answer's tokens equal its usage recomputed, their sum is `tokens_used`, within the budget of 300,000; none cut.
- K3: the job is final by its 600 s deadline (5 s after it for one that reaches it), its container and guard gone within 5 s of its end.
- One run is one job. At most the whole budget at the model's highest price: $0.75 on
  `claude-haiku-5-5`, $3.00 on `claude-sonnet-5-5`, the only two it takes. From `main` only, after approval.

The stack's other settings are in [Settings](settings.md).
