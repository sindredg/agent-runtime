# The delivery run

One `claude_code` job builds a small app, loses its worker once and delivers one pull request to a
Gitea on the same host. The free run and the run on the Claude API submit the same bytes and take the
same path ([ADR 0064](../adr/0064-judge-one-delivery-by-its-effects.md)).

![The harness asks free questions, submits one job, and kills the worker that holds it once the build has progressed. The other worker resumes and delivers. The harness reads the result in Gitea.](../diagrams/claude-code-delivery.svg)

[Testing](README.md) · [Full-size diagram](../diagrams/claude-code-delivery.svg)

## Run it

| Where | Command | Cost |
|---|---|---|
| This machine | `make claude-code-delivery` | None: the fake provider |
| Manual runs workflow | Suite `claude-code-delivery`, provider `claude`, from `main` | One job on `claude-sonnet-5-6` |

The workflow takes the whole route on the fake first. A fault there ends the run before any step has the key.
It refuses a second attempt, another model and another branch.

## What has to hold

| Line | Holds when |
|---|---|
| submission | One POST gave one job, stored as it was sent. |
| takeover | One kill, before any tool call to the forge. The second claim resumes the same session on the other worker and counts every earlier token. |
| limits | The job succeeded within its first deadline and token budget. |
| skills | Both starts had the repository's skills, and the session opened `app-builder`. |
| forge | One new commit on the base, one open pull request, both by the bot in the second claim. The base did not move. |
| delivery | The four expected files are there, and the sample is unchanged. |
| tests | `perl test.pl` passed after the last change of a script and before the push. |
| answer | The last answer names the pull request. |
| after | The job's containers are gone, two workers held the key, and the scan found no secret. |

The lines are fixed in [verdicts.py](../../tests/claude_code_delivery/verdicts.py) and [settings.py](../../tests/claude_code_delivery/settings.py).
Calls, retries, broken answers and cost are counted, not judged.

## What leaves the runner

- The record, the delivered files and a Git bundle of every branch, after a scan for the key and the tokens.
  A hit withholds all but the record and the hashes.
- The raw exchanges, encrypted to [evidence.crt](../../tests/claude_code_delivery/evidence.crt).

## Cost

The run cancels its job when the reported usage reaches $8.50 at the rates in `settings.py`. One answer in
flight can still add to that. It is a stop, not a cap on the bill.

## Limits

- One run is one job, one model and one kill, on one host.
- An edit with `sed -i` after the last test is not seen. A file missing from the workspace is not reported.
- It does not judge whether the app is correct.
