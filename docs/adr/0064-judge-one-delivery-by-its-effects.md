# 0064: Judge one delivered app by its effects

Status: accepted, 2026-12-22. Extends [0020](0020-run-recorded-kill-and-api-runs-in-a-manual-workflow.md).

![The harness asks free questions, submits one job, and kills the worker that holds it once the build has progressed. The other worker resumes and delivers. The harness reads the result in Gitea.](../diagrams/claude-code-delivery.svg)

[Full-size diagram](../diagrams/claude-code-delivery.svg)

## Context

The kill runs of `claude_code` jobs use a scripted model and a fake forge. The keyed check sends one short job
and kills nothing. Neither shows a real model building an app through a takeover. Such a run costs money,
so it is submitted once and has to stay readable when it fails.

## Options

| Choice | Trade-off |
|---|---|
| Extend the keyed check | One suite. Its limits and verdicts belong to a job of ten minutes without a kill. |
| Run the free kill suite with a key | Reuses its judge, which compares with a script that a real model does not follow. |
| A suite of its own, the same path on both providers | More code. The free run proves the path that the paid one takes. |

## Decision

The [delivery run](../testing/claude-code-delivery.md) is its own suite. Free questions to the provider and the forge
come first, then one submission. The kill waits for recorded progress, not for a timer. The harness reads
the repository in Gitea, not Gitea's log.

A scanned record and the delivered commits leave the runner. The raw files leave it only encrypted, at the
end of the run. A step that is cut before its files are published leaves only its log, with a line of counts
about once a minute.

Copies during the run were left out: they made the watch and the export depend on each other.

## Consequences

- A pass covers one job, one model and one kill. It is no rate.
- Whether the app is correct is a second question, answered on the delivered commit.
- The raw files can be read only with a private key kept outside the repository.
