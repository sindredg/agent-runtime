# Results: switched-off runs from the list

Each entry of `scripts/switched_off.py` removes one mechanism, runs the tests
that guard it, and names the assertion each test must fail on
([ADR 0021](../adr/0021-run-switched-off-runs-from-a-reviewed-list.md)).
A test that ends any other way is red.

The list can also say that a test passes, with the reason:

- Three tests of `resume-off` kill the worker before any step is complete,
  so starting over is the same as resuming.
- One test of `long-replay-skips-summary` has no takeover, so no worker
  reads a log with a summary in it.
- One test of `replay-reruns-the-response` stops the worker after both calls
  of the response have their result, so no call is open.

At `f712da4` on `main`, one run tested all 62 fake entries at that revision.

```mermaid
flowchart LR
    S[one start,<br/>suite switched-off-all] --> N[62 entries of the<br/>fake provider, from main]
    N --> J[one job each:<br/>edit, stack, tests]
    J --> V[183 tests judged:<br/>179 failed on their assertion,<br/>4 passed as listed]
```

| | |
|---|---|
| Run | [46384832246](https://github.com/sindredg/agent-runtime/actions/runs/46384832246), 2026-11-30 |
| Commit | `f712da4` |
| Entries | 62 of 62 ended as the list says. 1 run each. |
| Tests | 183 of 183 ended as the list says: 179 failed on their named assertion, 4 passed as listed. |
| Provider | The fake provider. No job of the run holds a secret. |
| Where | GitHub-hosted `ubuntu-26.04` runners, one job per entry. The logs are public and kept 90 days. |

## The entries

| Entry | Mechanism switched off | Stack | Tests |
|---|---|---|---|
| `budget-off` | The check that the next call fits and the cut of max_tokens | Normal | 1 |
| `resume-off` | The replay of the step log on a claim | Chaos | 6 |
| `unknown-check-reruns` | Asking a person when a check cannot tell (ADR 0005) | Chaos | 1 |
| `claim-cancel-off` | The claim's cancel of a job whose cancel was requested | Normal | 1 |
| `overdue-timer-off` | The workers' timer that fails jobs waiting past their deadline | Normal | 1 |
| `stop-release-off` | The hand-back of a job when its worker is told to stop | Chaos | 1 |
| `takeover-outlast-off` | The removal of an earlier lease's container, and the wait, after a takeover | Chaos | 1 |
| `resume-off-random-kills` | The replay of the step log on a claim, with workers killed at random times | Chaos | 1 |
| `intent-write-off-chaos` | The step that records a tool call's intent before it runs | Chaos | 2 |
| `every-tool-idempotent` | The tools' own idempotency flags: every tool is treated as idempotent | Chaos | 1 |
| `epoch-check-off` | The lease epoch in the fence of a worker's writes | Chaos | 1 |
| `gitea-check-not-done` | The Gitea check of create_issue, which always says not done | Lab | 1 |
| `issue-marker-off` | The marker line with the operation id in the issue body | Lab | 2 |
| `refusal-triggers-off` | The triggers that refuse a change to the step log | Normal | 3 |
| `chain-check-off` | The comparison of each step's hash in verify | Normal | 15 |
| `budget-check-off` | The check that the next call fits the budget; the cut of max_tokens stays | Normal | 1 |
| `repeat-stop-off` | The stop of a job that repeats one call with the same result (ADR 0031) | Normal | 2 |
| `claim-deadline-off` | The claim's check of a job's deadline | Normal | 2 |
| `approval-gate-off` | The gate that asks a person before a tool call that needs approval | Normal | 14 |
| `approval-gate-off-chaos` | The gate that asks a person before a tool call, with workers killed | Chaos | 4 |
| `busy-answer-fails` | The wait on a busy answer: a 429 or 529 fails the job | Normal | 5 |
| `retry-after-ignored` | The floor that the provider's retry-after sets on a wait | None | 4 |
| `claim-ignores-not-before` | The claim's wait for a waiting job's not_before | Normal | 5 |
| `provider-error-fails` | The wait on a provider error that may pass: it fails the job | Normal | 21 |
| `provider-error-cap-off` | The caps on waits for a provider error, in a row and in the job | Normal | 6 |
| `stream-cut-off` | The cut of a command's output stream at the limit | Normal | 1 |
| `result-cut-off` | The cut of a tool result to its limit | Normal | 1 |
| `tool-timeout-off` | The timeout of a sandboxed command, in the runner and in the container | Normal | 2 |
| `halt-leaves-the-call-running` | The cancel of a running sandboxed command when its call ends early, as on a halt | Normal | 3 |
| `workspace-watcher-off` | The measurement of the workspace while a command runs | Normal | 3 |
| `workspace-precheck-off` | The measurement of the workspace before a command starts | None | 4 |
| `workspace-entry-cap-off` | The cap on the files and directories one walk counts | None | 2 |
| `workspace-walk-deadline-off` | The deadline of one walk of the workspace | None | 2 |
| `workspace-run-bound-off` | The part of a call's bound kept for the measurement | None | 1 |
| `workspace-timeout-off` | The time box of one measurement of the workspace | None | 1 |
| `workspace-stop-signal-off` | The signal that tells a walk to stop past its time box or on a cancel | None | 2 |
| `workspace-walk-stop-off` | A walk's check of the signal to stop | None | 1 |
| `takeover-wait-for-a-request-off` | The bound `create_issue` names for its request, which a takeover waits out | Normal | 2 |
| `create-deadline-off` | The one deadline of the request that opens an issue | None | 2 |
| `abortive-close-off` | The reset of a given-up request's connection | None | 1 |
| `notify-loop-off` | The loop in every worker that posts a parked job's question | Chaos | 3 |
| `notify-row-off` | The notification row the park writes with the job's move | Chaos | 3 |
| `tool-env-passed-on` | The tool container's environment, which holds nothing of the worker's | Normal | 1 |
| `long-trigger-off` | The summary trigger | Long | 1 |
| `long-replay-skips-summary` | Summary steps in a replayed log | Long | 3 |
| `long-summary-cut` | Half of the summary in a window's opening message | Long | 1 |
| `long-own-trigger` | The trigger the first request pinned | Long | 1 |
| `long-oversize-off` | The stop of a window that opens at the trigger | Long | 1 |
| `tool-result-parse` | A tool result kept as one string: replay parses its lines into blocks | None | 2 |
| `gate-from-text` | The approval gate: a call id in a user message counts as approved | Normal | 8 |
| `scope-from-text` | A call's scope from the spec alone: an address in a user message is added | Normal | 3 |
| `summary-split-blocks` | The summary as one text block: the window's opening message parses its lines | None | 1 |
| `guard-drop-uncounted` | The guard's count of the packets it drops outside the scope | Normal | 1 |
| `one-call-off` | The request for one tool call per response, and its check (ADR 0037) | None | 12 |
| `takeover-cap-off` | The cap on takeovers | Normal | 1 |
| `cancel-check-off` | The check that halts a running job once its cancel is requested | Normal | 2 |
| `deadline-timer-off` | The timer that halts a running job at its deadline | Normal | 2 |
| `walk-skip-off` | The skip of a directory removed or replaced during the walk | None | 3 |
| `list-dir-cuts-off` | Both cuts of a command's output, for `list_dir` | Normal | 1 |
| `notify-row-not-closed` | The close of a notification row once its question was delivered | Chaos | 1 |
| `deny-list-without-networks` | The runtime's own networks in the worker's deny list | Normal | 1 |
| `intent-write-off-kills` | The intent write, in the kill runs ([ADR 0039](../adr/0039-judge-the-intent-write-entry-of-the-kill-runs-by-its-duplicates.md)) | Kills | 1 |
| `replay-reruns-the-response` | The calls replay leaves open: a takeover runs every call of the last response again | Chaos | 4 |

`replay-reruns-the-response` joined the list after the run at `f712da4`. It
ran alone at `2ada9c7` (PR 532's branch, local arm64 host): 3 of 4 tests
failed on the per-call check and the fourth passed, as listed.

That entry uses only failpoints. A random kill seldom lands in the few
milliseconds in which a call of the response is open.

`worker-call-start-off` and `resume-off-two-calls` are configured.
Their recorded runs are pending.

`long-notices-dropped` runs on the Claude API, in a run of its own. At
`e2e5e97`, on `claude-sonnet-5-5`, it ended PASS: the control passed, and the
edited job failed on R7, R8 and R9
([run 46247578082](https://github.com/sindredg/agent-runtime/actions/runs/46247578082), [result](long-job-real-model.md)).

`intent-write-off-kills-claude`, the same entry as `intent-write-off-kills` on
`claude-haiku-5-5`, ended PASS at `cc20e88`: 5 stops, 5 jobs with two issues
for one call ([run 46527850393](https://github.com/sindredg/agent-runtime/actions/runs/46527850393), [result](kill-runs.md#with-the-intent-write-switched-off)).

## Earlier runs and outcomes

- At `e2e5e97` the 54 entries then on the list ended as listed, 171 of 171
  tests ([run 46255815491](https://github.com/sindredg/agent-runtime/actions/runs/46255815491), 2026-11-29).
- A run of `long-own-trigger` at `20a2582` did not count. The test stopped
  before the takeover: a killed worker was still listed as running
  ([issue 255](https://github.com/sindredg/agent-runtime/issues/255)). The
  harness now waits up to 10 s for killed workers to stop.
- At `a4022e9`, on `claude-haiku-5-5`, `long-notices-dropped` ended as a
  finding: the control job failed R7, so the edited job did not run
  ([run 46132784497](https://github.com/sindredg/agent-runtime/actions/runs/46132784497), [issue 243](https://github.com/sindredg/agent-runtime/issues/243)).
- With the bound off, at `fbb293f`, two workers and a stalled tracker ended
  with two issues for one call.
- With the environment passed on, at `7096a5c`, the secret test found the
  provider key and the tracker token in a tool result and in two answers of the API.
- `thinking-signature-changed`, on the Claude API, did not run here. It has [its own run](kill-runs.md#with-the-stored-signature-changed) at `5a5bfa6`.

## What this run does not show

- One run per entry. The entries on the chaos stack kill workers at random
  times, so a second run takes other paths.
- The takeover cap's chaos test ends in its wait for a final job, not on
  an assertion. Its entry runs the store test of the cap instead.
- The escape suite's two switches are environment variables of the suite,
  not entries ([sandbox](sandbox.md)).
- An entry shows that its tests can fail. It does not show that they catch
  every way the mechanism can break.
