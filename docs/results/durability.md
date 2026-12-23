# Results: durability

The evidence for the durability guarantees and the step log, from the run at
`e2e5e97`. Its conditions are on the [Results](README.md) page. Outcomes with
a mechanism off are from `1f57ee4`, unless a line names another commit. The
mechanisms are in [Durability](../components/durability.md) and [Hash chain](../components/step-log-chain.md).

![Of 200 runs of the random-kill chaos test, 143 had the job taken over in the middle, 26 had a kill sent and no takeover needed, and in 31 no worker held the job at the kill time. All 200 jobs succeeded.](../diagrams/kill-outcomes.svg)

[Full-size diagram](../diagrams/kill-outcomes.svg)

## A job survives a worker stopping

Tested. `tests/chaos/test_kills.py`, 200 runs.

- In each run a job was submitted, and the worker holding it was killed with
  `docker kill` at a random time from a seed. 169 kills were sent.
- 200 of 200 jobs succeeded, each with the same final conversation as a job
  nobody interrupted. The provider was never asked an earlier turn again.
- 143 jobs were taken over in the middle, each once.
- At 31 kill times no worker held the job, before the claim or after the end.
- Every takeover followed a kill at 1.46 s or earlier. The runs with no
  takeover had kill times of 0.04 to 0.17 s or 1.37 s and later.
- One more run at each of the six failpoints a job without a summary
  passes, with the worker ending its own process: 6 of 6, each resumed with
  one takeover and one issue.
- Two calls in one response, `tests/chaos/test_two_calls.py`, at `2ada9c7`
  (PR 532's branch, local arm64 host, 3 workers, the fake provider, seed
  `20261218`): 50 of 50 jobs succeeded after 42 kills and 33 takeovers. No
  kill fell between the two calls.
- One more run of that job at each of four failpoints, one of them between the
  calls: the first call ran once, and the job opened one issue.

With the mechanism off: with resume switched off, so that the log is not
replayed, 13 of 20 short runs failed. In 7 the provider was asked turns 0, 1, 0,
1, 2. In 6 it was asked 0, 1, 2, 0, 1, 2, and one operation id opened two issues.
Entry `resume-off-random-kills`.

With a takeover rerunning every call of the response, entry
`replay-reruns-the-response` at `2ada9c7`, the three failpoint runs that stop
with a call open fail: the first call gets a second result. Stopped after
`create_issue` ran, the job also opened two issues for one operation id.

