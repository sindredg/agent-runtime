# Apps delivered by Claude Code

In three runs of one job on the Claude API, `claude_code` built an app, lost its worker in the middle
and opened exactly one pull request. All three apps passed a separate check.

![The harness asks free questions, submits one job, and kills the worker that holds it once the build has progressed. The other worker resumes and delivers. The harness reads the result in Gitea.](../diagrams/claude-code-delivery.svg)

[Full-size diagram](../diagrams/claude-code-delivery.svg) · [What each line checks](../testing/claude-code-delivery.md#what-has-to-hold) · [Results](README.md)

## The three runs

The number of runs was fixed at three before the first one. There was no other run of this job on the Claude API.

| Run | Checks of the run | Checks of the app | Job time | Tokens | Reported cost |
|---|---|---|---|---|---|
| [1](https://github.com/sindredg/agent-runtime/actions/runs/51317281538) | 9 of 9 | 468 of 469, one by eye | 103 s | 196,693 | $0.27 |
| [2](https://github.com/sindredg/agent-runtime/actions/runs/51319320033) | 9 of 9 | 469 of 469 | 113 s | 167,808 | $0.26 |
| [3](https://github.com/sindredg/agent-runtime/actions/runs/51322606190) | 9 of 9 | 469 of 469 | 111 s | 263,663 | $0.29 |

| | |
|---|---|
| Commit | `1235b1d`, 2026-12-23 |
| Model | `claude-sonnet-5-6` on the Claude API |
| Workers and lease | 2, a 30 s lease renewed every 10 s |
| Kill | One SIGKILL to the lease's holder, with a model call in flight and the app's main file on disk |
| Seed | None: the kill waits for progress, not for a drawn time |
| Where | GitHub Actions, Linux x86_64 |

## What happened in each run

- The killed worker still held 24 to 29 s of its lease. The other worker waited it out and resumed the same Claude Code session.
- The first claim had not called the forge yet. The second one tested the app, pushed once and opened one pull request.
- The tokens of the first claim still counted against the job's budget, and the deadline did not move.

The cost is what the API reported for whole answers. The call that a kill cuts off reports nothing. Counted at
the most it could cost, these calls add up to $4.79 for the three runs.

## The app

The job asks for an offline dashboard in Perl: it reads a job list and writes one HTML page with failures,
takeovers and token use. The three runs wrote three different programs of about 10 KB each.

The delivered commit was then checked outside the job, in a container without network and in a browser:
hidden inputs, wrong inputs, and the page at 360 and 1280 pixels, light and dark.
In run 1 one check asked for a look at a screenshot. The text it named was fully visible.

## Limits

- **The job is small.** It takes under two minutes, and the model wrote the app in one answer. It says nothing about a job that runs for hours.
- Three runs show that it can work, not how often.
- The kill came before the push in all three. A worker lost right after a push is tested on [the fake provider only](forge-tools.md).
- The checks of the app are not part of this repository.
