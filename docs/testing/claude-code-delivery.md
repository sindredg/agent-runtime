# The delivery run

One `claude_code` job builds an app, loses one or more workers and delivers one pull request to a
Gitea on the same host. The free run and the run on the Claude API submit the same bytes and take the
same path ([ADR 0064](../adr/0064-judge-one-delivery-by-its-effects.md), [ADR 0066](../adr/0066-lose-several-workers-in-one-delivery-run.md)). The figure shows the task `dashboard`.

![The harness asks free questions, submits one job, and kills the worker that holds it once the build has progressed. The other worker resumes and delivers. The harness reads the result in Gitea.](../diagrams/claude-code-delivery.svg)

[Testing](README.md) · [Full-size diagram](../diagrams/claude-code-delivery.svg)

## Tasks

A task is the app to build and how its workers are lost. `CLAUDE_CODE_DELIVERY_TASK` names it, `dashboard` without it.

| Task | The app | Workers lost | Workers |
|---|---|---|---|
| `dashboard` | A report page on a job queue, from a small sample file | One, killed once `report.pl` is there | 2 |
| `markdown` | A CommonMark 0.31.2 converter in Perl | Three, each killed after two more answers in its claim | 4 |
| `markdown-kills` | The same job | Five, the same way | 6 |
| `markdown-push` | The same job | One, which ends itself after its push took effect and before the result is stored | 2 |
| `markdown-haiku` | The same job on `claude-haiku-5-5`, all others on `claude-sonnet-5-6` | Three, as in `markdown` | 4 |
| `site` | The same converter, and a website builder on top of it | Three, each killed after two more answers in its claim | 4 |
| `site-kills` | As in `site`, and the builder also makes tag pages, a feed and a second build that writes only what changed | Five, the same way | 6 |

- The fake provider's stand-ins implement neither CommonMark nor the website. A free run of any task but
  `dashboard` judges the runtime's part only. All of them play the same stand-ins, so a markdown task delivers a `site.pl` too.
- Every job but `dashboard` gets the CommonMark specification, which is CC-BY-SA 4.0. `make` fetches it and checks its
  SHA-256, so it is not in this repository. The delivered files hold it.
- A lost worker is not started again.

## Run it

| Where | Command | Cost |
|---|---|---|
| This machine | `make claude-code-delivery`, with `CLAUDE_CODE_DELIVERY_TASK=markdown` for that task | None: the fake provider |
| Manual runs workflow | Suite `claude-code-delivery`, provider `claude`, the `delivery_task`, from `main` | One job on the task's model |

On this machine, build the coding agent's image first. `CLAUDE_CODE_TEST_IMAGE` names another tag:

```sh
docker build --tag agent-runtime-claude-code:test images/claude-code
make claude-code-delivery
```

After any task but `dashboard` the stack's fake provider knows that scenario only. `make up` brings the others back.

With the provider `claude`, the workflow takes the whole route on the fake first. A fault there ends the run
before any step has the key. It refuses a second attempt, another model and another branch.
When the harness takes over 5 minutes to set up, it submits nothing.

Paid runs of different tasks can run side by side. Two of one task cannot.

All reads of Docker and Gitea share one time limit, and the export has its own. So a slow read can cost a part
of the evidence, not the export.

## What has to hold

| Line | Holds when |
|---|---|
| submission | One POST gave one job, stored as it was sent. |
| takeover | The task's number of workers was lost, a killed one with its lease. Each next claim resumed the session on another worker and counted all earlier tokens. |
| limits | The job succeeded within its first deadline and token budget, with exit 0 and no error. A test of its own may have run out of memory. |
| skills | Every judged start had the repository's skills, and the session opened `app-builder`. |
| forge | One new commit on the base and one open pull request, both by the bot in the last claim (`markdown-push`: the push in the first). The base did not move. |
| delivery | The task's files are there: four, and five in the `site` tasks. The file it was given is unchanged. |
| tests | `perl test.pl` passed in the workspace after the last change of a script before the push, and before the push. |
| answer | The first 1,000 characters of the last answer name the pull request by its number, as the job asks. |
| after | The job's containers are gone at least 5 seconds after its end. Only the task's workers held the key before and after the job, and the scan found no secret. |

The lines are fixed in [verdicts.py](../../tests/claude_code_delivery/verdicts.py) and [settings.py](../../tests/claude_code_delivery/settings.py).
A killed worker held the lease if it ended before the lease did, by the last read before the kill.

The harness kills after the task's number of whole answers and before any tool call to the forge. In `markdown-push` it kills nothing and judges no
lease. The push belongs to the first claim, and there is still one branch, one commit and one pull request.

A test that did not pass counts as a change: only a later pass makes up for it.
Calls, retries, broken answers and cost are counted, not judged. So is an earlier claim that lost its lease
before its first model call: the first kill then waits for the next claim.

The fake provider logs what each request held. On it, the `takeover` line also needs every thinking block from
before a kill in the first request after it, unchanged. The Claude API shows no requests, so that run is not judged by this.

## What leaves the runner

- The record, the delivered files and a Git bundle of every branch, after a scan for the key and the forge's token.
  A hit withholds all but the record and the hashes, the encrypted files too. A failed read of Gitea leaves
  the last whole bundle as it was.
- A bundle that cannot be checked stays behind, and so does the diff if no scan has read the repository.
- The raw exchanges, encrypted to [evidence.crt](../../tests/claude_code_delivery/evidence.crt).
- Only the log, with a line of counts about once a minute, from a run whose files are not published: it was cut,
  or the scan or the export failed. If only the encryption fails, the raw exchanges are missing.

## Cost

The run cancels its job at $8.50 of reported usage, or at $25 with the uncertain calls added, at the rates in
`settings.py`. An uncertain call was cut or has no answer. It counts at its reservation, the most it can cost.
Both are stops, not a cap on the bill: a call in flight can still add to the reported usage.

`claude-haiku-5-5` counts at its rates for prompts over 100,000 tokens, so its count is the most it can cost.

The run fails when a job reaches a stop while it runs, and then ends without being cancelled.

While the harness cannot read the job, only the job's own token budget and deadline hold.

## Limits

- One run is one job on one model and one host. A pass is no rate.
- A kill can come too late: the job asks for its push before the harness sees the progress. A job can also be too
  short for all kills of its task. Either way the `takeover` line fails.
- The push is dated by its text in the session file: `pushed 4 files to`. The same text from another command counts too.
- A change of a file by a shell command after the last test is not seen: `sed -i`, a heredoc or `cp`.
- The `skills` and `tests` lines rest on the session file, which the job itself can write.
- The workspace goes with the job. A process that holds the session file open reads its last lines after that.
  If this read fails, the last earlier copy counts. When the push came after it, a good run fails the `tests` line.
- The time limits hold for commands and requests, not for the harness's own work on the files, such as the scan.
- The scan does not see a secret in hex, in compressed files or in other encodings.
- A file missing from the workspace is not reported.
- What the job writes into its commit and pull request is public, also if it copies its own session there.
- It does not judge whether the app is correct. That is judged apart, on the delivered commit.
- It does not show what the runtime adds. [The run without the runtime](claude-code-alone.md) does the same jobs with a restart script.