The failpoint runs with resume off, entry `resume-off`, at `11b6792` ([run](https://github.com/sindredg/agent-runtime/actions/runs/44808424822)):

| Failpoint | Outcome |
|---|---|
| After the tool's intent | Fails: the provider was asked turns 0, 1, 0, 1, 2 |
| After the tool ran, after its result | Fail: the same, and two issues for one operation id |
| After the claim, after the model request, mid-stream | Pass. The kill comes before any completed step, so starting over is the same as resuming. |

## An unsafe tool call does not run twice without approval

Tested, with accepted exceptions: a
[worker paused at the wrong instant](../limits.md#the-main-one-fencing-protects-the-database-not-the-outside-world),
and the [limits of tool calls](../tools/tool-execution.md#tool-calls).

- The 200 random kills and the six failpoint runs: no operation id has more
  than one issue in the tracker, and no approval was needed.
- Worker stopped after the tool ran: the check finds the issue and the
  result is recovered. The tool does not run again.
- Worker stopped after the intent: the check finds nothing and the call runs
  once more. One issue.
- One run with the tracker frozen, so the check gets no answer: the job
  waits in `needs_approval`. After the approval the tracker holds two issues
  for one approval.

Against a real tracker, Gitea in a container (`make lab`,
[Lab demo](../guides/lab-demo.md)): 2 of 2 cases. The worker stopped itself once
before the call and once after it, another took over, and Gitea held
exactly one issue.

With the mechanism off:

| Removed | Outcome |
|---|---|
| The intent write. Entry `intent-write-off-chaos`. | The two failpoint tests around the tool call fail. Stopped after the tool ran: two issues for one operation id. |
| The tools' own idempotency flags: every tool idempotent. Entry `every-tool-idempotent`. | Stopped after the tool ran: two issues for one operation id |
| The Gitea check, forced to "not done". Entry `gitea-check-not-done`. | Stopped after the call ran: two issues in Gitea |
| The marker line in the issue body. Entry `issue-marker-off`. | Two issues in Gitea in one case, an issue without its marker in the other |
| A check that cannot tell, treated as not done, at `11b6792` ([run](https://github.com/sindredg/agent-runtime/actions/runs/44808435953)). Entry `unknown-check-reruns`. | The job succeeded without waiting for a person. The test fails on `needs_approval`. |

## A stale worker cannot corrupt a job

Tested. `tests/chaos/test_stale_worker.py`.

- A worker waiting for a model answer was paused with `docker pause` for 45
  s under the default 30 s lease.
- Another worker took the job over after 29.8 s.
- The first was woken while the second was in the middle of the job. It
  wrote no step after the takeover, sent no further request to the provider
  and opened no issue. The job succeeded with one issue.

With the mechanism off: with the epoch check removed from the fence, the
woken worker wrote an `error` step with its old epoch after the takeover.
Entry `epoch-check-off`, last run at `f712da4`. Since [ADR 0057](../adr/0057-end-work-in-flight-at-the-lease-deadline.md)
the lease's deadline can end the waiting call first, and then this test passes without the fence ([#561](https://github.com/sindredg/agent-runtime/issues/561)).

At `0450f06`, the head of [PR 552](https://github.com/sindredg/agent-runtime/pull/552), which has that deadline, the
same edit failed the fence's integration test in `test_worker_lease.py`. 1 run, local.

## A job that crashes its worker does not loop forever

Tested. `tests/chaos/test_crash_loop.py`.

- A job whose tool ends the worker's process: `failed` after 5 takeovers,
  with 6 runs in the tool's own log, all of one operation id.

With the limit removed, the job was still running after 180 s and had been taken
over 29 times. Entry `takeover-cap-off` runs a [store test](switched-off.md#limits) instead.

## The step log cannot be changed without detection

Tested, with [stated limits](../components/step-log-chain.md#what-it-does-not-catch). Integration suite:
`test_step_log_chain.py`, `test_verify_command.py`, `test_roles.py`.

- The app role is refused UPDATE, DELETE and TRUNCATE on steps, and
  `DISABLE TRIGGER`, `DROP TABLE` and `session_replication_role`. The owner
  is refused the first three while the triggers are on.
- With the triggers off, the owner changed, deleted, reordered, inserted and
  rehashed steps, moved the head and cut the tail. Verify named each of the
  9 cases. The owner cutting the tail and setting the head back is not found.
- After the chaos run, `runtime verify --all` checked all 484 jobs: 0 mismatches.

With the mechanism off:

| Removed | Outcome |
|---|---|
| The refusal triggers. Entry `refusal-triggers-off`. | The owner's UPDATE, DELETE and TRUNCATE went through: 3 tests fail on their assertion. |
| The hash comparison in verify. Entry `chain-check-off`. | 15 tests fail. The 3 changes in place went unfound, and 4 more cases were flagged only by the order or head check. |

## Also tested

- **A graceful stop.** A worker stopped with `docker stop` (SIGTERM) handed
  its job back and ended in 0.8 s. The job finished on another worker with no
  takeover counted.
- **A kill during a sandboxed call.** The next worker removed the killed
  worker's container and asked a person only once the call's bound (40 s)
  had passed. After one approval the command ran again and the job
  succeeded.

With the mechanism off, at `11b6792`:

| Removed | Outcome |
|---|---|
| The hand-back on a stop ([run](https://github.com/sindredg/agent-runtime/actions/runs/44808467134)). Entry `stop-release-off`. | The job stayed `running`, with no other claim within 10 s. The test fails. |
| The removal and the wait after a takeover ([run](https://github.com/sindredg/agent-runtime/actions/runs/44808477135)). Entry `takeover-outlast-off`. | The killed worker's container was still running after the takeover. The test fails. |
