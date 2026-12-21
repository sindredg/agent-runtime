# Results: a `claude_code` job's budget, deadline and cancel

The evidence that a `claude_code` job spends at most its token budget, and
that its container is gone soon after its deadline or a cancel. How the
budget is kept is in [The model proxy](../claude-code/model-proxy.md#the-budget); how a
job ends, in [`claude_code` jobs](../claude-code/claude-code-jobs.md#how-it-ends).

![At the deadline the worker's halt removes the container and its guard. At least 2 s later the timeout in the container kills the agent. In one run each, either layer alone had it gone within 5 s; with the halt removed and the timeout 60 s late, it was still listed after 30 s.](../diagrams/claude-code-deadline.svg)

## The runs

| | |
|---|---|
| Commit | `d024d0f`, `main`'s CI run [50089080183](https://github.com/sindredg/agent-runtime/actions/runs/50089080183), 2026-12-17 |
| Runs | `tests/integration/test_claude_code_limits.py`: each line below 5 times, the held answer once. 21 passed. |
| Workers | 1, started by the test, on the real image of the coding agent. The held answer: 5 jobs at once on 5. |
| Provider | The fake provider |
| Where | A GitHub-hosted runner, `ubuntu-26.04`, x86-64 |

## The lines

- Over the budget: the fake's tokens within it and equal to `tokens_used`; none of the calls read after the refusal, at most 5, sent again with a changed `max_tokens`; the job failed.
- The deadline and a cancel: every container gone within 5 s, by a poller on the database clock.
- A worker killed mid-call: the next claim counts the call it never answered.
- An answer held 330 s, past the CLI's watchdog: one request, `is_error: false`.

## Switched off

Each mechanism removed, the test worker's image built from the changed code,
and the named test run once, at `d024d0f`. Docker Compose on one machine:
Linux aarch64 under WSL2, 8 CPUs, Docker 29.1.3. The fake provider; workers as
above. Each test passed again once restored.

| Removed | Test | What the test saw |
|---|---|---|
| The budget check: each call sent with the `max_tokens` it asked | Over the budget | 99,414 tokens spent against a budget of 60,000 |
| Cache tokens in a call's count | Over the budget | 99,414 tokens by the fake's count, 31,414 in `tokens_used` |
| The worker's halt at the deadline, and the container's `timeout` 60 s late | The deadline | The container still listed 30 s after the deadline |
| The worker's cancel watch | A cancel | The container still listed 30 s after the cancel |
| A call left unanswered, in the next claim's count | A worker killed mid-call | The next claim counted 0 tokens, not the call's reservation of 54,319 |
| The proxy's pings, and the setting that raises the agent's stream idle limit | The held answer | A job still running after 630 s |

The budget refusal's text changed to name `max_tokens`, alone, run 3 times: the
over-budget test failed in 2 and passed in 1. In each failure the coding agent
sent the refused call again with a smaller `max_tokens` (18,000 after 32,000).
It was refused as the claim ended, and never reached the provider.

At `795b7f4`, the head of [PR 417](https://github.com/sindredg/agent-runtime/pull/417),
on the same host, the same removal held in its one run, with the same coding
agent, 2.1.332. There the retry showed only with the claim's watch also
removed. Why one run in three holds is not established ([issue 525](https://github.com/sindredg/agent-runtime/issues/525)).

With the claim's watch on the budget refusal also removed, the test failed on
the same line in its one run. That shows nothing the text alone does not.

With one layer of two removed, each test passed, as it should, in one run:

- The deadline: with the halt removed, the `timeout` ends the container; with
  the `timeout` 60 s late, the halt does.
- The held answer: the pings alone, or the raised idle limit alone, keep the turn.

The unit tests catch each of 17 removals at `d024d0f`, among them how a budget refusal
ends the claim, how a failed run past the deadline is read, and the refusal's
log line.

## Limits

- The tokens are the fake provider's own count. The [input bound](../claude-code/model-proxy.md#the-budget)
  is not verified against the API, and the budget is not a [hard bound](../limits.md#halt-and-budget).
- The 5 s is what these runs saw. A slow Docker daemon can push a removal
  [past it](../limits.md#halt-and-budget).
