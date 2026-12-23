# The Claude API

The fake provider is the default. The Claude API takes its own command, and only these start against it:
the [kill runs](../testing/kill-runs.md), a [switched-off entry of its own](../testing/kill-runs.md#a-switched-off-run-on-the-claude-api), the [long-job harness](../testing/long-job-grader.md#on-the-claude-api), the
[check of a `claude_code` job](#the-check-of-a-claude_code-job), the [delivery run](../testing/claude-code-delivery.md) and the
[run without the runtime](../testing/claude-code-alone.md). The [contract test](../testing/contract-test.md) calls it from the host.

![make up uses the fake provider and needs no key. Six make targets put a worker on the Claude API, claude-code-alone-claude only a gateway. Calls there cost money. up-claude, kills-claude, switched-off and long-job-claude take the key from .env or the shell, the other three and a graded long job only from the shell.](../diagrams/claude-api-commands.svg)

[Full-size diagram](../diagrams/claude-api-commands.svg)

- The stack reads `CLAUDE_API_KEY` through `compose/docker-compose.claude.yml` only, so it can stay in `.env`.
  The long-job harness in mode `graded` also counts tokens with it, so that run needs it in the environment.
- The check and the delivery run start workers of their own.
  `tests/claude_code_keyed/compose.claude.yml` puts these on the Claude API, with the key.
  The delivery run adds `tests/claude_code_delivery/compose.delivery.yml` on either provider.
- The run without the runtime has no worker. Its gateway gets the key, by `tests/claude_code_alone/compose.alone.yml`.
- Recorded runs get the key, and the long-job harness its private `LONG_JOB_SEED`, from the
  `claude-api` environment of the Manual runs workflow, from `main` only, after a reviewer
  approves ([ADR 0020](../adr/0020-run-recorded-kill-and-api-runs-in-a-manual-workflow.md)).
- `CLAUDE_MODEL` defaults to `claude-haiku-5-5`. `make kills-claude` and `make long-job-claude` have none: they need `KILLS_MODEL` or `LONG_JOB_MODEL`.
  `make claude-code-check-claude`, `make claude-code-delivery-claude` and `make claude-code-alone-claude` need `CLAUDE_CODE_CHECK_MODEL`.
- `make up-claude` ends by printing the worker's provider URL and model; a result from that stack names both.
- `make up-claude`, `make kills-claude` and `make long-job-claude` first start Postgres alone, without the key,
  and start no worker while it holds a job that is not final: a worker with the key would take it. `make clean` deletes it.

## The check of a `claude_code` job

The check runs one job through its own worker and [model proxy](../claude-code/model-proxy.md).
`make claude-code-check` uses the fake for free. On the API, the host shell, make,
uv, pytest and Docker Compose see the key. Of the containers, only the test
worker gets it.

- K1 requires at least one answer, all with status 200 and the job's model.
  It checks for `model call refused` lines for the job in the [worker logs](../claude-code/model-proxy.md#refusals).
- K2 compares each answer's input, including cache writes and reads, with its request's `input_bound`.
  Usage must match the step counts and sum to `tokens_used` within 300,000 tokens, with no cut.
  The fake's total must agree and include cache usage. Only the API allows missing cache coverage.
- K3 checks the 600 s deadline (5 s extra for a job reaching it). It must see the container and
  its guard, then see both gone within 5 s of the first look that finds the job ended.
- K4 reports observations. A requested Write of `hello.txt` does not prove the file was written.

It ran once on the API: [run 48140097443](https://github.com/sindredg/agent-runtime/actions/runs/48140097443) at `3019b1e`, two calls on
`claude-haiku-5-5`. K1 to K3 passed as they were then: K2 did not yet compare the input with `input_bound`.
Not covered: another model, and the proxy's changes since, such as the [beta filter](../adr/0062-filter-model-beta-features.md).

The [token budget](../claude-code/model-proxy.md#the-budget) depends on unverified assumptions about how the provider
counts input. K2 checks reported usage after the call. Neither caps the bill.
For 300,000 tokens, example rates of $2.50 and $10 per million give $0.75 and
$3.00 respectively. Check current rates and any extra charges before a run.

Use `claude-haiku-5-5` or `claude-sonnet-5-5` with the [default local database](settings.md)
and `/var/run/docker.sock`. Export `CLAUDE_API_KEY` for this check. It skips
environment files. Build `CLAUDE_CODE_TEST_IMAGE` first and leave
`CLAUDE_CODE_WORKER_IMAGE` unset.

The keyed recipe tries to remove the test project after pytest exits. If it
prints `Coding test cleanup failed`, or the whole session dies, the test worker
can stay with the key in its environment. `make down` and `make clean` leave
it. Run this once Docker answers, and before another check:

```sh
uv run --frozen --no-env-file python tests/claude_code_project.py cleanup
```

This removes the local test workers and their labelled volumes. Unlabelled
volumes and guards with no identifiable test job stay in place.

Run one `claude_code` suite at a time on a Docker daemon, this check included. They share one Compose project,
so one suite's cleanup removes another's workers and volumes. The database and the volumes are new for each.
