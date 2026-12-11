# Results: a push and a pull request run once

The evidence that a `claude_code` job's `push` and `open_pull_request` do not
run twice when a worker stops in the call. How the tools and their checks
work is in [Forge tools](../forge-tools.md).

![push writes tool_intent, sends one commit on a new branch, and answers. After a takeover the same push waits out 32 s, finds the commit by its marker and the token's user, and answers with the first result.](../diagrams/forge-tools-push.svg)

## The runs

| | |
|---|---|
| Commit | `174a7c3` on the branch that added the tools, 2026-12-12 |
| Runs | `tests/integration/test_forge_tools.py` 3 times: 3 runs of each line below |
| Workers | 2, started by the test, on the real image of the coding agent |
| Provider and forge | The fake provider and the fake forge |
| Where | Docker Compose on one machine: Linux aarch64 under WSL2, 8 CPUs, Docker 29.1.3 |

## One create request per call

Tested. A worker stops itself at a failpoint in a call of one tool. The other
worker takes the job over, and the scripted model sends the same call again.
The pass line: the fake forge received exactly one create request per
operation id, and the repeat is answered with the first call's result.

| Failpoint | Then | `push` | `open_pull_request` |
|---|---|---|---|
| `after_tool_intent` | The check finds nothing: the call runs once | 3 of 3 | 3 of 3 |
| `after_tool_ran` | The check finds the commit or pull request: recovered | 3 of 3 | 3 of 3 |
| `after_tool_result` | The log holds the result | 3 of 3 | 3 of 3 |

Each run: one branch, one pull request, one create request per call. The
repeat of a push stopped after it ran was answered 32 s after its intent.

## The job through the CLI

Tested, 3 of 3. A job pushes an app and opens a pull request through the
CLI. The branch holds every workspace file with its bytes and the base's
files, nothing of `.home` or `.runtime`. The body ends with the marker, and
the log has one intent and one result per call.

## Switched off

Each mechanism removed, the worker's image built from the changed code, and
the named tests run once. Each failed, and passed again once restored.

| Removed | Run at | What the test saw |
|---|---|---|
| The `tool_intent` write | `after_tool_ran`, both tools | Two create requests for one call |
| The check of `push` | `after_tool_intent`, `after_tool_ran` | The repeat got the fixed error, not the first result |
| The check of `open_pull_request` | `after_tool_intent`, `after_tool_ran` | The same |
| The skip of `.home` and `.runtime` | The job through the CLI | `.home` on the branch |

The snapshot's refusals, the checks' answers, the send deadlines, the answer
bounds and the fake's record were each removed in the unit tests too: 67
removals, each caught.

## On Gitea

Tested once, `make lab` on Gitea 28.4.0 at the same commit. The tools pushed
3 files, an empty one among them, and opened a pull request. Each check found
its call, and said "not done" for a call that never ran ([Lab demo](../lab-demo.md)).

A second push to the branch got Gitea's 422 and a second pull request its 409.
The branch's head and `main` stayed, with one pull request. With `new_branch`
removed from the push, the case failed: Gitea took the second push.
