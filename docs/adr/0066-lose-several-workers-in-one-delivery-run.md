# 0066: Lose several workers in one delivery run

Status: accepted, 2026-12-23. Extends [0064](0064-judge-one-delivery-by-its-effects.md), changes one line of [0020](0020-run-recorded-kill-and-api-runs-in-a-manual-workflow.md).

![The harness asks free questions, submits one job, and kills the worker that holds it once the build has progressed. The other worker resumes and delivers. The harness reads the result in Gitea.](../diagrams/claude-code-delivery.svg)

[Full-size diagram](../diagrams/claude-code-delivery.svg). It shows the task `dashboard`, with one kill.

## Context

The delivery run loses one worker, and its job ends in two minutes. It does not show a longer job, several
takeovers in a row, or a worker lost right after its push took effect.

## Options

| Choice | Trade-off |
|---|---|
| A new suite for the longer job | Leaves the first run alone. Most of the harness would exist twice. |
| Start a killed worker again | Two workers are enough. A restart is one more thing that can fail in the run. |
| Tasks in one harness, one worker more than are lost | One path for all. More workers share the host. |

## Decision

A [task](../testing/claude-code-delivery.md) names the job, the files and how many workers are lost. Each kill waits
for progress of its own claim. For the lost push the worker stops itself at a failpoint, after the push and
before its result is stored: no outside kill can aim at that point.

Different tasks may run on the Claude API side by side, each on its own runner. One task never runs twice at
once. All other suites still run one at a time.

## Consequences

- The most kills in one task is five, the runtime's limit of takeovers. One more lost lease fails the job.
- Each run has its own cost stop, so runs side by side can spend the sum of them. A person approves each one.
- A free run of a longer task judges the runtime's part only.
