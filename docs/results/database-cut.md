# Results: a worker that loses its database or its lease

The evidence that a worker cut off from Postgres, or paused past its lease,
starts nothing new and ends what it has in flight. How the lease's deadline
ends the work is in [ADR 0057](../adr/0057-end-work-in-flight-at-the-lease-deadline.md)
and [Halt](../halt.md#a-lost-lease).

![Every renewal fails: at the deadline, 30 s after the last renewal that succeeded, the wait on the lease returns and the model call or command ends, inside the 60 s line. One renewal fails and the next succeeds: the deadline moves, and nothing ends.](../diagrams/lease-deadline.svg)

## The pass line

Fixed before the runs, in `tests/database_cut.py`. A new action is a model
call, a container start or a forge request whose step was not written before
the loss.

- No new action starts later than 5 s after the loss.
- Work in flight has ended within 60 s of the loss: a held model answer, a
  sandboxed command and its containers, a `claude_code` container.
- `runtime verify` passes on the job once the database is back.

Three ways to lose control, with the default 30 s lease renewed every 10 s:

| Form | What the test does | Counted from |
|---|---|---|
| Paused | `docker pause` on Postgres for 90 s: statements hang | The pause |
| Stopped | `docker stop` on Postgres for 90 s: connections are refused | The stop |
| Lease lost | The worker paused past its lease while another takes the job over | The unpause, and the takeover for work in flight |

## The runs

| | First set | The `claude_code` case again | After a fix |
|---|---|---|---|
| Commit | `a4e047c`, 2026-12-18, 19:50 to 23:42 UTC | `18c8dfc`, 2026-12-18 23:43 to 2026-12-19 00:01 UTC | `ef530e8`, 2026-12-19 11:30 to 12:44 UTC |
| Runs | 3 rounds of 6 cases: 18 runs, 33 tests | 3 runs, 6 tests | 1 round of 6 cases: 6 runs, 11 tests |
| Seeds | `claude_code`: 1197668474, 1385457093, 289185147. The other cases draw none. | 819502871, 1829190014, 4105593948 | `claude_code`: 137643781 |
| Workers | 3 in the chaos stack. `claude_code`: 2 of the test's own, on the coding agent's real image. | The same | The same |
| Provider | The fake provider | The fake provider | The fake provider |
| Where | Docker Compose on one machine: Linux aarch64 under WSL2, 8 CPUs, Docker 29.1.3 | The same machine | The same machine |

All three commits are on [PR 552](https://github.com/sindredg/agent-runtime/pull/552).
After `a4e047c`, `src/` changed in one place: a renewal answered after the
deadline no longer moves it (`337d340`). The round at `ef530e8` ran the worker
code that was merged. Outside `src/` and `docs/`, only tests, the README and
the backup and restore of [PR 545](https://github.com/sindredg/agent-runtime/pull/545) changed.

Commands: `make chaos-cut` and `make claude-code-cut`. The 1-minute load
average was below 2 at each recorded cut, except 6 tests of the first set:
4 at 3.1 to 9.6, and `claude_code` round 1 at 23 and 27. The 4 failed tests
recorded none; their runs began at 7.5 and 3.1.

At `ef530e8` the load was 4.6 at `claude_code` paused and 6.5 at the
lease-lost test, and below 2 at the other cuts.

## Times

Seconds from the loss until the work in flight had ended, one number per
round. No judged run started a new action later than 5 s after the loss, and
`runtime verify` passed on each of their jobs.

| Case | Paused | Stopped | At `ef530e8`, paused and stopped |
|---|---|---|---|
| A held model answer, 120 s | 29.2, 27.6, 29.3 | 29.3, 29.2, 29.3 | 29.4, 29.3 |
| An answer that arrives 15 s into the cut | 14.5, 14.4, 14.3 | 14.4, 14.4, 14.3 | 14.1, 13.6 |
| A sandboxed command, 150 s | 26.2, 29.2, 29.1 | 26.5, 29.1, 28.7 | 29.1, 29.2 |
| A scoped sandboxed command | 28.8, 28.1, 28.5 | 28.7, 29.0, 28.8 | 29.0, 29.0 |
| `claude_code`, first set | 54.0, failed, failed | 31.9, failed, failed | |
| `claude_code`, again | 28.2, 28.7, 28.6 | 28.8, 28.7, 28.9 | 26.8, 28.8 |

- Lease lost: the old holder's command ended 0.42, 0.31 and 0.12 s after the
  takeover, and 0.13 s at `ef530e8`. The old holder started nothing after its unpause.
- The answer inside the cut ended when it arrived. Its tool call was not started.
- Calls made after the database was back belong to the claim that took the
  job over. They are not new actions of the worker that lost control.

## What failed

The first set passed 16 of 18 runs. `claude_code` rounds 2 and 3 failed in
both forms, before the pass line was read. Once Postgres was back, the second
worker took the job over and failed it on the fake's refusals of the resumed
session. The test's own cancel then raised: the job had already ended.

The worker that lost control behaved as designed in both runs, by its logs.
The test now takes a job that another worker ended (`18c8dfc`). The case's
second set, 3 rounds at that commit, passed 3 of 3 runs, 6 of 6 tests.

Each job of that set and of the round at `ef530e8` ended `failed` on the fake's
refusals, after the takeover ([#556](https://github.com/sindredg/agent-runtime/issues/556)).

`claude_code` round 1, paused, ended its container 54.0 s after the loss:
inside the line, but close. The load average was 27, with another test run
on the same machine.

## Switched off

Each mechanism removed at `a4e047c`, its test run once, on the same machine:

| Removed | Test | What the test saw |
|---|---|---|
| The deadline in the wait on the lease: only a refused renewal ends work | Held answer, paused | The call ended 96.2 s after the loss, by the test's cancel once the database was back |
| The wait for a step's write before the next action | Answer inside the cut | Container starts and model calls 13.4 to 18.3 s after the loss |
| The takeover's removal of the earlier claim's containers | Lease lost | The old command ended 73.0 s after the takeover |

Before ADR 0057, at `d68b36a` and `2e7196f`, the same tests saw a held answer, a command
and a `claude_code` container end 90 to 99 s after the loss, once Postgres was back.

## What these results do not show

- One machine, one Postgres, cuts of 90 s. Each cut outlasted the lease and
  cost its job one takeover ([Known limits](../limits.md#durability)).
- In 40 of the 42 judged cut tests the cut began 0.7 to 4.1 s after the job
  was submitted, before its first renewal: the work ended at the claim's own deadline.
- The cut tests are not in CI: a set takes about 3.5 hours.
- A tool that runs as a thread in the worker, and tools the coding agent runs
  inside its container, are outside both lines ([Known limits](../limits.md#tool-calls)).
