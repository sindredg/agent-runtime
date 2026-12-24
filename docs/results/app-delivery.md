# Apps delivered by Claude Code

On the Claude API, `claude_code` jobs built an app and lost one to five workers on the way. In eight of nine
runs the job still opened exactly one pull request. In the other one, on a smaller model, the app failed one of its
652 tests, and the job stopped before the push, as it was told to.

Two of the nine runs failed a check of the harness: that one, and the first run of the largest job.

![The harness asks free questions, submits one job, and kills the worker that holds it once the build has progressed. The other worker resumes and delivers. The harness reads the result in Gitea.](../diagrams/claude-code-delivery.svg)

[Full-size diagram](../diagrams/claude-code-delivery.svg) · [What each line checks](../testing/claude-code-delivery.md#what-has-to-hold) · [Results](README.md)

## The largest job: a converter and a website builder

The job writes the converter below and, on top of it, a program that turns a folder of Markdown files into a website.
The second run also asks for tag pages, a feed and builds that write only what changed, and it loses the most workers
that a job may lose. One run each:

| Run | Model | Workers lost | Checks of the run | Examples passed | Job time | Tokens | Reported cost |
|---|---|---|---|---|---|---|---|
| [`site`](https://github.com/sindredg/agent-runtime/actions/runs/51368402887) | Sonnet 5.6 | 3 of 4 | **8 of 9** | 652 | 14 min | 3,652,001 | $1.79 |
| [`site-kills`](https://github.com/sindredg/agent-runtime/actions/runs/51402262486) | Sonnet 5.6 | 5 of 6 | 9 of 9 | 652 | 13 min | 1,826,130 | $1.22 |

- **The failed line.** The `site` job tested its converter with 500,000 nested lists. That test passed the container's 1 GiB of memory and was killed. The job repaired the converter and delivered.
- **The line changed after that run**, which stays failed. `limits` allowed no process killed for memory. Now a job may lose a test of its own that way, but not end for it ([issue 693](https://github.com/sindredg/agent-runtime/issues/693)). `site-kills` lost none.
- **The delivered programs** passed the checks of the converter below. The website builders were checked on folders that the jobs never saw: 27 of 27 for `site`, 38 of 38 for `site-kills`.
- **When.** In `site` the first kill came in the middle of the first draft, with 17 KB of a program that ended at 66 KB. In `site-kills` all five came after the converter was written.
- **Cost.** The calls that the kills cut off add at most $7.28 and $11.06.
- **Commits.** `590ec4e` and `c7b1a0a`. Lease, seed and place are those of the [small job](#a-small-job-three-times).

## A longer job: a Markdown converter

The job writes a converter from CommonMark 0.31.2 to HTML in Perl, from the public specification. It pushes only
when all 652 examples in the specification pass. One run each, all listed:

| Run | Model | Workers lost | Checks of the run | Examples passed | Job time | Tokens | Reported cost |
|---|---|---|---|---|---|---|---|
| [`markdown`](https://github.com/sindredg/agent-runtime/actions/runs/51335688441) | Sonnet 5.6 | 3 of 4 | 9 of 9 | 652 | 27 min | 2,151,388 | $2.06 |
| [`markdown-push`](https://github.com/sindredg/agent-runtime/actions/runs/51344944728) | Sonnet 5.6 | 1 of 2 | 9 of 9 | 652 | 13 min | 2,406,624 | $1.40 |
| [`markdown-kills`](https://github.com/sindredg/agent-runtime/actions/runs/51360512727) | Sonnet 5.6 | 5 of 6 | 9 of 9 | 652 | 17 min | 1,980,136 | $1.16 |
| [`markdown-haiku`](https://github.com/sindredg/agent-runtime/actions/runs/51360535516) | Haiku 5.5 | 3 of 4 | **5 of 9** | 651, not pushed | 15 min | 4,058,231 | $0.78 |

- **Kills.** Except in `markdown-push`, the harness kills the worker that holds the lease after two more whole answers in its claim, with the next call in flight. One Claude Code session went through all workers of a run.
- **Five kills** are the most takeovers that a job may have. The sixth worker pushed once and opened one pull request.
- **After the push.** In `markdown-push` the first worker ended when its push had taken effect and before the result was stored. The second one found that push and did not push again.
- **The failed run.** Haiku passed 651 of 652 examples, did not push, and said so in its last answer. The lines forge, delivery, tests and answer failed. The takeovers, limits and clean-up held.
- **When.** All workers were lost after the first version of the program was on disk. They cut into the testing and repair, not into the first draft.
- **Cost.** The calls that the kills cut off report no cost. At the most they could cost, they add $7.37, $0, $10.75 and $2.31.
- **Commits.** `5158bc8` for the first two, `a1f23ca` for the others. Lease, seed and place are those of the [small job](#a-small-job-three-times).

The programs were checked outside the job, in a container without network:

| Check | Three runs on Sonnet | Haiku |
|---|---|---|
| The examples, which the job could read | 652 of 652 each | 651 of 652 |
| Documents that the job never saw, compared with the reference converter `cmark` | 200 of 200 each | 200 of 200 |
| 50,000 brackets, 50,000 asterisks, and a document of 1 MB, each within 10 s | 3 of 3 each, the slowest in 4.0 s | 3 of 3, the slowest in 5.8 s |

- Haiku delivered no commit. Its program was put together from the file changes in its session.
- None of the examples' text is in the programs. Only the first one's table of HTML entity names was compared with the official list.

## A small job, three times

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

### What happened in each run

- The killed worker still held 24 to 29 s of its lease. The other worker waited it out and resumed the same Claude Code session.
- The first claim had not called the forge yet. The second one tested the app, pushed once and opened one pull request.
- The tokens of the first claim still counted against the job's budget, and the deadline did not move.

The cost is what the API reported for whole answers. The call that a kill cuts off reports nothing. Counted at
the most it could cost, these calls add up to $4.79 for the three runs.

### The app

The job asks for an offline dashboard in Perl: it reads a job list and writes one HTML page with failures,
takeovers and token use. The three runs wrote three different programs of about 10 KB each.

The delivered commit was then checked outside the job, in a container without network and in a browser:
hidden inputs, wrong inputs, and the page at 360 and 1280 pixels, light and dark.
In run 1 one check asked for a look at a screenshot. The text it named was fully visible.

## Limits

- The longest job took 27 minutes. No run says anything about a job of many hours.
- The runs show that it can work, not how often.
- In `markdown-push` the worker ended right after a push. Every other kill waited until a new model call
  was in flight. No kill was aimed at a running command.
- All five converters from Sonnet passed 652 examples, the one from Haiku 651. That does not measure how much the model matters.
  Markdown is also a well-known format.
- Five of these jobs ran again with [a small restart script](without-the-runtime.md) on one machine, and it finished them too.
- The checks of the app are not part of this repository.

## Related work

- [Idempotency Is Not Recovery](https://arxiv.org/abs/2611.23353) also cuts agents' tool calls with faults and switches mechanisms off one at a time. Without reconciliation, a call's outcome stayed unclear.
- [Where Does Exactly-Once Live?](https://arxiv.org/abs/2609.29095) proves that looking before repeating is not exactly-once unless the time a request can still be in flight has a bound. This runtime waits out a bound before it looks. A request that arrives even later can still [repeat a change](../limits.md).
- [Self-hosted Claude Managed Agents](https://platform.claude.com/docs/en/managed-agents/self-hosted) also runs agent sessions in containers on one's own machines, on Postgres. It was not compared with this runtime.
