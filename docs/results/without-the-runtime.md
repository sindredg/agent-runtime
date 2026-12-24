# The same jobs without the runtime

The runtime is for jobs that run unattended and change things outside their container. Another worker takes over by
itself. When an interrupted push, pull request or issue is tried again, the runtime first checks if it took effect.
[With that check's record switched off](kill-runs.md#with-the-intent-write-switched-off), 5 of 5 `agent` jobs opened a duplicate issue.

This page is the control for the [delivery runs](app-delivery.md): five of the same jobs on one machine, with a small restart
script. The script finished all five too, each with one push and one pull request. For jobs like these, a script can be enough.

![The same job under the same kill. With the runtime, worker 1 is killed and worker 2 resumes the session once the lease is up. Without it, the coding agent's container is killed, and a script resumes the session without waiting for a lease. Only the runtime keeps a push's operation ID for the next worker.](../diagrams/claude-code-alone.svg)

[Full-size diagram](../diagrams/claude-code-alone.svg) · [What is the same and what differs](../testing/claude-code-alone.md) · [Results](README.md)

## The runs

One list of five, fixed before the first one, and no other run of it on the Claude API. Beside each job stands the
delivery run of the same task:

| Job | Kills | Pull requests | Checks of the app | Time | Tokens | Reported cost |
|---|---|---|---|---|---|---|
| `dashboard`, script | 1, 1, 1 | 1, 1, 1 | 469, 469, 469 of 469 | 88, 71, 78 s | 213,326, 161,548, 222,575 | $0.30, $0.25, $0.26 |
| `dashboard`, runtime | 1, 1, 1 | 1, 1, 1 | 468 and one by eye, 469, 469 of 469 | 103, 113, 111 s | 196,693, 167,808, 263,663 | $0.27, $0.26, $0.29 |
| `markdown`, script | 3 | 1 | 652 of 652 examples | 21 min | 2,664,498 | $1.50 |
| `markdown`, runtime | 3 | 1 | 652 of 652 examples | 27 min | 2,151,388 | $2.06 |
| `markdown-push`, script | 1, after the push | 1 | 652 of 652 examples | 32 min | 2,612,354 | $1.52 |
| `markdown-push`, runtime | 1, after the push | 1 | 652 of 652 examples | 13 min | 2,406,624 | $1.40 |

| | |
|---|---|
| Commit and run | `b4da3ab`, 2026-12-23, [Actions 51413625936](https://github.com/sindredg/agent-runtime/actions/runs/51413625936) |
| Model | `claude-sonnet-5-6` on the Claude API |
| Seed | None: a kill waits for progress, not for a drawn time |
| Where | GitHub Actions, Linux x86_64, one machine, no workers |

- **The apps** were checked like those of the delivery runs. Both converters also passed 200 of 200 documents that the job never saw, and 3 of 3 hostile inputs within 10 s.
- **Time is not a comparison.** The two sides do not start and end at the same moment, and one long answer of the model takes minutes. After a kill the script went on within about 3 s. The runtime first waits until the lease is up, at most 30 s.
- **Cost.** The calls that the kills cut off report no cost. For the five jobs they add at most $11.02.

## The interrupted push

In `markdown-push` the kill came when the push had taken effect and the agent did not know it. That is the case the runtime's
[recorded calls](../claude-code/runtime-tools.md) are for. Both jobs ended with one push:

| | Who found out | How |
|---|---|---|
| With the runtime | The runtime | The call was recorded before it ran. The second worker found its operation ID in Gitea |
| With the script | The model | It tested again, then opened the pull request from that branch. That worked, so it knew the push was there |

The first is a rule in code. The second is one good decision of one model, in one run.

## What the runtime adds

- **Takeover.** A second worker takes the job over by itself.
- **Operation IDs kept across a restart.** The next worker can look up an interrupted push.
- **A durable step log.** Every step is saved in Postgres and stays readable.
- **Budget and deadline.** A takeover carries on with the tokens already counted and the first deadline. That is [no hard cap on spending](../limits.md#halt-and-budget).
- **A stale worker** can no longer write steps, and its container's new calls are refused. A request that it had already begun [can still reach the outside](../limits.md#the-main-one-fencing-protects-the-database-not-the-outside-world).

The five script runs reached the same result without these parts. In the paired `markdown-push` run the runtime did use its
record of the push. Other tests check the parts one by one: [kills and stale workers](claude-code-kills.md), [forge tools](forge-tools.md), [budget and deadline](claude-code-limits.md) and [a lost database](database-cut.md).

## What both sides share

- The agent saves its session to disk, and the model picks the work up again.
- Neither guarantees a correct app. With the runtime, the one run on Haiku [missed one example and did not push](app-delivery.md#a-longer-job-a-markdown-converter), as its job says.

## Limits

- One to three runs of a job show what can happen, not how often.
- The script had parts of the runtime: the container limits, a gateway that holds the keys, and the `push` tool, which also looks in Gitea after an unclear answer. A plain script has to bring its own.
- No run lost its machine or its files. The script needs both.
- No smaller model and no job of many hours ran without the runtime.
