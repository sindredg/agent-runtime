# 0039: Judge the intent-write entry of the kill runs by its duplicates, at 3 of 5

Status: accepted, 2026-11-29. Extends
[0022](0022-run-switched-off-entries-on-the-claude-api-from-the-list.md)
with a second record a keyed entry of the kill runs can be judged by.

![The judge checks five outcomes from top to bottom and the first that matches is the verdict: no record or a void run, a stop that left one issue, too few jobs with two issues, the test not ended as listed, and a pass.](../diagrams/intent-write-judge.svg)

## Context

With the intent write removed, a worker stopped after the tool ran leaves a
call with no intent, and the next worker runs it again. A branch run at
`49b9c6e` showed it on the fake provider and on `claude-haiku-5-5`: 5 of 5
jobs had two issues for one operation id.

0022 judges a keyed entry of the kill runs by refusals of a `thinking`
block only, so this run has no entry. The kill runner's record counted the
failpoint's stops in all, not per job.

## Options

| Option | For | Against |
|---|---|---|
| A: pass at 5 of 5, as recorded | The recorded result. | A job of a real model that never reaches the failpoint fails the run. |
| B: pass at 3 of 5 | Survives such a job. A stop that left one issue still fails. | Weaker than the recorded 5 of 5. |
| C: a fake entry now, the keyed one later | No new judge. | The run on a real model stays off `main`. |

## Decision

B.

- The failpoint test's record gains a count: jobs the failpoint stopped
  once whose call has two issues for one operation id.
- The first match is the verdict: no record of this run, or a void run,
  INCONCLUSIVE; more stops than such jobs, FINDING; fewer than 3 of 5 such
  jobs, INCONCLUSIVE; the test not ended as listed, FINDING, as in 0022;
  else PASS.
- `intent-write-off-kills-claude` runs 5 jobs on `claude-haiku-5-5`, at
  most 250,000 counted tokens. `intent-write-off-kills` runs the same on
  the fake provider.

## Consequences

- A job not final in time raises before the record is written, so the run
  is INCONCLUSIVE. The kill runner's record path does not change for it.
- The fake entry and the keyed entry's rehearsal pass at 5 of 5 only: the
  fake provider answers every job alike, and the edit acts on it too.
- A stop that left one issue is a FINDING at any count: replay without an
  intent runs the call again, so something else stopped it.
- More stops than such jobs also covers a job stopped twice. The failpoint
  fires only before a takeover, so that is not expected.
- Enough such jobs beside a test that passed is a FINDING: the record sees
  what the test does not.
