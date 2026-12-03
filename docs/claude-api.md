# The Claude API

The fake provider is the default. The Claude API takes its own command,
and only the [kill runs](kill-runs.md) and the
[long-job harness](long-job-grader.md#on-the-claude-api) start against it.

```mermaid
flowchart LR
    U[make up] --> F[worker on the fake provider]
    C[make up-claude] -->|adds docker-compose.claude.yml| A[worker on the Claude API]
    K[CLAUDE_API_KEY, CLAUDE_MODEL in .env] --> C
    F --> T[make integration, make chaos]
    A -->|refused before the first test| T
    KC[make kills-claude KILLS_MODEL=...] -->|adds docker-compose.claude.yml| KA[kill runs on the Claude API]
    K --> KC
    G[claude-api environment secret,<br/>Manual runs workflow] --> KC & LJ
    LJ[make long-job-claude LONG_JOB_MODEL=...] -->|adds docker-compose.claude.yml| LA[long-job harness on the Claude API]
```

- The stack reads `CLAUDE_API_KEY` through `docker-compose.claude.yml` only, so it can stay in `.env`.
  The long-job harness in mode `graded` also counts tokens with it, so that run needs it in the environment.
- Recorded runs get the key, and the long-job harness its private `LONG_JOB_SEED`, from the
  `claude-api` environment of the Manual runs workflow, from `main` only, after a reviewer
  approves ([ADR 0020](adr/0020-run-recorded-kill-and-api-runs-in-a-manual-workflow.md)).
- `CLAUDE_MODEL` defaults to `claude-haiku-5-5`. `make kills-claude` and `make long-job-claude` have none: they need `KILLS_MODEL` or `LONG_JOB_MODEL`.
- `make up-claude` ends by printing the worker's provider URL and model; a result from that stack names both.
- `make up-claude`, `make kills-claude` and `make long-job-claude` first start Postgres alone, without the key,
  and start no worker while it holds a job that is not final: a worker with the key would take it. `make clean` deletes it.

The stack's other settings are in [Settings](settings.md).
