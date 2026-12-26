# Documentation

[Run a job](guides/usage.md) · [API](components/api.md) · [Results](results/README.md)

![The CLI sends a job to the API. Postgres stores it, and a worker calls the model and runs tools in the sandbox.](diagrams/job-components.svg)

[Architecture](architecture.md) · [Known limits](limits.md) · [Architecture decisions](adr/README.md)

## What a successful job tells you

For a [skill-based job](claude-code/skills.md), the agent decides how to do the
work. The [runtime](adr/0046-an-execution-layer-for-skill-based-agents-not-an-agent-framework.md)
records steps, handles worker takeover and enforces limits.

A job can succeed even if the app it built fails a requirement.
[`runtime verify`](components/step-log-chain.md) checks the step log's
hash chain. It does not test the delivered app.

## Left out

The project is finished at version 0.1.0. These parts were considered and are not built:

| Area | What is missing |
|---|---|
| Operator access | Callers are not authenticated, and no record says who approved a call. Keep the [API](components/api.md#request-checks) local. |
| Independent checks | Nothing tests the delivered work against criteria the builder cannot edit. |
| Local scaling | Workers share no provider limit, a repeated submit makes a second job, and queue delay under load is not measured. |

## Guides

- [Running jobs](guides/usage.md)
- [Approval](guides/approval.md)
- [Settings](guides/settings.md)
- [Backup and restore](guides/backup.md)
- [The Claude API](guides/claude-api.md)
- [Lab demo](guides/lab-demo.md)

## Components

- [API](components/api.md)
- [Job statuses](components/job-statuses.md)
- [Agent loop](components/agent-loop.md)
- [Jobs and steps](components/data-model.md)
- [Database roles](components/database-roles.md)
- [Durability](components/durability.md)
- [Backoff](components/backoff.md)
- [Cancel, deadline and budget](components/halt.md)
- [Model provider](components/model-provider.md)
- [The step log's hash chain](components/step-log-chain.md)
- [Job workspace](components/workspace.md)

## Tools

- [Tools and sandbox](tools/tool-execution.md)
- [Interrupted tool calls](tools/interrupted-calls.md)
- [Sandbox](tools/sandbox.md)
- [Scope](tools/scope.md)

## Claude Code

- [The coding agent's image](claude-code/claude-code-image.md)
- [claude_code jobs](claude-code/claude-code-jobs.md)
- [A claude_code job's workspace](claude-code/claude-code-workspace.md)
- [The model proxy](claude-code/model-proxy.md)
- [Runtime tools](claude-code/runtime-tools.md)
- [When a claim ends](claude-code/claim-end.md)
- [Forge tools](claude-code/forge-tools.md)
- [Skills](claude-code/skills.md)

## Testing

- [Testing](testing/README.md)
- [The contract test](testing/contract-test.md)
- [The delivery run](testing/claude-code-delivery.md)
- [The run without the runtime](testing/claude-code-alone.md)
- [Failure switches](testing/failure-switches.md)
- [Kill runs](testing/kill-runs.md)
- [Long job](testing/long-job.md)
- [Long-job grader](testing/long-job-grader.md)
- [Access review generator](testing/access-review.md)

## Security

- [OWASP APTS: the runtime's layer](security/apts.md)
- [Framework mapping](security/framework-mapping.md)
