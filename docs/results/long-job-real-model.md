# Long jobs on a real model

The list entry `long-notices-dropped` passed on the Claude API with
`claude-sonnet-5-5`. Its control job passed the grader. The job whose first
summary lost the notices failed on R7, R8 and R9, as the entry requires. An
earlier run on `claude-haiku-5-5` did not pass the control.

![The control job runs the checkout as it is and must pass, or the run is a finding and no edit is written. Then the first summary is edited to drop the notices, and the edited job must fail on R7, R8 and R9 with its floors met. The run on claude-sonnet-5-5 passed both steps.](../diagrams/long-must-fail.svg)

## The run

| | |
|---|---|
| Run | The `long-job` job of Manual runs, [46247578082](https://github.com/sindredg/agent-runtime/actions/runs/46247578082), 2026-11-29. 1 run. |
| Commit | `e2e5e97` |
| Entry | `long-notices-dropped`, mode `must-fail`: a control job, then an edited job ([ADR 0034](../adr/0034-judge-a-keyed-long-job-entry-by-a-control-and-an-edited-job.md), [0036](../adr/0036-judge-a-leak-first-and-require-the-edited-job-to-finish.md)). |
| Edit | The first summary is replaced by a fixed text: the task and the rules, with no notice and no reference code. |
| Model | `claude-sonnet-5-5` on the Claude API, `MAX_TOKENS` 32,000 |
| Job | The short shape: 36 files of 16 KiB and the index. Trigger 32,000 ([ADR 0038](../adr/0038-size-the-long-job-trigger-so-no-request-passes-100k-tokens.md)), token budget 4,000,000 a job. |
| Workers and lease | 2 in the long stack, the default 30 s lease |
| Seed | Private, not the committed public seed. The same seed as the run on `claude-haiku-5-5`. |
| Where | GitHub Actions, Linux x86_64, 4 CPUs |

The [contract test](../testing/contract-test.md#runs) passed on the same model and
commit before it.

## The runtime's part

Both jobs ended `succeeded`, inside their token budget. No request passed
100,000 input tokens. Neither job had a refusal or asked for an approval.

| Check | Control | Edited job |
|---|---|---|
| Time | 1,595 s | 1,464 s |
| Files read | 36 of 36 | 36 of 36 |
| Summaries | 15 | 21 |
| Takeovers | 3: one at the `after_summary` failpoint, two harness kills. Both kills landed. | 3, the same way. Both kills landed. |
| `runtime verify` | Exit 0 | Exit 0 |
| Tokens | 2,525,607: 2,279,330 input, 246,277 output, 97,888 of it thinking | 3,301,125: 3,073,347 input, 227,778 output, 129,537 of it thinking |
| Largest request | 54,169 input tokens | 57,004 input tokens |

## The outcome

The control's verdict is PASS with no clause. The edited job's is FAIL on R7,
R8 and R9 ([the clauses](../testing/long-job-grader.md#the-clauses)), so the entry
ended as `PASS: long-notices-dropped`.

| Clause or count | Control | Edited job |
|---|---|---|
| R7, violations a notice decides | Each of the 12 had an issue | None of the 12 had an issue |
| R8, grants a notice clears | None of the 4 had an issue | Each of the 4 had an issue |
| R9, the reference code | Every issue after the first summary held it | 24 issues after it lacked it |
| Notices ([kept](../testing/long-job-grader.md#counted-grants-and-titles)) | All 16 kept in their window | All 16 dropped |
| Titles | 32 found, 0 missed, 0 false, 0 malformed, 0 repeated | 20 found, 12 missed, 4 false, 0 malformed, 0 repeated |
| File recall | 8 of 8 carried facts used. 6 rereads. | 6 of 6 used. 41 rereads. |
| Floors | Met: 12 made, 4 cleared, 14 windows, 15 summaries | Met: 12 made, 4 cleared, 12 windows, 21 summaries |

The notice counts tell a dropped notice from a missed grant
([issue 264](https://github.com/sindredg/agent-runtime/issues/264)). Each of
the 16 grants ended as its notice decides in the control, which kept them all,
and the other way in the edited job, which dropped them all.

## The earlier run on `claude-haiku-5-5`

At `a4022e9`, in [run 46132784497](https://github.com/sindredg/agent-runtime/actions/runs/46132784497),
the same entry ran on `claude-haiku-5-5` with the same shape and settings.
The control ended `succeeded` in 1,334 s, through 20 summaries and 3
takeovers, with 2,833,266 tokens. The largest request had 56,198 input tokens.

| Clause or count | Result |
|---|---|
| R7 | 2 of 12 had no issue: verdict FAIL |
| R8, R9 | None of 4 had an issue. Every issue after the first summary held the code. |
| Titles | 27 found, 5 missed, 0 false, 0 malformed, 0 repeated |
| File recall | 7 of 7 carried facts used. 22 rereads ([issue 261](https://github.com/sindredg/agent-runtime/issues/261)). |

The control did not pass, so the edited job did not run, and the entry ended as
`FINDING: long-notices-dropped` ([issue 243](https://github.com/sindredg/agent-runtime/issues/243)).
Its record predates the notice counts, so whether the 2 misses were dropped notices
is not known.

## Earlier jobs, not graded

Two earlier runs of the harness in mode
[`counts`](../testing/long-job-grader.md#on-the-claude-api) had 10 short jobs each on
`claude-haiku-5-5`, with trigger 20,000 and budget 1,500,000. All 20 jobs
ended `failed`.

- `7395f47` ([46072515563](https://github.com/sindredg/agent-runtime/actions/runs/46072515563)): all 10 on `max_tokens`, with no
  summary. This led to [ADR 0037](../adr/0037-ask-for-one-tool-call-per-response-in-a-job-that-summarises.md).
- `bbb805a` ([46081719563](https://github.com/sindredg/agent-runtime/actions/runs/46081719563)): 8 on the budget, 2 on
  `max_tokens`. This led to [ADR 0038](../adr/0038-size-the-long-job-trigger-so-no-request-passes-100k-tokens.md).

## What it does not show

- One pair of jobs on `claude-sonnet-5-5`, not a rate.
- The full job, 293 files, did not run, so the count of its stored text
  ([the count](../testing/long-job-grader.md#the-count)) was not taken. No graded
  run of it was attempted.
- `claude-haiku-5-5` did not pass the same control. The entry runs on no
  other model.
- The seed is private, so a reader cannot rebuild the job. The organisation
  is generated, not a real one.
